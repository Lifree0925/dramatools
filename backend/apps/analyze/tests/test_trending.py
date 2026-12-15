"""TikTok 热播榜后端测试：主动导入的会话、Netscape 格式、API 契约与任务状态。

全部离线：浏览器、yt-dlp、import_video 都在测试里替换掉，避免测试依赖登录态。
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import trending as trending_api
from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from apps.analyze.trending import cache, scraper
from apps.analyze.trending import cookies as cookies_mod
from apps.analyze.trending import download as download_mod
from apps.analyze.trending import import_login as import_mod
from apps.analyze.trending import login as login_mod
from apps.analyze.trending import manual_import as manual_mod
from apps.analyze.trending.cookies import AUTH_ERROR_MESSAGE, TrendingAuthError
from apps.analyze.trending.scraper import TrendingFetchError
from core.config import settings
from core.database import Base, get_db, make_engine


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "dt_data"
    data_dir.mkdir()
    monkeypatch.setattr(settings, "data_dir", data_dir)
    return data_dir


@pytest.fixture(autouse=True)
def _no_download_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    # 限流重试与集间停顿在测试里置零，避免拖慢用例
    monkeypatch.setattr(download_mod, "_RETRY_DELAY_S", 0)
    monkeypatch.setattr(download_mod, "_EPISODE_DELAY_S", 0)


@pytest.fixture(autouse=True)
def _reset_login_state() -> None:
    # 登录状态是模块级状态机；用例之间必须归零，避免线程残留影响断言
    with login_mod._STATUS_LOCK:
        login_mod._STATUS.update(status="idle", message="未登录", mode="")
        login_mod._LOGIN_THREAD = None


def test_browser_preference_uses_selected_user_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = tmp_path / "Google" / "Chrome" / "User Data" / "Default"
    profile.mkdir(parents=True)
    (profile.parent / "Local State").write_text(
        '{"profile":{"last_used":"Default"}}', encoding="utf-8"
    )
    monkeypatch.setattr(cookies_mod, "_resolve_browser", lambda value: value)
    monkeypatch.setattr(cookies_mod, "_ensure_browser_available", lambda _browser: None)
    monkeypatch.setattr(
        cookies_mod,
        "_browser_user_data",
        lambda browser: profile.parent.parent if browser == "chrome" else tmp_path,
    )
    monkeypatch.setattr(cookies_mod, "_profile_path", lambda _browser: profile)

    cookies_mod.set_browser("chrome")
    assert cookies_mod.browser_preference() == "chrome"
    assert cookies_mod.get_browser_profile() == ("chrome", profile.parent.parent, "Default")
    assert not (settings.data_dir / "trending" / "session.txt").exists()


def test_browser_preference_api_accepts_system_and_explicit_browser(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_set_browser(browser: str) -> dict[str, str]:
        if browser not in {"system", "chrome", "edge", "firefox"}:
            raise ValueError("不支持的浏览器")
        calls.append(browser)
        return {"browser": browser}

    monkeypatch.setattr(trending_api, "set_browser", fake_set_browser)
    url = "/api/trending/browser"
    assert client.get(url).json() == {"browser": "system"}
    for browser in ("system", "chrome", "edge", "firefox"):
        response = client.put(url, json={"browser": browser})
        assert response.status_code == 200
        assert response.json() == {"browser": browser}
    invalid = client.put(url, json={"browser": "default"})
    assert invalid.status_code == 400
    assert calls == ["system", "chrome", "edge", "firefox"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("net::ERR_NAME_NOT_RESOLVED", "网络不佳"),
        ("Firefox is already running", "完全退出浏览器"),
        ("未找到 Firefox", "未找到 Firefox"),
        (
            "Chromium distribution 'chrome' is not found at C:\\missing\\chrome.exe",
            "安装位置",
        ),
    ],
)
def test_browser_collection_errors_are_actionable(error: str, expected: str) -> None:
    assert expected in cookies_mod.classify_browser_error(RuntimeError(error))


@pytest.mark.parametrize(
    "error",
    ["net::ERR_PROXY_CONNECTION_FAILED", "net::ERR_TUNNEL_CONNECTION_FAILED"],
)
def test_proxy_connection_errors_name_the_proxy_problem(error: str) -> None:
    message = cookies_mod.classify_browser_error(RuntimeError(error))
    assert "Clash Verge" in message


def test_linux_system_browser_resolution_uses_xdg_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cookies_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        cookies_mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout="google-chrome.desktop\n"),
    )

    assert cookies_mod._resolve_browser("system") == "chrome"


def test_windows_registered_chrome_executable_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    executable = tmp_path / "Apps" / "Chrome" / "chrome.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"exe")
    fake_winreg = SimpleNamespace(
        HKEY_CURRENT_USER=1,
        HKEY_LOCAL_MACHINE=2,
        OpenKey=lambda *_args: "app-path",
        QueryValueEx=lambda _key, _name: (str(executable), 1),
        CloseKey=lambda _key: None,
    )
    monkeypatch.setattr(cookies_mod.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    assert cookies_mod._browser_executable("chrome") == executable


def test_manual_proxy_is_the_only_configured_proxy_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")

    assert cookies_mod.collection_proxy() is None
    assert cookies_mod.set_proxy("127.0.0.1:7900") == {
        "proxy": "http://127.0.0.1:7900"
    }
    assert cookies_mod.collection_proxy() == "http://127.0.0.1:7900"
    assert cookies_mod.set_proxy("") == {"proxy": ""}
    assert cookies_mod.collection_proxy() is None


@pytest.mark.parametrize(
    "value",
    [
        "socks5://127.0.0.1:7897",
        "http://user:pass@127.0.0.1:7897",
        "http://127.0.0.1",
        "http://127.0.0.1:7897/path",
    ],
)
def test_manual_proxy_rejects_unsupported_values(value: str) -> None:
    with pytest.raises(ValueError):
        cookies_mod.set_proxy(value)


def test_manual_proxy_api_roundtrip(client: TestClient) -> None:
    assert client.get("/api/trending/proxy").json() == {"proxy": ""}

    saved = client.put("/api/trending/proxy", json={"proxy": "127.0.0.1:7900"})
    assert saved.status_code == 200
    assert saved.json() == {"proxy": "http://127.0.0.1:7900"}
    assert client.get("/api/trending/proxy").json() == saved.json()

    invalid = client.put("/api/trending/proxy", json={"proxy": "ftp://127.0.0.1:21"})
    assert invalid.status_code == 400
    assert client.put("/api/trending/proxy", json={"proxy": ""}).json() == {"proxy": ""}


def test_manual_cache_clear_api_reports_removed_entries(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trending_api.cache, "clear_cache", lambda: 7)
    response = client.delete("/api/trending/cache")
    assert response.status_code == 200
    assert response.json() == {"removed": 7}


def test_ranking_cache_ttl_and_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"fetched_at": "2026-12-03T00:00:00+00:00", "updated_label": None, "items": []}
    cache.save_ranking(payload)
    assert cache.load_ranking() == payload

    path = cache.ranking_cache_path()
    old = time.time() - cache.RANKING_CACHE_TTL - 5
    import os

    os.utime(path, (old, old))
    assert cache.load_ranking() is None


def test_ranking_cache_only_never_scrapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        scraper,
        "_scrape_ranking",
        lambda: pytest.fail("cache_only 不应启动浏览器"),
    )

    assert scraper.fetch_ranking(cache_only=True) == {
        "fetched_at": "",
        "updated_label": None,
        "items": [],
        "from_cache": True,
    }


def test_cache_expiry_and_manual_clear_remove_ranking_episodes_and_covers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking({"fetched_at": "now", "items": []})
    cache.save_episodes("42", {"episodes": [{"ep": 1, "item_id": "1"}], "fallback": False})
    cover = settings.data_dir / "trending" / "covers" / "42.jpg"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"cover")
    old = time.time() - cache.RANKING_CACHE_TTL - 1
    for path in (cache.ranking_cache_path(), cache.episode_cache_path("42"), cover):
        import os
        os.utime(path, (old, old))

    assert cache.cleanup_expired_cache() == 3
    assert cache.load_ranking() is None
    assert cache.load_episodes("42") is None

    cache.save_ranking({"fetched_at": "now", "items": []})
    cache.save_episodes("42", {"episodes": [], "fallback": False})
    assert cache.clear_cache() == 2
    assert cache.load_ranking() is None
    assert cache.load_episodes("42") is None


def test_fetch_episodes_uses_seven_day_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_scrape(_drama_id: str) -> list[dict]:
        nonlocal calls
        calls += 1
        return [{"ep": 1, "item_id": "111", "title": "EP1"}]

    monkeypatch.setattr(scraper, "_scrape_episodes", fake_scrape)
    first = scraper.fetch_episodes("42")
    second = scraper.fetch_episodes("42")
    assert first["from_cache"] is False
    assert second["from_cache"] is True
    assert calls == 1


def test_missing_episode_response_is_not_cached_as_one_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_scrape(_drama_id: str) -> list[dict]:
        raise TrendingFetchError("网络不佳，TikTok 剧集列表未能加载，请检查网络后重试")

    monkeypatch.setattr(scraper, "_scrape_episodes", fail_scrape)
    with pytest.raises(TrendingFetchError, match="网络不佳"):
        scraper.fetch_episodes("42", first_item_id="111")
    assert cache.load_episodes("42") is None


def test_ranking_first_episode_fallback_is_not_cached_as_full_episode_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scraper, "_scrape_episodes", lambda _drama_id: [])
    result = scraper.fetch_episodes("42", first_item_id="111")
    assert result["fallback"] is True
    assert result["from_cache"] is False
    assert cache.load_episodes("42") is None


def test_parse_ranking_matches_real_payload_shape() -> None:
    payload = {
        "dramaList": [
            {
                "dramaID": 7712017869063869446,
                "dramaName": "La Abuela del Mandado",
                "numVideos": 60,
                "numWatched": "150306081",
                "themes": [{"tagVal": "Mistaken Identities"}],
                "cover": {"urlList": ["https://img.example/cover.jpg"]},
                "author": {"user": {"nickname": "ReinaVenganza"}},
                "firstEpisodeItemInfo": {
                    "id": 7712042364063255828,
                    "author": {"uniqueId": "reinavenganza"},
                },
            }
        ]
    }
    items = scraper._parse_ranking(payload)
    assert items == [
        {
            "rank": 1,
            "drama_id": "7712017869063869446",
            "title": "La Abuela del Mandado",
            "episodes": 60,
            "plays": 150306081,
            "plays_label": "150.3M",
            "themes": ["Mistaken Identities"],
            "themes_zh": ["身份误会"],
            "cover": "https://img.example/cover.jpg",
            "author": "ReinaVenganza",
            "author_unique_id": "reinavenganza",
            "first_item_id": "7712042364063255828",
        }
    ]


class _FakeBrowserLauncher:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def launch(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeBrowserInstance()


class _FakeBrowserInstance:
    version = "158.0.4370.45"

    def new_context(self, **kwargs):
        self.context_options = kwargs
        return _FakeBrowserContext()

    def close(self) -> None:
        pass


class _FakeBrowserContext:
    def __init__(self) -> None:
        self.cookies: list[dict] = []

    def add_cookies(self, cookies: list[dict]) -> None:
        self.cookies = cookies

    def add_init_script(self, _script: str) -> None:
        pass


@pytest.mark.parametrize("browser", ["chrome", "edge"])
def test_collection_uses_discovered_browser_executable_and_cookies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, browser: str
) -> None:
    user_data = tmp_path / browser / "User Data"
    profile = user_data / "Profile 2"
    profile.mkdir(parents=True)
    monkeypatch.setattr(cookies_mod, "_read_browser", lambda: browser)
    monkeypatch.setattr(cookies_mod, "_resolve_browser", lambda value: value)
    monkeypatch.setattr(cookies_mod, "_ensure_browser_available", lambda _browser: None)
    monkeypatch.setattr(cookies_mod, "_browser_user_data", lambda _browser: user_data)
    monkeypatch.setattr(cookies_mod, "_profile_path", lambda _browser: profile)
    monkeypatch.setattr(cookies_mod, "collection_proxy", lambda: None)
    executable = tmp_path / browser / "browser.exe"
    monkeypatch.setattr(cookies_mod, "_browser_executable", lambda _browser: executable)
    monkeypatch.setattr(cookies_mod, "get_playwright_cookies", lambda: [{
        "name": "sessionid", "value": "synthetic", "domain": ".tiktok.com"
    }])
    launcher = _FakeBrowserLauncher()
    instance, context = cookies_mod.launch_collection_browser(SimpleNamespace(chromium=launcher))

    assert isinstance(instance, _FakeBrowserInstance)
    assert instance.context_options["user_agent"].startswith("Mozilla/5.0")
    assert f"Chrome/{instance.version}" in instance.context_options["user_agent"]
    if browser == "edge":
        assert f"Edg/{instance.version}" in instance.context_options["user_agent"]
    assert instance.context_options["locale"] == "en-US"
    assert context.cookies[0]["value"] == "synthetic"
    assert launcher.calls == [{
        "executable_path": str(executable),
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
        "ignore_default_args": ["--enable-automation"],
        "proxy": {"server": "direct://"},
    }]
def test_parse_episode_items_assigns_sequential_episodes() -> None:
    payload = {
        "itemList": [
            {"id": "111", "desc": "Cap1"},
            {"id": "222", "desc": ""},
            {"id": "", "desc": "跳过"},
        ]
    }
    assert scraper._parse_episode_items(payload) == [
        {"ep": 1, "item_id": "111", "title": "Cap1"},
        {"ep": 2, "item_id": "222", "title": "第2集"},
    ]


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(trending_api.router)
    return TestClient(app)


def test_ranking_api_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, bool] = {}

    def fake_fetch_ranking(*, refresh: bool = False) -> dict:
        calls["refresh"] = refresh
        return {
            "fetched_at": "2026-12-03T00:00:00+00:00",
            "updated_label": "Updated on Dec 2, 14:00",
            "from_cache": True,
            "items": [{"rank": 1, "title": "剧"}],
        }

    monkeypatch.setattr(trending_api, "fetch_ranking", fake_fetch_ranking)
    response = client.get("/api/trending/shortdrama?refresh=true")
    assert response.status_code == 200
    body = response.json()
    assert body["from_cache"] is True
    assert body["updated_label"] == "Updated on Dec 2, 14:00"
    assert body["items"][0]["rank"] == 1
    assert calls == {"refresh": True}


def test_ranking_api_cache_only_avoids_network_collection(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, bool] = {}

    def fake_fetch_ranking(*, refresh: bool = False, cache_only: bool = False) -> dict:
        captured.update(refresh=refresh, cache_only=cache_only)
        return {
            "fetched_at": "",
            "updated_label": None,
            "from_cache": True,
            "items": [],
        }

    monkeypatch.setattr(trending_api, "fetch_ranking", fake_fetch_ranking)
    response = client.get("/api/trending/shortdrama?cache_only=true")

    assert response.status_code == 200
    assert response.json()["items"] == []
    assert captured == {"refresh": False, "cache_only": True}


def test_ranking_api_auth_error_is_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_fetch_ranking(*, refresh: bool = False) -> dict:
        raise TrendingAuthError(AUTH_ERROR_MESSAGE)

    monkeypatch.setattr(trending_api, "fetch_ranking", fake_fetch_ranking)
    response = client.get("/api/trending/shortdrama")
    assert response.status_code == 409
    assert response.json()["detail"] == AUTH_ERROR_MESSAGE


def test_ranking_api_fetch_error_is_502(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_fetch_ranking(*, refresh: bool = False) -> dict:
        raise TrendingFetchError("抓取失败：网络异常")

    monkeypatch.setattr(trending_api, "fetch_ranking", fake_fetch_ranking)
    response = client.get("/api/trending/shortdrama")
    assert response.status_code == 502
    assert response.json()["detail"] == "抓取失败：网络异常"


def test_episodes_api_forwards_params(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    def fake_fetch_episodes(drama_id, first_item_id=None, author_unique_id=None):
        captured.update(
            drama_id=drama_id,
            first_item_id=first_item_id,
            author_unique_id=author_unique_id,
        )
        return {
            "episodes": [{"ep": 1, "item_id": "111", "title": "第1集"}],
            "fallback": True,
        }

    monkeypatch.setattr(trending_api, "fetch_episodes", fake_fetch_episodes)
    response = client.get(
        "/api/trending/shortdrama/7712017869063869446/episodes"
        "?first_item_id=111&author_unique_id=reinavenganza"
    )
    assert response.status_code == 200
    assert response.json()["fallback"] is True
    assert captured == {
        "drama_id": "7712017869063869446",
        "first_item_id": "111",
        "author_unique_id": "reinavenganza",
    }


def _netscape_cookie(
    name: str = "sessionid",
    value: str = "sid-value",
    domain: str = ".tiktok.com",
    expires: float | int = -1,
) -> dict:
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": "/",
        "secure": domain.startswith("."),
        "expires": expires,
    }


def test_write_netscape_cookies_uses_seven_columns(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    login_mod.write_netscape_cookies(
        [
            _netscape_cookie(),
            _netscape_cookie(
                name="tt_chain_token",
                value="token",
                domain="www.tiktok.com",
                expires=1767225600,
            ),
        ],
        target,
    )

    lines = target.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert lines[1].split("\t") == [
        ".tiktok.com", "TRUE", "/", "TRUE", "0", "sessionid", "sid-value",
    ]
    assert lines[2].split("\t") == [
        "www.tiktok.com", "FALSE", "/", "FALSE", "1767225600",
        "tt_chain_token", "token",
    ]
    assert not target.with_name(target.name + ".tmp").exists()


def test_has_login_cookie_requires_sessionid(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    login_mod.write_netscape_cookies(
        [_netscape_cookie(name="tt_chain_token", value="token")], target
    )
    assert login_mod.has_login_cookie(target) is False

    login_mod.write_netscape_cookies([_netscape_cookie()], target)
    assert login_mod.has_login_cookie(target) is True


def test_parse_netscape_cookies_keeps_valid_tiktok_rows(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    login_mod.write_netscape_cookies(
        [
            _netscape_cookie(),
            _netscape_cookie(
                name="tt_chain_token",
                value="token",
                domain="www.tiktok.com",
                expires=time.time() + 86400,
            ),
            _netscape_cookie(name="stale", value="x", expires=time.time() - 100),
            _netscape_cookie(name="foreign", value="y", domain=".example.com"),
        ],
        target,
    )

    parsed = cookies_mod.parse_netscape_cookies(target)

    by_name = {cookie["name"]: cookie for cookie in parsed}
    assert set(by_name) == {"sessionid", "tt_chain_token"}
    assert by_name["sessionid"]["expires"] == -1  # Netscape 0 表示会话 cookie
    assert by_name["sessionid"]["secure"] is True
    assert by_name["tt_chain_token"]["domain"] == "www.tiktok.com"
    assert by_name["tt_chain_token"]["secure"] is False


def test_parse_netscape_cookies_missing_file_is_empty(tmp_path: Path) -> None:
    assert cookies_mod.parse_netscape_cookies(tmp_path / "none.txt") == []


def test_get_playwright_cookies_prefers_exported_cookie_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """登录态文件有 sessionid 时直接使用，不回退到浏览器 profile。"""
    target = tmp_path / "cookies.txt"
    login_mod.write_netscape_cookies([_netscape_cookie(value="from-file")], target)
    monkeypatch.setattr(cookies_mod, "login_cookie_file", lambda: target)

    class BoomYoutubeDL:
        def __init__(self, options: dict) -> None:
            raise AssertionError("文件有 sessionid 时不应回退到浏览器 profile")

    monkeypatch.setitem(
        sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=BoomYoutubeDL)
    )

    result = cookies_mod.get_playwright_cookies()
    assert [cookie["value"] for cookie in result if cookie["name"] == "sessionid"] == [
        "from-file"
    ]


def test_get_playwright_cookies_falls_back_to_browser_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """文件缺失/过期时回退 yt-dlp cookiesfrombrowser 读取浏览器 profile。"""
    monkeypatch.setattr(cookies_mod, "login_cookie_file", lambda: tmp_path / "none.txt")
    monkeypatch.setattr(
        cookies_mod, "get_cookie_browser_spec", lambda: ("chrome", "Default", None, None)
    )
    seen_options: list[dict] = []

    class FakeYoutubeDL:
        def __init__(self, options: dict) -> None:
            seen_options.append(options)
            self.cookiejar = [
                SimpleNamespace(
                    name="sessionid",
                    value="profile-sid",
                    domain=".tiktok.com",
                    path="/",
                    secure=True,
                    expires=None,
                    _rest={},
                )
            ]

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setitem(
        sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL)
    )

    result = cookies_mod.get_playwright_cookies()
    assert [cookie["value"] for cookie in result if cookie["name"] == "sessionid"] == [
        "profile-sid"
    ]
    assert seen_options[0]["cookiesfrombrowser"] == ("chrome", "Default", None, None)


def test_resolve_login_browser_falls_back_to_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    """选中浏览器缺失时回退 Chrome/Edge，而不是只认 Chrome。"""
    monkeypatch.setattr(login_mod, "_browser_executable", {"chrome": "/opt/chrome"}.get)
    executable, channel = login_mod._resolve_login_browser("edge")
    assert executable is None
    assert channel == "chrome"

    executable, channel = login_mod._resolve_login_browser("firefox")
    assert executable is None
    assert channel == "chrome"

    monkeypatch.setattr(login_mod, "_browser_executable", lambda name: None)
    executable, channel = login_mod._resolve_login_browser("chrome")
    assert executable is None and channel is None

    monkeypatch.setattr(login_mod, "_browser_executable", {"edge": "/opt/msedge"}.get)
    executable, channel = login_mod._resolve_login_browser("chrome")
    assert executable is None
    assert channel == "msedge"


def test_login_status_reports_idle_and_exported_cookie() -> None:
    assert login_mod.login_status() == {
        "status": "idle",
        "message": "未登录",
        "has_cookie": False,
        "mode": None,
    }

    login_mod.write_netscape_cookies([_netscape_cookie()])

    status = login_mod.login_status()
    assert status["status"] == "idle"
    assert status["has_cookie"] is True


def test_start_login_reuses_running_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def fake_run_login() -> None:
        calls.append("run")
        started.set()
        release.wait(2)
        login_mod._set_status("ok", "登录成功")

    monkeypatch.setattr(login_mod, "_run_login", fake_run_login)

    first = login_mod.start_login()
    assert first["status"] == "waiting"
    assert first["message"] == "请在打开的浏览器中登录 TikTok"
    assert started.wait(1)

    second = login_mod.start_login()
    assert second["status"] == "waiting"

    release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and login_mod.login_status()["status"] != "ok":
        time.sleep(0.01)
    assert login_mod.login_status()["status"] == "ok"
    assert calls == ["run"]


def test_login_api_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {
        "status": "waiting",
        "message": "请在打开的浏览器中登录 TikTok",
        "has_cookie": False,
    }
    calls: list[str] = []

    monkeypatch.setattr(trending_api, "login_status", lambda: dict(state))
    monkeypatch.setattr(
        trending_api, "start_login", lambda: calls.append("start") or dict(state)
    )

    assert client.get("/api/trending/login").json() == state
    response = client.post("/api/trending/login")
    assert response.status_code == 200
    assert response.json() == state
    assert calls == ["start"]


def test_login_import_api_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {
        "status": "waiting",
        "message": "正在从本机 Chrome 导入登录态…",
        "has_cookie": False,
        "mode": "import",
    }
    calls: list[str] = []

    monkeypatch.setattr(trending_api, "login_status", lambda: dict(state))
    monkeypatch.setattr(
        trending_api, "start_import", lambda: calls.append("import") or dict(state)
    )

    response = client.post("/api/trending/login/import")
    assert response.status_code == 200
    assert response.json() == state
    assert calls == ["import"]


def test_parse_cookie_text_from_header_block() -> None:
    block = (
        "accept: text/html\r\n"
        "cookie: sessionid=abc123; sid_tt=sidvalue; uid_tt=uidvalue\r\n"
        "user-agent: Mozilla/5.0\r\n"
    )
    cookies = manual_mod.parse_cookie_text(block)
    assert [(c["name"], c["value"]) for c in cookies] == [
        ("sessionid", "abc123"),
        ("sid_tt", "sidvalue"),
        ("uid_tt", "uidvalue"),
    ]
    assert all(c["domain"] == ".tiktok.com" for c in cookies)
    assert all(c["expires"] == -1 for c in cookies)
    assert manual_mod.has_session(cookies)


def test_parse_cookie_text_multiline_cookie_join() -> None:
    block = "cookie: sessionid=abc\ncookie: sid_tt=xyz\n"
    cookies = manual_mod.parse_cookie_text(block)
    assert [(c["name"], c["value"]) for c in cookies] == [
        ("sessionid", "abc"),
        ("sid_tt", "xyz"),
    ]


def test_parse_cookie_text_plain_string() -> None:
    cookies = manual_mod.parse_cookie_text("sessionid=abc; sid_tt=xyz")
    assert len(cookies) == 2
    assert manual_mod.has_session(cookies)


def test_parse_cookie_text_filters_cookie_attributes() -> None:
    # 用户可能整行复制 Set-Cookie 或带属性，属性项不能当成 cookie
    text = "sessionid=abc; domain=.tiktok.com; path=/; secure"
    cookies = manual_mod.parse_cookie_text(text)
    assert [(c["name"], c["value"]) for c in cookies] == [("sessionid", "abc")]


def test_run_manual_import_rejects_missing_session(tmp_path: Path) -> None:
    error = manual_mod.run_manual_import("sid_tt=xyz; uid_tt=uid")
    assert "sessionid" in error
    assert login_mod.login_status()["status"] == "idle"
    assert not login_mod.has_login_cookie()


def test_login_manual_api_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = {
        "status": "ok",
        "message": "登录态已导入",
        "has_cookie": True,
        "mode": "manual",
    }

    def fake_run(text: str) -> str:
        return "" if "sessionid" in text else "缺 sessionid"

    monkeypatch.setattr(trending_api, "login_status", lambda: dict(state))
    monkeypatch.setattr(manual_mod, "run_manual_import", fake_run)

    response = client.post(
        "/api/trending/login/manual", json={"text": "cookie: sessionid=abc"}
    )
    assert response.status_code == 200
    assert response.json() == state

    error_state = {**state, "status": "error", "message": "缺 sessionid"}
    monkeypatch.setattr(trending_api, "login_status", lambda: dict(error_state))
    response = client.post("/api/trending/login/manual", json={"text": "cookie: x=1"})
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert response.json()["message"] == "缺 sessionid"


def test_parse_script_output() -> None:
    ok_out = "DRAMATOOLS_RESULT=ok\nDRAMATOOLS_FILE=C:\\T\\cookies.txt\n"
    assert import_mod._parse_script_output(ok_out) == ("ok", "C:\\T\\cookies.txt")
    err_out = "DRAMATOOLS_RESULT=error:CHROME_NOT_FOUND\n"
    assert import_mod._parse_script_output(err_out) == ("CHROME_NOT_FOUND", "")
    assert import_mod._parse_script_output("garbage") == ("UNKNOWN", "")


def test_path_conversion_between_wsl_and_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(import_mod.sys, "platform", "linux")
    assert (
        import_mod._to_windows_path(Path("/mnt/c/Users/a/Temp/s.ps1"))
        == "C:\\Users\\a\\Temp\\s.ps1"
    )
    assert import_mod._mounted_path("C:\\Users\\a\\Temp\\s.txt") == Path(
        "/mnt/c/Users/a/Temp/s.txt"
    )
    monkeypatch.setattr(import_mod.sys, "platform", "win32")
    assert (
        import_mod._to_windows_path(Path("C:\\Users\\a\\Temp\\s.ps1"))
        == "C:\\Users\\a\\Temp\\s.ps1"
    )
    assert import_mod._mounted_path("C:\\Users\\a\\Temp\\s.txt") == Path(
        "C:\\Users\\a\\Temp\\s.txt"
    )


def _fake_completed(stdout: str) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr="")


def test_run_import_commits_cookie_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mid = tmp_path / "mid-cookies.txt"
    login_mod.write_netscape_cookies([_netscape_cookie(value="imported-sid")], mid)
    monkeypatch.setattr(import_mod, "_windows_script_dir", lambda: tmp_path)
    monkeypatch.setattr(import_mod, "_mounted_path", lambda _path: mid)
    monkeypatch.setattr(
        import_mod.subprocess,
        "run",
        lambda *args, **kwargs: _fake_completed(
            "DRAMATOOLS_RESULT=ok\n"
            "DRAMATOOLS_FILE=C:\\Users\\x\\Temp\\dramatools-tiktok-cookies.txt\n"
        ),
    )
    final = tmp_path / "trending-cookies.txt"
    monkeypatch.setattr(login_mod, "login_cookie_file", lambda: final)

    import_mod.run_import()

    status = login_mod.login_status()
    assert status["status"] == "ok"
    assert status["has_cookie"] is True
    assert login_mod.has_login_cookie(final)


def test_run_import_reports_script_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(import_mod, "_windows_script_dir", lambda: tmp_path)
    monkeypatch.setattr(
        import_mod.subprocess,
        "run",
        lambda *args, **kwargs: _fake_completed(
            "DRAMATOOLS_RESULT=error:CHROME_NOT_FOUND\n"
        ),
    )

    import_mod.run_import()

    status = login_mod.login_status()
    assert status["status"] == "error"
    assert status["message"] == import_mod._ERROR_MESSAGES["CHROME_NOT_FOUND"]


def test_run_import_rejects_cookies_without_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mid = tmp_path / "mid-cookies.txt"
    login_mod.write_netscape_cookies(
        [_netscape_cookie(name="tt_chain_token", value="token")], mid
    )
    monkeypatch.setattr(import_mod, "_windows_script_dir", lambda: tmp_path)
    monkeypatch.setattr(import_mod, "_mounted_path", lambda _path: mid)
    monkeypatch.setattr(
        import_mod.subprocess,
        "run",
        lambda *args, **kwargs: _fake_completed(
            "DRAMATOOLS_RESULT=ok\n"
            "DRAMATOOLS_FILE=C:\\Users\\x\\Temp\\dramatools-tiktok-cookies.txt\n"
        ),
    )
    monkeypatch.setattr(
        login_mod, "login_cookie_file", lambda: tmp_path / "trending-cookies.txt"
    )

    import_mod.run_import()

    status = login_mod.login_status()
    assert status["status"] == "error"
    assert status["message"] == import_mod._ERROR_MESSAGES["NO_TIKTOK_SESSION"]


def test_start_import_runs_in_background(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_run_import() -> None:
        calls.append("run")
        login_mod._set_status("ok", "已从本机 Chrome 导入登录态")

    monkeypatch.setattr(import_mod, "run_import", fake_run_import)

    first = login_mod.start_import()
    assert first["status"] == "waiting"
    assert first["mode"] == "import"

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and login_mod.login_status()["status"] != "ok":
        time.sleep(0.01)
    assert login_mod.login_status()["status"] == "ok"
    assert calls == ["run"]


def test_download_attempts_prefer_exported_cookie_file() -> None:
    target = login_mod.login_cookie_file()
    login_mod.write_netscape_cookies([_netscape_cookie()])
    browser_spec = ("chrome", "Default", None, None)

    attempts = download_mod._download_attempts(browser_spec, "http://127.0.0.1:7897")

    assert len(attempts) == 4
    for attempt in attempts[:2]:
        assert attempt["cookiefile"] == str(target)
        assert str(attempt["impersonate"]) == "chrome"
        assert attempt["proxy"] == "http://127.0.0.1:7897"
    assert attempts[2]["cookiesfrombrowser"] == browser_spec
    assert "cookiefile" not in attempts[2]
    assert attempts[3] == {"proxy": "http://127.0.0.1:7897"}


def test_download_attempts_without_exported_cookie_skip_browser_library() -> None:
    browser_spec = ("chrome", "Default", None, None)
    login_mod.write_netscape_cookies(
        [_netscape_cookie(name="tt_chain_token", value="token")]
    )

    attempts = download_mod._download_attempts(browser_spec, "")
    assert len(attempts) == 2
    assert attempts[0]["cookiesfrombrowser"] == browser_spec
    assert str(attempts[0]["impersonate"]) == "chrome"
    assert attempts[1] == {"proxy": ""}

    anonymous = download_mod._download_attempts(None, "")
    assert anonymous == [{"proxy": ""}, {"proxy": ""}]


def test_download_one_uses_exported_cookie_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    login_mod.write_netscape_cookies([_netscape_cookie()])
    seen_options: list[dict] = []

    class RecordingYDL(_FakeYDL):
        def __init__(self, options: dict) -> None:
            super().__init__(options)
            seen_options.append(options)

    monkeypatch.setattr(download_mod, "YoutubeDL", RecordingYDL)

    def fake_import(source, db):
        video = Video(
            title=source.title,
            source_type="local",
            file_path=source.path,
            status="downloaded",
        )
        video.id = 1
        return video

    monkeypatch.setattr(download_mod, "import_video", fake_import)

    class _FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    video_id, attach_error = download_mod._download_one(
        _FakeDb,
        ("chrome", "Default", None, None),
        "剧",
        {"ep": 1, "item_id": "111", "author_unique_id": "author"},
        work_dir,
    )

    assert video_id == 1
    assert attach_error is None
    assert len(seen_options) == 1
    assert seen_options[0]["cookiefile"] == str(login_mod.login_cookie_file())
    assert str(seen_options[0]["impersonate"]) == "chrome"
    assert "cookiesfrombrowser" not in seen_options[0]


def test_download_api_creates_job(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict = {}

    def fake_create(db_factory, title, episodes, project_id=None):
        captured.update(
            db_factory=db_factory,
            title=title,
            episodes=episodes,
            project_id=project_id,
        )
        return "job123"

    monkeypatch.setattr("apps.analyze.trending.download.create_download_job", fake_create)
    response = client.post(
        "/api/trending/download",
        json={
            "drama_id": "7712017869063869446",
            "title": "La Abuela del Mandado",
            "episodes": [
                {"ep": 1, "item_id": "111", "author_unique_id": "reinavenganza"}
            ],
        },
    )
    assert response.status_code == 201
    assert response.json() == {"job_id": "job123"}
    assert captured["title"] == "La Abuela del Mandado"
    assert captured["episodes"][0]["item_id"] == "111"
    assert captured["project_id"] is None


@pytest.mark.parametrize("episode_count", [0, 11])
def test_download_api_rejects_episode_count(
    client: TestClient, episode_count: int
) -> None:
    response = client.post(
        "/api/trending/download",
        json={
            "drama_id": "1",
            "title": "剧",
            "episodes": [
                {"ep": index + 1, "item_id": str(index), "author_unique_id": "a"}
                for index in range(episode_count)
            ],
        },
    )
    assert response.status_code == 422


def test_download_api_rejects_invalid_fields(client: TestClient) -> None:
    response = client.post(
        "/api/trending/download",
        json={
            "drama_id": "1",
            "title": "剧",
            "episodes": [{"ep": 0, "item_id": "", "author_unique_id": ""}],
        },
    )
    assert response.status_code == 422


def test_download_job_api_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = {
        "job_id": "job123",
        "status": "running",
        "total": 1,
        "done": 0,
        "items": [{"ep": 1, "status": "downloading", "error": None, "video_id": None}],
    }
    monkeypatch.setattr("apps.analyze.trending.download.get_download_job", lambda job_id: job)
    response = client.get("/api/trending/download/job123")
    assert response.status_code == 200
    assert response.json()["items"][0]["status"] == "downloading"

    monkeypatch.setattr("apps.analyze.trending.download.get_download_job", lambda job_id: None)
    response = client.get("/api/trending/download/missing")
    assert response.status_code == 404
    assert response.json()["detail"] == "下载任务不存在"


def _wait_job(job_id: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = download_mod.get_download_job(job_id)
        if job is not None and job["status"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("下载任务未在预期时间内结束")


def test_download_job_marks_partial_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(download_mod, "get_cookie_browser_spec", lambda: ("chrome", "Default", None, None))

    def fake_download_one(
        db_factory,
        cookie_path,
        drama_title,
        episode,
        work_dir,
        project_id=None,
        dest_dir=None,
    ):
        if episode["ep"] == 2:
            raise RuntimeError("该集不可用")
        return 77, None

    monkeypatch.setattr(download_mod, "_download_one", fake_download_one)
    job_id = download_mod.create_download_job(
        lambda: None,
        "剧",
        [
            {"ep": 1, "item_id": "111", "author_unique_id": "author"},
            {"ep": 2, "item_id": "222", "author_unique_id": "author"},
        ],
    )
    job = _wait_job(job_id)
    assert job["status"] == "done"
    assert job["project_id"] is None
    assert job["total"] == 2
    assert job["done"] == 2
    assert job["items"][0]["status"] == "done"
    assert job["items"][0]["video_id"] == 77
    assert job["items"][1]["status"] == "failed"
    assert "下载失败" in job["items"][1]["error"]


def test_download_job_without_login_still_downloads_anonymously(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get_cookie_browser_spec():
        raise TrendingAuthError(AUTH_ERROR_MESSAGE)

    monkeypatch.setattr(download_mod, "get_cookie_browser_spec", fake_get_cookie_browser_spec)
    seen_spec: list[object] = []

    def fake_download_one(
        db_factory,
        browser_spec,
        drama_title,
        episode,
        work_dir,
        project_id=None,
        dest_dir=None,
    ):
        seen_spec.append(browser_spec)
        return 77, None

    monkeypatch.setattr(download_mod, "_download_one", fake_download_one)
    job_id = download_mod.create_download_job(
        lambda: None,
        "剧",
        [{"ep": 1, "item_id": "111", "author_unique_id": "author"}],
    )
    job = _wait_job(job_id)
    assert job["status"] == "done"
    # 读不到登录信息不再阻塞：仍以匿名规格下载，而不是整批失败
    assert seen_spec == [None]
    assert job["items"][0]["status"] == "done"
    assert job["items"][0]["video_id"] == 77


def test_download_one_retries_login_before_anonymous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """浏览器库登录态优先；失败后匿名兜底，不再重复读浏览器库。"""
    _FailOnceYDL._failed = False
    seen_options: list[dict] = []

    class RecordingYDL(_FailOnceYDL):
        def __init__(self, options: dict) -> None:
            super().__init__(options)
            seen_options.append(options)

    monkeypatch.setattr(download_mod, "YoutubeDL", RecordingYDL)
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    # _download_one 需要 import_video 成功收尾；用 fake 替换
    def fake_import(source, db):
        video = Video(
            title=source.title,
            source_type="local",
            file_path=source.path,
            status="downloaded",
        )
        video.id = 1
        return video

    monkeypatch.setattr(download_mod, "import_video", fake_import)

    class _FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    _video_id, attach_error = download_mod._download_one(
        _FakeDb,
        ("chrome", "Default", None, None),
        "剧",
        {"ep": 1, "item_id": "111", "author_unique_id": "author"},
        work_dir,
    )
    assert attach_error is None
    assert len(seen_options) == 2
    # 第一次用浏览器库 cookie + chrome 指纹；403 后匿名兜底成功
    assert seen_options[0]["cookiesfrombrowser"] == ("chrome", "Default", None, None)
    assert str(seen_options[0]["impersonate"]) == "chrome"
    assert "cookiesfrombrowser" not in seen_options[1]
    assert "cookiefile" not in seen_options[1]


def test_download_one_retries_anonymous_without_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """没有登录态时匿名尝试重试一次，不触碰 cookie。"""
    _FailOnceYDL._failed = False
    seen_options: list[dict] = []

    class RecordingYDL(_FailOnceYDL):
        def __init__(self, options: dict) -> None:
            super().__init__(options)
            seen_options.append(options)

    monkeypatch.setattr(download_mod, "YoutubeDL", RecordingYDL)

    def fake_import(source, db):
        video = Video(
            title=source.title,
            source_type="local",
            file_path=source.path,
            status="downloaded",
        )
        video.id = 1
        return video

    class _FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(download_mod, "import_video", fake_import)

    download_mod._download_one(
        _FakeDb,
        None,
        "剧",
        {"ep": 1, "item_id": "111", "author_unique_id": "author"},
        work_dir,
    )
    assert len(seen_options) == 2
    for options in seen_options:
        assert "cookiesfrombrowser" not in options


def test_get_download_job_unknown_returns_none() -> None:
    assert download_mod.get_download_job("not-exists") is None


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'trending-project.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _create_project(session_factory, title: str = "榜单剧") -> int:
    with session_factory() as db:
        project = Project(title=title)
        db.add(project)
        db.commit()
        db.refresh(project)
        return project.id


def _db_client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(trending_api.router)

    def _override_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_download_api_forwards_project_id(
    engine, session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = _create_project(session_factory)
    captured: dict = {}

    def fake_create(db_factory, title, episodes, project_id=None):
        captured["project_id"] = project_id
        return "job123"

    monkeypatch.setattr("apps.analyze.trending.download.create_download_job", fake_create)
    response = _db_client(engine).post(
        "/api/trending/download",
        json={
            "drama_id": "1",
            "title": "剧",
            "project_id": project_id,
            "episodes": [{"ep": 1, "item_id": "111", "author_unique_id": "a"}],
        },
    )
    assert response.status_code == 201
    assert response.json() == {"job_id": "job123"}
    assert captured["project_id"] == project_id


def test_download_api_unknown_project_returns_404(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def fake_create(*args, **kwargs):
        nonlocal called
        called = True
        return "job123"

    monkeypatch.setattr("apps.analyze.trending.download.create_download_job", fake_create)
    response = _db_client(engine).post(
        "/api/trending/download",
        json={
            "drama_id": "1",
            "title": "剧",
            "project_id": 999,
            "episodes": [{"ep": 1, "item_id": "111", "author_unique_id": "a"}],
        },
    )
    assert response.status_code == 404
    assert response.json()["detail"] == "项目不存在"
    assert called is False


class _FakeYDL:
    def __init__(self, options: dict) -> None:
        self.options = options

    def __enter__(self) -> _FakeYDL:
        return self

    def __exit__(self, *args) -> bool:
        return False

    def extract_info(self, url: str, download: bool = True) -> dict:
        item_id = url.rsplit("/", 1)[-1]
        outtmpl = str(self.options["outtmpl"])
        path = Path(outtmpl.replace("%(id)s", item_id).replace("%(ext)s", "mp4"))
        path.write_bytes(b"fake-video")
        return {"id": item_id}


class _FailOnceYDL(_FakeYDL):
    """第一次调用抛 403 模拟匿名被拒，之后成功，验证两级回退。"""

    _failed = False

    def extract_info(self, url: str, download: bool = True) -> dict:
        if not _FailOnceYDL._failed:
            _FailOnceYDL._failed = True
            raise RuntimeError("HTTP Error 403: Forbidden")
        return super().extract_info(url, download=download)


def _patch_real_import_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """只替换 yt-dlp 与登录态，让 import_video 真正落盘以验证目录位置。"""
    monkeypatch.setattr(
        download_mod,
        "get_cookie_browser_spec",
        lambda: ("chrome", "Default", None, None),
    )
    monkeypatch.setattr(download_mod, "YoutubeDL", _FakeYDL)


def _patch_offline_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    failing_ep: int | None = None,
) -> None:
    monkeypatch.setattr(download_mod, "get_cookie_browser_spec", lambda: ("chrome", "Default", None, None))
    monkeypatch.setattr(download_mod, "YoutubeDL", _FakeYDL)

    def fake_import_video(source, db):
        if failing_ep is not None and source.title.endswith(f"EP{failing_ep}"):
            raise RuntimeError("导入失败")
        video = Video(
            title=source.title,
            source_type="local",
            file_path=source.path,
            status="downloaded",
        )
        db.add(video)
        db.commit()
        db.refresh(video)
        return video

    monkeypatch.setattr(download_mod, "import_video", fake_import_video)


def test_download_job_attaches_videos_to_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_factory
) -> None:
    _patch_offline_download(monkeypatch, tmp_path)
    project_id = _create_project(session_factory)
    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [
            {"ep": 1, "item_id": "111", "author_unique_id": "author"},
            {"ep": 3, "item_id": "333", "author_unique_id": "author"},
        ],
        project_id=project_id,
    )
    job = _wait_job(job_id)
    assert job["project_id"] == project_id
    assert [item["status"] for item in job["items"]] == ["done", "done"]
    with session_factory() as db:
        videos = db.execute(select(Video).order_by(Video.ep_no)).scalars().all()
    assert [(video.project_id, video.ep_no) for video in videos] == [
        (project_id, 1),
        (project_id, 3),
    ]


def test_download_job_skips_episode_already_in_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_factory
) -> None:
    _patch_offline_download(monkeypatch, tmp_path)
    project_id = _create_project(session_factory)
    with session_factory() as db:
        existing = Video(
            title="剧 EP1",
            source_type="local",
            file_path=str(tmp_path / "ep1.mp4"),
            status="downloaded",
            project_id=project_id,
            ep_no=1,
        )
        db.add(existing)
        db.commit()
        db.refresh(existing)
        existing_id = existing.id

    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [
            {"ep": 1, "item_id": "111", "author_unique_id": "author"},
            {"ep": 2, "item_id": "222", "author_unique_id": "author"},
        ],
        project_id=project_id,
    )
    job = _wait_job(job_id)

    assert job["status"] == "done"
    assert job["items"][0]["status"] == "done"
    assert job["items"][0]["video_id"] == existing_id
    assert "已在项目中" in job["items"][0]["error"]
    assert job["items"][1]["status"] == "done"
    with session_factory() as db:
        ep1_videos = db.execute(
            select(Video).where(Video.project_id == project_id, Video.ep_no == 1)
        ).scalars().all()
    assert len(ep1_videos) == 1


def test_download_job_failed_episode_not_attached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_factory
) -> None:
    _patch_offline_download(monkeypatch, tmp_path, failing_ep=2)
    project_id = _create_project(session_factory)
    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [
            {"ep": 1, "item_id": "111", "author_unique_id": "author"},
            {"ep": 2, "item_id": "222", "author_unique_id": "author"},
        ],
        project_id=project_id,
    )
    job = _wait_job(job_id)
    assert [item["status"] for item in job["items"]] == ["done", "failed"]
    with session_factory() as db:
        videos = db.execute(select(Video)).scalars().all()
    assert [(video.project_id, video.ep_no) for video in videos] == [(project_id, 1)]


def test_download_job_skips_attachment_when_project_full(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_factory
) -> None:
    _patch_offline_download(monkeypatch, tmp_path)
    project_id = _create_project(session_factory)
    with session_factory() as db:
        for ep in range(1, 11):
            db.add(
                Video(
                    title=f"第{ep}集",
                    project_id=project_id,
                    ep_no=ep,
                    status="downloaded",
                )
            )
        db.commit()

    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [{"ep": 11, "item_id": "111", "author_unique_id": "author"}],
        project_id=project_id,
    )
    job = _wait_job(job_id)
    item = job["items"][0]
    assert item["status"] == "done"
    assert "项目已满" in item["error"]
    with session_factory() as db:
        unattached = db.execute(
            select(Video).where(Video.project_id.is_(None))
        ).scalars().all()
    assert len(unattached) == 1
    assert unattached[0].ep_no is None


def test_download_job_saves_videos_into_project_dir(
    monkeypatch: pytest.MonkeyPatch, session_factory
) -> None:
    _patch_real_import_download(monkeypatch)
    project_id = _create_project(session_factory, "我的 剧:/第1季")
    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [{"ep": 1, "item_id": "111", "author_unique_id": "author"}],
        project_id=project_id,
    )
    job = _wait_job(job_id)
    assert job["items"][0]["status"] == "done"

    with session_factory() as db:
        video = db.execute(select(Video)).scalar_one()
    path = Path(video.file_path)
    expected_dir = (
        settings.data_dir / "videos" / f"{project_id}-我的 剧__第1季"
    )
    assert path.parent == expected_dir
    assert path.is_file()
    assert (video.project_id, video.ep_no) == (project_id, 1)
    # 临时下载目录整体清理，不留下重复视频
    assert not (settings.data_dir / "trending" / "downloads" / job_id).exists()


def test_download_job_without_project_keeps_videos_root(
    monkeypatch: pytest.MonkeyPatch, session_factory
) -> None:
    _patch_real_import_download(monkeypatch)
    job_id = download_mod.create_download_job(
        session_factory,
        "剧",
        [{"ep": 2, "item_id": "222", "author_unique_id": "author"}],
    )
    job = _wait_job(job_id)
    assert job["items"][0]["status"] == "done"

    with session_factory() as db:
        video = db.execute(select(Video)).scalar_one()
    assert Path(video.file_path).parent == settings.data_dir / "videos"


# ---- 刷新走内网榜单接口：只更新名次，不重新抓取 TikTok ----


def test_merge_ranking_ranks_updates_and_sorts() -> None:
    items = [
        {"drama_id": "a", "title": "Alpha", "rank": 3, "cover": "a.jpg"},
        {"drama_id": "b", "title": "Beta", "rank": 1, "cover": "b.jpg"},
        {"drama_id": "c", "title": "Gamma", "rank": 2, "cover": "c.jpg"},
    ]
    entries = [
        {"title": "Alpha", "rank": 1},
        {"title": "Gamma", "rank": 3},
        {"title": "Beta", "rank": 2},
    ]
    merged, unmatched = scraper._merge_ranking_ranks(items, entries)
    assert unmatched == 0
    assert [item["drama_id"] for item in merged] == ["a", "b", "c"]
    # 旧字段保留，只有名次被更新
    assert merged[0] == {"drama_id": "a", "title": "Alpha", "rank": 1, "cover": "a.jpg"}


def test_merge_ranking_ranks_counts_unmatched_and_uses_substring() -> None:
    items = [{"drama_id": "a", "title": "Alpha 短剧", "rank": 5}]
    entries = [
        {"title": "Alpha", "rank": 2},
        {"title": "新剧 Delta", "rank": 3},
        {"title": "", "rank": 4},
    ]
    merged, unmatched = scraper._merge_ranking_ranks(items, entries)
    # 包含匹配命中一条，其余两条（新剧、空标题）算未匹配
    assert unmatched == 2
    assert merged[0]["rank"] == 2


def test_refresh_uses_internal_ranks_when_all_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "old",
            "updated_label": "Updated on 12/09",
            "items": [
                {"drama_id": "a", "title": "Alpha", "rank": 2},
                {"drama_id": "b", "title": "Beta", "rank": 1},
            ],
        }
    )
    monkeypatch.setattr(
        scraper.ranking_source,
        "fetch_ranking_entries",
        lambda: [{"title": "Alpha", "rank": 1}, {"title": "Beta", "rank": 2}],
    )
    monkeypatch.setattr(
        scraper,
        "_scrape_ranking",
        lambda: pytest.fail("全部命中时不应启动浏览器抓取"),
    )

    result = scraper.fetch_ranking(refresh=True)
    assert result["from_cache"] is False
    assert [item["rank"] for item in result["items"]] == [1, 2]
    assert [item["title"] for item in result["items"]] == ["Alpha", "Beta"]
    assert result["updated_label"] == "Updated on 12/09"


def test_refresh_falls_back_to_scrape_when_new_drama_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "old",
            "updated_label": None,
            "items": [{"drama_id": "a", "title": "Alpha", "rank": 1}],
        }
    )
    monkeypatch.setattr(
        scraper.ranking_source,
        "fetch_ranking_entries",
        lambda: [{"title": "Alpha", "rank": 1}, {"title": "新剧", "rank": 2}],
    )
    monkeypatch.setattr(
        scraper,
        "_scrape_ranking",
        lambda: ([{"drama_id": "a", "title": "Alpha", "rank": 1}], "label"),
    )

    result = scraper.fetch_ranking(refresh=True)
    # 出现本地没有的新剧 → 完整抓取拿到完整记录
    assert result["from_cache"] is False
    assert result["updated_label"] == "label"


def test_refresh_falls_back_to_scrape_when_internal_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "old",
            "updated_label": None,
            "items": [{"drama_id": "a", "title": "Alpha", "rank": 1}],
        }
    )
    monkeypatch.setattr(scraper.ranking_source, "fetch_ranking_entries", lambda: None)
    monkeypatch.setattr(
        scraper,
        "_scrape_ranking",
        lambda: ([{"drama_id": "a", "title": "Alpha", "rank": 1}], "label"),
    )

    result = scraper.fetch_ranking(refresh=True)
    assert result["from_cache"] is False
    assert result["updated_label"] == "label"

"""热播榜封面缓存测试：全部离线，下载与缩略图都用本地生成的数据模拟。"""

from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from apps.analyze.api import trending as trending_api
from apps.analyze.trending import cache, covers
from core.config import settings


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "dt_data"
    data_dir.mkdir()
    monkeypatch.setattr(settings, "data_dir", data_dir)
    return data_dir


def _image_bytes(size: tuple[int, int] = (640, 360)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (180, 50, 60)).save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def iter_bytes(self, chunk_size: int = 65536):
        chunk_size = max(1, chunk_size)
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]


class _FakeStream:
    """模拟 httpx.stream 返回的上下文管理器。"""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def __enter__(self) -> _FakeResponse:
        return self._response

    def __exit__(self, *exc_info: object) -> bool:
        return False


def test_ensure_cover_downloads_and_builds_thumbnail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []

    def fake_get(method: str, url: str, **kwargs: object) -> _FakeStream:
        calls.append((url, kwargs))
        return _FakeStream(_FakeResponse(content=_image_bytes((360, 640))))

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    path = covers.ensure_cover("7712017869063869446", "https://img.example/cover.jpg")

    assert path == covers.cover_path("7712017869063869446")
    assert path is not None and path.is_file()
    assert calls[0][0] == "https://img.example/cover.jpg"
    assert calls[0][1]["headers"] == {
        "Referer": "https://www.tiktok.com/",
    }
    assert calls[0][1]["timeout"] == covers.DOWNLOAD_TIMEOUT_SECONDS
    assert calls[0][1]["follow_redirects"] is True
    with Image.open(path) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        assert image.size == (320, 180)


def test_ensure_cover_uses_fresh_cache_without_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = covers.cover_path("42")
    path.write_bytes(_image_bytes((320, 180)))

    def fail_get(*args: object, **kwargs: object) -> None:
        raise AssertionError("缓存未过期时不应请求网络")

    monkeypatch.setattr(covers.httpx, "stream", fail_get)
    assert covers.ensure_cover("42", "https://img.example/cover.jpg") == path


def test_ensure_cover_refreshes_stale_file(monkeypatch: pytest.MonkeyPatch) -> None:
    path = covers.cover_path("42")
    path.write_bytes(b"stale")
    old = time.time() - (covers.DEFAULT_MAX_AGE_DAYS + 1) * 86_400
    os.utime(path, (old, old))

    monkeypatch.setattr(
        covers.httpx,
        "stream",
        lambda *args, **kwargs: _FakeStream(
            _FakeResponse(content=_image_bytes((640, 360)))
        ),
    )
    result = covers.ensure_cover("42", "https://img.example/cover.jpg")

    assert result == path
    assert path.stat().st_mtime > old
    with Image.open(path) as image:
        assert image.size == (320, 180)


@pytest.mark.parametrize("failure", ["exception", "non_200"])
def test_ensure_cover_keeps_stale_file_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    path = covers.cover_path("42")
    path.write_bytes(b"old-cover")
    old = time.time() - (covers.DEFAULT_MAX_AGE_DAYS + 1) * 86_400
    os.utime(path, (old, old))

    def fake_get(*args: object, **kwargs: object) -> _FakeStream:
        if failure == "exception":
            raise RuntimeError("network down")
        return _FakeStream(_FakeResponse(status_code=403))

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    assert covers.ensure_cover("42", "https://img.example/cover.jpg") == path
    assert path.read_bytes() == b"old-cover"


def test_ensure_cover_returns_none_when_download_fails_without_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network down")

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    assert covers.ensure_cover("42", "https://img.example/cover.jpg") is None
    assert not covers.cover_path("42").exists()


def test_ensure_cover_handles_invalid_image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        covers.httpx,
        "stream",
        lambda *args, **kwargs: _FakeStream(_FakeResponse(content=b"not-an-image")),
    )
    assert covers.ensure_cover("42", "https://img.example/cover.jpg") is None
    assert not covers.cover_path("42").exists()


def test_prefetch_covers_skips_items_without_cover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        covers, "ensure_cover", lambda *args, **kwargs: calls.append(args)
    )

    covers.prefetch_covers(
        [
            {"drama_id": "1", "cover": None},
            {"drama_id": "2"},
            {"drama_id": "", "cover": "https://img.example/x.jpg"},
            None,
        ]
    )
    time.sleep(0.05)
    assert calls == []


def test_prefetch_covers_does_not_block_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[tuple[str, str]] = []

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> None:
        entered.set()
        release.wait(2)
        calls.append((drama_id, url))

    monkeypatch.setattr(covers, "ensure_cover", fake_ensure)
    covers.prefetch_covers(
        [{"drama_id": "7", "cover": "https://img.example/a.jpg"}]
    )

    assert entered.wait(2)
    # 调用方已返回时下载仍被阻塞，说明预取在后台执行
    assert calls == []
    release.set()
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [("7", "https://img.example/a.jpg")]


def test_prefetch_one_skips_inflight_drama(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("同一 drama_id 下载中不应重复触发")

    monkeypatch.setattr(covers, "ensure_cover", fail_ensure)
    with covers._inflight_lock:
        covers._inflight.add("9")
    try:
        covers._prefetch_one("9", "https://img.example/x.jpg")
    finally:
        with covers._inflight_lock:
            covers._inflight.discard("9")


def test_ensure_full_cover_uses_fresh_cache_without_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = covers.full_cover_path("42")
    path.write_bytes(b"cached-full-cover")

    def fail_get(*args: object, **kwargs: object) -> None:
        raise AssertionError("原图缓存未过期时不应请求网络")

    monkeypatch.setattr(covers.httpx, "stream", fail_get)
    assert covers.ensure_full_cover("42", "https://img.example/cover.jpg") == path


def test_ensure_full_cover_keeps_jpeg_bytes_without_reencoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []
    raw = b"\xff\xd8raw-jpeg-bytes"

    def fake_get(method: str, url: str, **kwargs: object) -> _FakeStream:
        calls.append((url, kwargs))
        return _FakeStream(
            _FakeResponse(
                content=raw, headers={"content-type": "image/jpeg; charset=binary"}
            )
        )

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    path = covers.ensure_full_cover("42", "https://img.example/cover.jpg")

    assert path == covers.full_cover_path("42")
    assert path is not None and path.read_bytes() == raw
    assert calls[0][1]["headers"] == {
        "Referer": "https://www.tiktok.com/",
    }
    assert calls[0][1]["timeout"] == covers.FULL_DOWNLOAD_TIMEOUT_SECONDS
    assert calls[0][1]["follow_redirects"] is True


def test_ensure_full_cover_converts_png_to_jpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        covers.httpx,
        "stream",
        lambda *args, **kwargs: _FakeStream(
            _FakeResponse(
                content=_image_bytes((640, 960)),
                headers={"content-type": "image/png"},
            )
        ),
    )
    path = covers.ensure_full_cover("42", "https://img.example/cover.png")

    assert path is not None and path.is_file()
    with Image.open(path) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        assert image.size == (640, 960)


@pytest.mark.parametrize("failure", ["exception", "non_200"])
def test_ensure_full_cover_keeps_stale_file_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    path = covers.full_cover_path("42")
    path.write_bytes(b"old-full-cover")
    old = time.time() - (covers.DEFAULT_MAX_AGE_DAYS + 1) * 86_400
    os.utime(path, (old, old))

    def fake_get(*args: object, **kwargs: object) -> _FakeStream:
        if failure == "exception":
            raise RuntimeError("network down")
        return _FakeStream(_FakeResponse(status_code=403))

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    assert covers.ensure_full_cover("42", "https://img.example/cover.jpg") == path
    assert path.read_bytes() == b"old-full-cover"


def test_ensure_full_cover_returns_none_when_download_fails_without_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network down")

    monkeypatch.setattr(covers.httpx, "stream", fake_get)
    assert covers.ensure_full_cover("42", "https://img.example/cover.jpg") is None
    assert not covers.full_cover_path("42").exists()


def test_ensure_full_cover_handles_invalid_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        covers.httpx,
        "stream",
        lambda *args, **kwargs: _FakeStream(
            _FakeResponse(
                content=b"not-an-image", headers={"content-type": "image/webp"}
            )
        ),
    )
    assert covers.ensure_full_cover("42", "https://img.example/cover.webp") is None
    assert not covers.full_cover_path("42").exists()


def test_prefetch_full_covers_skips_items_without_cover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        covers, "ensure_full_cover", lambda *args, **kwargs: calls.append(args)
    )

    covers.prefetch_full_covers(
        [
            {"drama_id": "1", "cover": None},
            {"drama_id": "2"},
            {"drama_id": "", "cover": "https://img.example/x.jpg"},
            None,
        ]
    )
    time.sleep(0.05)
    assert calls == []


def test_prefetch_full_one_skips_inflight_drama(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("同一 drama_id 原图下载中不应重复触发")

    monkeypatch.setattr(covers, "ensure_full_cover", fail_ensure)
    with covers._full_inflight_lock:
        covers._full_inflight.add("9")
    try:
        covers._prefetch_full_one("9", "https://img.example/x.jpg")
    finally:
        with covers._full_inflight_lock:
            covers._full_inflight.discard("9")


def test_prefetch_full_covers_uses_limited_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []
    monkeypatch.setattr(
        covers, "ensure_full_cover", lambda *args, **kwargs: seen.append(1)
    )
    original = covers.ThreadPoolExecutor

    def fake_pool(max_workers: int) -> object:
        seen.append(max_workers)
        return original(max_workers=max_workers)

    monkeypatch.setattr(covers, "ThreadPoolExecutor", fake_pool)
    covers.prefetch_full_covers(
        [{"drama_id": "1", "cover": "https://img.example/a.jpg"}]
    )
    deadline = time.monotonic() + 2
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    # 原图预取固定 2 线程（放缓节奏防反爬），与缩略图互不挤占
    assert seen and seen[0] == 2


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(trending_api.router)
    return TestClient(app)


def test_cover_api_serves_local_file(client: TestClient) -> None:
    payload = _image_bytes((320, 180))
    covers.cover_path("7712017869063869446").write_bytes(payload)

    response = client.get("/api/trending/cover/7712017869063869446")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == payload


def test_cover_api_normalizes_numeric_id(client: TestClient) -> None:
    covers.cover_path("42").write_bytes(_image_bytes((320, 180)))
    assert client.get("/api/trending/cover/0042").status_code == 200


def test_cover_api_rejects_non_numeric_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("非法 ID 不应触发下载")

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_cover", fail_ensure)
    response = client.get("/api/trending/cover/not-a-number")
    assert response.status_code == 404
    assert response.json() == {"detail": "封面不可用"}


def test_cover_api_returns_404_when_generation_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "2026-12-04T00:00:00+00:00",
            "updated_label": None,
            "items": [{"drama_id": "42", "cover": "https://img.example/cover.jpg"}],
        }
    )
    captured: dict[str, str] = {}

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> None:
        captured.update(drama_id=drama_id, url=url)

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_cover", fake_ensure)
    response = client.get("/api/trending/cover/42")

    assert response.status_code == 404
    assert response.json() == {"detail": "封面不可用"}
    assert captured == {"drama_id": "42", "url": "https://img.example/cover.jpg"}


def test_cover_api_returns_404_without_ranking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("没有榜单缓存时不应尝试下载")

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_cover", fail_ensure)
    response = client.get("/api/trending/cover/999")
    assert response.status_code == 404
    assert response.json() == {"detail": "封面不可用"}


def test_cover_api_generates_cover_from_ranking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "2026-12-04T00:00:00+00:00",
            "updated_label": None,
            "items": [{"drama_id": "42", "cover": "https://img.example/cover.jpg"}],
        }
    )

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> Path:
        path = covers.cover_path(drama_id)
        path.write_bytes(_image_bytes((320, 180)))
        return path

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_cover", fake_ensure)
    response = client.get("/api/trending/cover/42")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


def test_cover_api_uses_expired_ranking_cache_for_url(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "2026-12-03T00:00:00+00:00",
            "updated_label": None,
            "items": [{"drama_id": "42", "cover": "https://img.example/cover.jpg"}],
        }
    )
    path = cache.ranking_cache_path()
    old = time.time() - cache.RANKING_CACHE_TTL - 5
    os.utime(path, (old, old))

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> Path:
        cover = covers.cover_path(drama_id)
        cover.write_bytes(_image_bytes((320, 180)))
        return cover

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_cover", fake_ensure)
    assert client.get("/api/trending/cover/42").status_code == 200


def test_full_cover_api_serves_local_file(client: TestClient) -> None:
    payload = _image_bytes((1080, 1920))
    covers.full_cover_path("7712017869063869446").write_bytes(payload)

    response = client.get("/api/trending/cover/7712017869063869446/full")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "public, max-age=3600"
    assert response.content == payload


def test_full_cover_api_normalizes_numeric_id(client: TestClient) -> None:
    covers.full_cover_path("42").write_bytes(_image_bytes((1080, 1920)))
    assert client.get("/api/trending/cover/0042/full").status_code == 200


def test_full_cover_api_rejects_non_numeric_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("非法 ID 不应触发下载")

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_full_cover", fail_ensure)
    response = client.get("/api/trending/cover/not-a-number/full")
    assert response.status_code == 404
    assert response.json() == {"detail": "原图不可用"}


def test_full_cover_api_generates_full_cover_from_ranking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "2026-12-04T00:00:00+00:00",
            "updated_label": None,
            "items": [{"drama_id": "42", "cover": "https://img.example/cover.jpg"}],
        }
    )
    captured: dict[str, str] = {}

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> Path:
        captured.update(drama_id=drama_id, url=url)
        path = covers.full_cover_path(drama_id)
        path.write_bytes(_image_bytes((1080, 1920)))
        return path

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_full_cover", fake_ensure)
    response = client.get("/api/trending/cover/42/full")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert captured == {"drama_id": "42", "url": "https://img.example/cover.jpg"}


def test_full_cover_api_returns_404_when_generation_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.save_ranking(
        {
            "fetched_at": "2026-12-04T00:00:00+00:00",
            "updated_label": None,
            "items": [{"drama_id": "42", "cover": "https://img.example/cover.jpg"}],
        }
    )
    captured: dict[str, str] = {}

    def fake_ensure(drama_id: str, url: str, **kwargs: object) -> None:
        captured.update(drama_id=drama_id, url=url)

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_full_cover", fake_ensure)
    response = client.get("/api/trending/cover/42/full")

    assert response.status_code == 404
    assert response.json() == {"detail": "原图不可用"}
    assert captured == {"drama_id": "42", "url": "https://img.example/cover.jpg"}


def test_full_cover_api_returns_404_without_ranking(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_ensure(*args: object, **kwargs: object) -> None:
        raise AssertionError("没有榜单缓存时不应尝试下载")

    monkeypatch.setattr("apps.analyze.trending.covers.ensure_full_cover", fail_ensure)
    response = client.get("/api/trending/cover/999/full")
    assert response.status_code == 404
    assert response.json() == {"detail": "原图不可用"}

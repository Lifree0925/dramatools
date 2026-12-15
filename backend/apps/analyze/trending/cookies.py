"""选择用户浏览器，并在该浏览器的现有用户配置文件中直接采集 TikTok 页面。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from core.config import settings
from core.subprocess_utils import run_hidden

AUTH_ERROR_MESSAGE = "TikTok 未登录，请在打开的浏览器中登录后重新采集"
_CHROME_EPOCH_OFFSET = 11644473600
_logger = logging.getLogger(__name__)


class TrendingAuthError(Exception):
    """当前浏览器未登录 TikTok。"""


def login_cookie_file() -> Path:
    """应用内登录/导入导出的登录态文件，采集与下载共用。"""
    return settings.data_dir / "trending" / "tiktok-cookies.txt"


def _browser_marker_path() -> Path:
    return settings.data_dir / "trending" / "browser.txt"


def _read_browser() -> str:
    try:
        browser = _browser_marker_path().read_text(encoding="utf-8").strip()
    except OSError:
        return "system"
    return browser if browser in {"system", "chrome", "edge", "firefox"} else "system"


def _proxy_marker_path() -> Path:
    return settings.data_dir / "trending" / "proxy.txt"


def _browser_user_data(browser: str) -> Path:
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        if browser == "chrome":
            return local / "Google" / "Chrome" / "User Data"
        if browser == "edge":
            return local / "Microsoft" / "Edge" / "User Data"
        roaming = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return roaming / "Mozilla" / "Firefox"
    if sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
        if browser == "chrome":
            return root / "Google" / "Chrome"
        if browser == "edge":
            return root / "Microsoft Edge"
        return root / "Firefox"
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    if browser == "chrome":
        return root / "google-chrome"
    if browser == "edge":
        return root / "microsoft-edge"
    return Path.home() / ".mozilla" / "firefox"


def _profile_path(browser: str) -> Path:
    root = _browser_user_data(browser)
    try:
        state = json.loads((root / "Local State").read_text(encoding="utf-8"))
        profile = str(state.get("profile", {}).get("last_used") or "Default")
    except (OSError, json.JSONDecodeError, AttributeError):
        profile = "Default"
    if not (root / profile).is_dir():
        profile = "Default"
    return root / profile


def _firefox_profile() -> Path:
    root = _browser_user_data("firefox")
    try:
        lines = (root / "profiles.ini").read_text(encoding="utf-8").splitlines()
    except OSError:
        raise RuntimeError("未找到 Firefox 用户配置文件") from None
    sections: list[dict[str, str]] = []
    section: dict[str, str] = {}
    for line in [*lines, "[end]"]:
        if line.startswith("[") and line.endswith("]"):
            if section:
                sections.append(section)
            section = {}
        elif "=" in line:
            key, value = line.split("=", 1)
            section[key] = value
    selected = next((item for item in sections if item.get("Default") == "1"), None)
    if selected is None:
        raise RuntimeError("未找到 Firefox 默认用户配置文件")
    profile = Path(selected["Path"])
    if selected.get("IsRelative") == "1":
        profile = root / profile
    if not profile.is_dir():
        raise RuntimeError("Firefox 默认用户配置文件不存在")
    return profile


def _registered_browser_executable(browser: str) -> Path | None:
    if sys.platform != "win32":
        return None
    executable_name = {
        "chrome": "chrome.exe",
        "edge": "msedge.exe",
        "firefox": "firefox.exe",
    }[browser]
    try:
        import winreg

        subkeys = (
            rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{executable_name}",
            rf"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{executable_name}",
        )
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for subkey in subkeys:
                try:
                    key = winreg.OpenKey(hive, subkey)
                except OSError:
                    continue
                try:
                    value, _ = winreg.QueryValueEx(key, "")
                except OSError:
                    continue
                finally:
                    winreg.CloseKey(key)
                candidate = Path(str(value).strip().strip('"'))
                if candidate.is_file():
                    return candidate
    except (ImportError, KeyError, OSError, TypeError):
        pass
    return None


def _browser_executable(browser: str) -> Path | None:
    registered = _registered_browser_executable(browser)
    if registered is not None:
        return registered

    candidates: list[Path] = []
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        program_files_x86 = Path(
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        )
        if browser == "chrome":
            candidates.extend((
                local / "Google" / "Chrome" / "Application" / "chrome.exe",
                program_files / "Google" / "Chrome" / "Application" / "chrome.exe",
                program_files_x86 / "Google" / "Chrome" / "Application" / "chrome.exe",
            ))
        elif browser == "edge":
            candidates.extend((
                program_files_x86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                program_files / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                local / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ))
        else:
            candidates.extend((
                program_files / "Mozilla Firefox" / "firefox.exe",
                program_files_x86 / "Mozilla Firefox" / "firefox.exe",
            ))
        command = shutil.which(
            "chrome" if browser == "chrome"
            else "msedge" if browser == "edge"
            else "firefox"
        )
    elif sys.platform == "darwin":
        paths = {
            "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "edge": "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "firefox": "/Applications/Firefox.app/Contents/MacOS/firefox",
        }
        candidates.append(Path(paths[browser]))
        command = None
    else:
        commands = {
            "chrome": ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"),
            "edge": ("microsoft-edge", "microsoft-edge-stable"),
            "firefox": ("firefox",),
        }[browser]
        for item in commands:
            resolved = shutil.which(item)
            if resolved:
                return Path(resolved)
        command = None

    if command:
        return Path(command)
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _resolve_browser(browser: str) -> str:
    if browser != "system":
        return browser
    if sys.platform == "win32":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            )
            prog_id, _ = winreg.QueryValueEx(key, "ProgId")
            winreg.CloseKey(key)
        except OSError:
            prog_id = ""
        normalized = prog_id.lower()
        if "chrome" in normalized:
            return "chrome"
        if "msedge" in normalized or "microsoftedge" in normalized:
            return "edge"
        if "firefox" in normalized:
            return "firefox"
        raise RuntimeError("系统默认浏览器暂不支持，请选择 Chrome、Edge 或 Firefox")
    if sys.platform == "linux":
        try:
            result = run_hidden(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            name = result.stdout.strip().lower()
        except (OSError, subprocess.TimeoutExpired):
            name = ""
    else:
        try:
            name = (webbrowser.get().name or "").lower()
        except webbrowser.Error as exc:
            raise RuntimeError("无法识别系统默认浏览器，请手动选择 Chrome、Edge 或 Firefox") from exc
    if "chrome" in name or "chromium" in name:
        return "chrome"
    if "edge" in name:
        return "edge"
    if "firefox" in name:
        return "firefox"
    raise RuntimeError("系统默认浏览器暂不支持，请选择 Chrome、Edge 或 Firefox")


def _ensure_browser_available(browser: str) -> None:
    if browser == "firefox":
        _firefox_profile()
        if sys.platform == "win32":
            installed = any(
                (Path(os.environ.get(name, "")) / "Mozilla Firefox" / "firefox.exe").is_file()
                for name in ("PROGRAMFILES", "PROGRAMFILES(X86)")
            )
        else:
            installed = shutil.which("firefox") is not None
        if not installed:
            raise RuntimeError("未找到 Firefox，请确认浏览器已安装")
        return
    if not _browser_user_data(browser).is_dir():
        label = "Chrome" if browser == "chrome" else "Edge"
        raise RuntimeError(f"未找到 {label} 用户配置文件，请确认浏览器已安装并至少启动过一次")


def collection_proxy() -> str | None:
    try:
        return _proxy_marker_path().read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def proxy_preference() -> str:
    return collection_proxy() or ""


def set_proxy(raw_proxy: str) -> dict[str, str]:
    value = raw_proxy.strip()
    path = _proxy_marker_path()
    if not value:
        path.unlink(missing_ok=True)
        return {"proxy": ""}

    candidate = value if "://" in value else f"http://{value}"
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("代理地址仅支持 http:// 或 https://")
    if parsed.username or parsed.password:
        raise ValueError("代理地址不能包含账号或密码")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理端口无效") from exc
    if not parsed.hostname or not port:
        raise ValueError("代理地址需包含主机和端口，例如 http://127.0.0.1:7897")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("代理地址不能包含路径、查询参数或片段")

    normalized = urlunsplit((parsed.scheme.lower(), parsed.netloc, "", "", ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(normalized, encoding="utf-8")
    os.replace(temp, path)
    return {"proxy": normalized}


def browser_preference() -> str:
    return _read_browser()


def set_browser(browser: str) -> dict[str, str]:
    if browser not in {"system", "chrome", "edge", "firefox"}:
        raise ValueError("请选择系统默认浏览器、Chrome、Edge 或 Firefox")
    resolved = _resolve_browser(browser)
    _ensure_browser_available(resolved)
    path = _browser_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(browser, encoding="utf-8")
    return {"browser": browser}


def get_browser_profile() -> tuple[str, Path, str | None]:
    browser = _resolve_browser(_read_browser())
    _ensure_browser_available(browser)
    if browser == "firefox":
        return browser, _firefox_profile(), None
    return browser, _browser_user_data(browser), _profile_path(browser).name


def get_cookie_browser_spec() -> tuple[str, str | None, None, None]:
    browser, profile_path, profile_name = get_browser_profile()
    profile = str(profile_path if browser == "firefox" else profile_name)
    return browser, profile, None, None


def parse_netscape_cookies(path: Path | None = None) -> list[dict[str, Any]]:
    """把 Netscape cookie 文件转成 Playwright add_cookies 格式，跳过过期行。

    WSL 部署时采集浏览器（Linux Chrome）的 profile 里没有 TikTok 登录态，
    登录态只能来自应用内登录/导入导出的 cookie 文件，因此采集注入要能吃这个文件。
    """
    target = path or login_cookie_file()
    cookies: list[dict[str, Any]] = []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return cookies
    now = time.time()
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.rstrip("\r\n").split("\t")
        if len(fields) != 7:
            continue
        domain, _, path, secure, expires_raw, name, value = fields
        if not name or not value or "tiktok.com" not in domain.lower():
            continue
        try:
            expires = int(expires_raw)
        except ValueError:
            continue
        if expires > 0 and expires < now:
            continue
        item: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path or "/",
            "secure": secure.upper() == "TRUE",
        }
        # Netscape 0 表示会话 cookie，Playwright 用 -1 表示；过期行已被过滤
        item["expires"] = expires if expires > 0 else -1
        cookies.append(item)
    return cookies


def get_playwright_cookies() -> list[dict[str, Any]]:
    # 优先用登录态文件：它由登录/导入流程维护，采集与下载共用同一份登录态
    from_file = parse_netscape_cookies()
    if any(cookie["name"] == "sessionid" for cookie in from_file):
        return from_file
    browser_spec = get_cookie_browser_spec()
    try:
        from yt_dlp import YoutubeDL

        ydl_options: dict[str, Any] = {
            "cookiesfrombrowser": browser_spec,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
        }
        with YoutubeDL(cast(Any, ydl_options)) as ydl:
            source = [
                cookie for cookie in ydl.cookiejar
                if "tiktok.com" in str(cookie.domain or "").lower()
                and cookie.name
                and cookie.value
            ]
    except Exception as exc:
        _logger.warning("从所选浏览器读取 TikTok 登录数据失败")
        raise TrendingAuthError(
            "无法读取浏览器登录信息，请关闭浏览器后重试"
        ) from exc

    if not any(cookie.name == "sessionid" for cookie in source):
        raise TrendingAuthError(AUTH_ERROR_MESSAGE)

    result: list[dict[str, Any]] = []
    for cookie in source:
        expires = cookie.expires
        if expires and expires > 1_000_000_000_000:
            expires = expires / 1_000_000 - _CHROME_EPOCH_OFFSET
        if expires and expires <= time.time():
            continue
        item: dict[str, Any] = {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "secure": bool(cookie.secure),
            "httpOnly": bool(getattr(cookie, "_rest", {}).get("HttpOnly")),
        }
        if expires and 0 < expires <= 253402300799:
            item["expires"] = int(expires)
        result.append(item)
    return result


def launch_collection_browser(playwright: Any) -> tuple[Any, Any]:
    browser, _, _ = get_browser_profile()
    executable = _browser_executable(browser)
    cookies = get_playwright_cookies()
    proxy = collection_proxy()
    if sys.platform == "win32":
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    elif sys.platform == "darwin":
        user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    else:
        user_agent = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    if browser == "firefox":
        options: dict[str, Any] = {"headless": True}
        if executable:
            options["executable_path"] = str(executable)
        if proxy:
            options["proxy"] = {"server": proxy}
        instance = playwright.firefox.launch(**options)
    else:
        options = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled"],
            "ignore_default_args": ["--enable-automation"],
            "proxy": {"server": proxy} if proxy else {"server": "direct://"},
        }
        if executable:
            options["executable_path"] = str(executable)
        else:
            options["channel"] = "chrome" if browser == "chrome" else "msedge"
        instance = playwright.chromium.launch(**options)
    try:
        version = str(instance.version)
        if browser == "firefox":
            platform = {
                "win32": "Windows NT 10.0; Win64; x64",
                "darwin": "Macintosh; Intel Mac OS X 10.15",
            }.get(sys.platform, "X11; Linux x86_64")
            user_agent = (
                f"Mozilla/5.0 ({platform}; rv:{version}) "
                f"Gecko/20100101 Firefox/{version}"
            )
        else:
            platform = {
                "win32": "Windows NT 10.0; Win64; x64",
                "darwin": "Macintosh; Intel Mac OS X 10_15_7",
            }.get(sys.platform, "X11; Linux x86_64")
            user_agent = (
                f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{version} Safari/537.36"
            )
            if browser == "edge":
                user_agent += f" Edg/{version}"
        context = instance.new_context(
            user_agent=user_agent,
            locale="en-US",
            viewport={"width": 1440, "height": 900},
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )
        context.add_cookies(cookies)
        return instance, context
    except Exception:
        instance.close()
        raise


def check_tiktok_login(context: Any, page: Any | None = None) -> None:
    try:
        cookies = context.cookies(["https://www.tiktok.com"])
    except Exception:  # noqa: BLE001 登录态探测失败按未登录处理
        cookies = []
    if not any(
        cookie.get("name") == "sessionid"
        and cookie.get("value")
        and "tiktok.com" in str(cookie.get("domain") or "").lower()
        for cookie in cookies
    ):
        raise TrendingAuthError(AUTH_ERROR_MESSAGE)
    if page is not None and any(marker in str(page.url).lower() for marker in ("/login", "/passport")):
        raise TrendingAuthError(AUTH_ERROR_MESSAGE)


def classify_browser_error(exc: Exception) -> str:
    message = str(exc).lower()
    if any(token in message for token in (
        "err_proxy_connection_failed",
        "err_tunnel_connection_failed",
        "proxy authentication required",
        "err_proxy_auth_unsupported",
    )):
        return "代理连接失败，请检查手动填写的代理地址以及 Clash Verge 是否运行"
    if any(token in message for token in (
        "err_internet_disconnected",
        "err_name_not_resolved",
        "err_connection_timed_out",
        "err_connection_reset",
        "net::err_timed_out",
        "timeout",
        "timed out",
        "name not resolved",
    )):
        return "网络不佳，TikTok 页面加载失败，请检查网络后重试"
    if any(marker in message for marker in (
        "user data directory is already in use",
        "processsingleton",
        "already running",
        "profile is in use",
        "profile locked",
    )):
        return "请先完全退出浏览器，再重新开始采集"
    if any(marker in message for marker in (
        "chromium distribution",
        "browser executable",
        "executable doesn't exist",
    )):
        return "未找到 Chrome、Edge 或 Firefox 的安装位置，请重新选择浏览器"
    if isinstance(exc, TrendingAuthError):
        return str(exc)
    if any(marker in message for marker in ("未找到", "暂不支持", "请先完全退出")):
        return str(exc)
    return "TikTok 网页采集失败，请检查网络或稍后重试"

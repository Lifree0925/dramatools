"""应用内 TikTok 登录：独立持久化浏览器配置，登录后直接导出 cookie 文件。

Windows Chrome 127+ 的 cookie 采用应用绑定加密，yt-dlp 的 cookiesfrombrowser
读不出登录态。Playwright 读的是浏览器内存中的明文 cookie，不触发系统解密，
因此这里启动一个独立配置的可见 Chrome，让用户登录后把登录态写成 Netscape
cookie 文件，供下载流程通过 cookiefile 复用。
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, cast

from apps.analyze.trending.cookies import (
    _browser_executable,
    collection_proxy,
    get_browser_profile,
    login_cookie_file,
)
from core.config import settings

logger = logging.getLogger(__name__)

_TIKTOK_URL = "https://www.tiktok.com/"
# 登录是用户手动操作，轮询间隔只影响发现登录成功的延迟
_POLL_INTERVAL_S = 2.0
_LOGIN_TIMEOUT_S = 300.0
_PAGE_TIMEOUT_MS = 60_000
_ERROR_MAX_LEN = 200
_WAITING_MESSAGE = "请在打开的浏览器中登录 TikTok"

_STATUS_LOCK = threading.Lock()
# mode 区分正在运行的登录流程（browser=应用内浏览器登录，import=导入本机 Chrome）
_STATUS: dict[str, str] = {"status": "idle", "message": "未登录", "mode": ""}
_LOGIN_THREAD: threading.Thread | None = None


def login_profile_dir() -> Path:
    """独立的浏览器配置目录，避免读写用户日常 Chrome 配置。"""
    return settings.data_dir / "browser" / "tiktok-profile"


def _clean_field(value: str) -> str:
    # cookie 值理论上不含制表符/换行，防御性替换避免写坏 Netscape 行结构
    return value.replace("\t", "%09").replace("\r", "%0D").replace("\n", "%0A")


def write_netscape_cookies(
    cookies: list[dict[str, Any]], path: Path | None = None
) -> Path:
    """把 Playwright cookie 写成 Netscape 文件；先写临时文件再替换。"""
    target = path or login_cookie_file()
    target.parent.mkdir(parents=True, exist_ok=True)

    lines = ["# Netscape HTTP Cookie File"]
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if not name or not value:
            continue
        domain = str(cookie.get("domain") or "")
        raw_expires = cookie.get("expires")
        try:
            expires = int(raw_expires) if raw_expires is not None else 0
        except (TypeError, ValueError):
            expires = 0
        lines.append(
            "\t".join(
                (
                    _clean_field(domain),
                    "TRUE" if domain.startswith(".") else "FALSE",
                    _clean_field(str(cookie.get("path") or "/")),
                    "TRUE" if cookie.get("secure") else "FALSE",
                    str(max(0, expires)),
                    _clean_field(name),
                    _clean_field(value),
                )
            )
        )

    temp = target.with_name(target.name + ".tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # sessionid 是明文登录凭据，收紧到仅本人可读
    with contextlib.suppress(OSError):
        os.chmod(temp, 0o600)
    os.replace(temp, target)
    return target


def has_login_cookie(path: Path | None = None) -> bool:
    """cookie 文件存在且含 sessionid 行时才可视为已登录。"""
    target = path or login_cookie_file()
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip() or line.startswith("#"):
                    continue
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) == 7 and fields[5] == "sessionid" and fields[6]:
                    return True
    except OSError:
        return False
    return False


def login_status() -> dict[str, Any]:
    with _STATUS_LOCK:
        status = _STATUS["status"]
        message = _STATUS["message"]
        mode = _STATUS.get("mode") or None
    return {
        "status": status,
        "message": message,
        "has_cookie": has_login_cookie(),
        "mode": mode,
    }


def start_login() -> dict[str, Any]:
    """已有登录线程时复用；否则启动后台线程打开浏览器等待用户登录。"""
    global _LOGIN_THREAD
    with _STATUS_LOCK:
        if _LOGIN_THREAD is not None and _LOGIN_THREAD.is_alive():
            status = _STATUS["status"]
            message = _STATUS["message"]
        else:
            _STATUS["status"] = "waiting"
            _STATUS["message"] = _WAITING_MESSAGE
            _STATUS["mode"] = "browser"
            thread = threading.Thread(
                target=_run_login, name="tiktok-login", daemon=True
            )
            _LOGIN_THREAD = thread
            try:
                thread.start()
            except RuntimeError as exc:
                # 线程无法创建时保持可查询的失败状态，而不是让接口 500
                _LOGIN_THREAD = None
                _STATUS["status"] = "error"
                _STATUS["message"] = f"无法启动登录：{exc}"
            status = _STATUS["status"]
            message = _STATUS["message"]
    return {
        "status": status,
        "message": message,
        "has_cookie": has_login_cookie(),
        "mode": _STATUS.get("mode") or None,
    }


def start_import() -> dict[str, Any]:
    """导入本机 Chrome 登录态；与浏览器登录共用线程槽，天然互斥。"""
    global _LOGIN_THREAD
    with _STATUS_LOCK:
        if _LOGIN_THREAD is not None and _LOGIN_THREAD.is_alive():
            status = _STATUS["status"]
            message = _STATUS["message"]
        else:
            _STATUS["status"] = "waiting"
            _STATUS["message"] = "正在导入登录态，Chrome 会短暂重启…"
            _STATUS["mode"] = "import"
            # 延迟导入避免 login <-> import 循环依赖
            from apps.analyze.trending.import_login import run_import

            thread = threading.Thread(
                target=run_import, name="tiktok-import", daemon=True
            )
            _LOGIN_THREAD = thread
            try:
                thread.start()
            except RuntimeError as exc:
                _LOGIN_THREAD = None
                _STATUS["status"] = "error"
                _STATUS["message"] = f"无法启动导入：{exc}"
            status = _STATUS["status"]
            message = _STATUS["message"]
    return {
        "status": status,
        "message": message,
        "has_cookie": has_login_cookie(),
        "mode": _STATUS.get("mode") or None,
    }


def _set_status(status: str, message: str) -> None:
    with _STATUS_LOCK:
        _STATUS["status"] = status
        _STATUS["message"] = message


def _login_error_message(exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    if "Executable doesn't exist" in text or "is not found" in text:
        return "未找到可用的 Chrome，请确认已安装 Chrome"
    if "ERR_PROXY" in text or "TUNNEL_CONNECTION" in text:
        return "代理连接失败，请检查代理设置"
    if "Timeout" in text:
        return "打开 TikTok 超时，请检查网络或代理"
    return f"登录失败：{text[:_ERROR_MAX_LEN] if text else exc.__class__.__name__}"


def _resolve_login_browser(browser: str) -> tuple[Path | None, str | None]:
    """登录浏览器的可执行文件与 channel 回退链：选中浏览器 → Chrome → Edge。

    其他机器可能只装了 Edge（Win11 标配），不能只认 Chrome。
    """
    executable = _browser_executable(browser) if browser != "firefox" else None
    if executable is not None:
        return executable, None
    for candidate in ("chrome", "edge"):
        if _browser_executable(candidate) is not None:
            return None, "chrome" if candidate == "chrome" else "msedge"
    return None, None


def _has_tiktok_session(cookies: list[dict[str, Any]]) -> bool:
    return any(
        "tiktok.com" in str(cookie.get("domain") or "").lower()
        and cookie.get("name") == "sessionid"
        and cookie.get("value")
        for cookie in cookies
    )


def _run_login() -> None:
    context = None
    try:
        # 延迟导入：playwright 拖慢后端启动，且缺失时核心 API 仍要能跑
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            profile_dir = login_profile_dir()
            profile_dir.mkdir(parents=True, exist_ok=True)

            browser, _, _ = get_browser_profile()
            # 持久化上下文只用 Chromium 内核；用户选 Firefox 时走 Chrome/Edge 回退链
            executable, channel = _resolve_login_browser(browser)
            proxy = collection_proxy()
            options: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": False,
                "args": ["--disable-blink-features=AutomationControlled"],
                "ignore_default_args": ["--enable-automation"],
            }
            # 未配置自定义代理时不传 proxy：跟随系统代理，与用户日常浏览器行为一致；
            # 强制 direct:// 会让依赖 Clash 等系统代理的机器连不上 TikTok/Google
            if proxy:
                options["proxy"] = {"server": proxy}
            if executable is not None:
                options["executable_path"] = str(executable)
            elif channel is not None:
                options["channel"] = channel
            else:
                raise RuntimeError("未找到 Chrome 或 Edge，请确认浏览器已安装")

            context = playwright.chromium.launch_persistent_context(**options)
            # 抹除自动化特征；launch 时自动打开的初始页不执行 init script，
            # 新开页面承接登录，避免初始页带 webdriver 标记被 Google 风控
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            )
            page = context.new_page()
            for stale in context.pages[:-1]:
                with contextlib.suppress(Exception):
                    stale.close()
            # 页面加载失败不退出：网络不通（未开代理/DNS 失败）时浏览器保持打开，
            # 用户自行处理网络后刷新页面即可继续登录，轮询仍能检测到登录态
            try:
                page.goto(
                    _TIKTOK_URL,
                    wait_until="commit",
                    timeout=_PAGE_TIMEOUT_MS,
                )
            except Exception as exc:  # noqa: BLE001 保持浏览器打开，转入等待轮询
                logger.warning("TikTok 登录页加载失败，保持浏览器打开：%s", exc)
                _set_status(
                    "waiting",
                    "页面加载失败，请在浏览器中检查网络或开启代理后刷新页面",
                )

            deadline = time.monotonic() + _LOGIN_TIMEOUT_S
            while time.monotonic() < deadline:
                # 用户手动关闭浏览器视为取消，避免一直 waiting
                if not context.pages:
                    _set_status("idle", "浏览器已关闭，未完成登录")
                    return
                # playwright 的 Cookie 运行时就是 dict；stubs 标成 TypedDict，cast 对齐
                cookies = cast(list[dict[str, Any]], context.cookies())
                if _has_tiktok_session(cookies):
                    tiktok_cookies = [
                        cookie
                        for cookie in cookies
                        if "tiktok.com" in str(cookie.get("domain") or "").lower()
                        and cookie.get("name")
                        and cookie.get("value")
                    ]
                    write_netscape_cookies(tiktok_cookies)
                    _set_status("ok", "登录成功")
                    return
                time.sleep(_POLL_INTERVAL_S)
            _set_status("timeout", "等待登录超时，请重试")
    except Exception as exc:  # noqa: BLE001 线程内异常必须回传为可查询状态
        logger.warning("TikTok 应用内登录失败：%s", exc)
        _set_status("error", _login_error_message(exc))
    finally:
        if context is not None:
            # 用户可能已手动关闭浏览器，close 失败无需处理
            with contextlib.suppress(Exception):
                context.close()
        global _LOGIN_THREAD
        with _STATUS_LOCK:
            _LOGIN_THREAD = None

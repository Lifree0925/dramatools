"""手动粘贴登录态：解析用户从 Chrome DevTools 复制的请求头/ Cookie 串。

Chrome 127+ 的 app-bound 加密让外部程序读不到默认配置的明文登录态
（CDP 副本/离线解密均不可行），兜底方案是让用户自己复制一次请求头：
DevTools → Network → 右键任一 tiktok 请求 → Copy → Copy request headers，
粘贴到应用里。原始请求头里一定有 cookie: 行，不依赖 DevTools 的 UI 版本。
"""

from __future__ import annotations

import re
import subprocess

_COOKIE_LINE_PATTERN = re.compile(r"^cookie:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def read_clipboard_text() -> str:
    """读 Windows 剪贴板；WSL 与打包版统一走 powershell.exe 互操作。"""
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "Get-Clipboard -Raw",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout


def parse_cookie_text(text: str) -> list[dict[str, object]]:
    """解析粘贴文本为 Playwright 风格 cookie 列表。

    支持两种输入：请求头块（多行，取 cookie: 行拼接）或纯 cookie 串。
    返回的 domain 统一为 .tiktok.com（覆盖所有子域），session 型 cookie。
    """
    text = text.strip()
    if not text:
        return []
    # 请求头块：把可能被 DevTools 折行的 cookie 行拼接起来，
    # 行间用分号连接，避免上一行末项与下一行首项粘连
    cookie_lines = _COOKIE_LINE_PATTERN.findall(text)
    if cookie_lines:
        joined = ";".join(line.strip().rstrip(";") for line in cookie_lines)
        pairs_text = joined.split(";")
    else:
        pairs_text = text.split(";")
    cookies: list[dict[str, object]] = []
    seen: set[str] = set()
    for pair in pairs_text:
        if "=" not in pair:
            continue
        name, _, value = pair.partition("=")
        name = name.strip()
        value = value.strip()
        if not name or not value or name.lower() in {"domain", "path", "expires"}:
            continue
        if name in seen:
            continue
        seen.add(name)
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": ".tiktok.com",
                "path": "/",
                "secure": True,
                "httpOnly": name.lower().startswith(("sid", "session")),
                "expires": -1,
            }
        )
    return cookies


def has_session(cookies: list[dict[str, object]]) -> bool:
    return any(
        cookie.get("name") == "sessionid" and cookie.get("value") for cookie in cookies
    )


def run_manual_import(text: str) -> str:
    """解析并提交手动粘贴的登录态；返回错误文案，空串表示成功。"""
    # 延迟导入避免循环依赖
    from apps.analyze.trending import login as login_mod

    cookies = parse_cookie_text(text)
    if not cookies:
        return "未解析到任何 cookie，请确认已复制 tiktok 请求的请求头"
    if not has_session(cookies):
        return "未检测到 sessionid，请确认 Chrome 已登录 TikTok 且复制的是 tiktok.com 的请求头"
    login_mod.write_netscape_cookies(cookies)
    login_mod._set_status("ok", "登录态已导入")
    return ""

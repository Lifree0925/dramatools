"""一键导入本机 Chrome 的 TikTok 登录态。

WSL 部署时 Windows Chrome 的 cookie 库被独占锁，且 Chrome 127+ 引入
app-bound 加密，文件侧读不出登录态。改由 Chrome 自己的 CDP 端口吐出
明文 cookie：PowerShell 在 Windows 侧连 127.0.0.1:9222，把 tiktok.com
的 cookie 写成 Netscape 文件，后端读回后提交到登录态文件。

Chrome 136+ 出于安全考虑禁用默认用户数据目录的调试端口，因此先把
解密 cookie 所需的最小文件集（Local State + Default/Network/ 下的全部
+ Preferences）复制到临时目录，用副本启动带调试端口的 Chrome；同机
同用户下 DPAPI/app-bound 密钥与路径无关，副本里的 cookie 照样可解。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

from apps.analyze.trending.cookies import parse_netscape_cookies

logger = logging.getLogger(__name__)

_IMPORT_TIMEOUT_S = 90.0
_RESULT_PATTERN = re.compile(r"^DRAMATOOLS_RESULT=(ok|error:(\w+))$", re.MULTILINE)
_FILE_PATTERN = re.compile(r"^DRAMATOOLS_FILE=(.+)$", re.MULTILINE)

# PS 只输出 ASCII 错误码，中文文案统一在后端映射，避免跨进程编码问题
_ERROR_MESSAGES = {
    "CHROME_NOT_FOUND": "未找到 Chrome，请确认已安装",
    "USER_DATA_NOT_FOUND": "未找到 Chrome 用户数据，请先正常打开一次 Chrome 后重试",
    "COPY_FAILED": "复制 Chrome 登录数据失败，请重试",
    "CHROME_STILL_RUNNING": "Chrome 未能完全关闭，请手动关闭 Chrome 后重试",
    "CDP_START_TIMEOUT": "启动 Chrome 调试端口超时，请重试",
    "CDP_FAILED": "读取 Chrome 登录数据失败，请重试",
    "NO_TIKTOK_SESSION": "Chrome 默认配置中未检测到 TikTok 登录态，请先在 Chrome 登录 TikTok 后重试",
    "MULTIPLE_TIKTOK_SESSIONS": (
        "检测到多个不同的 TikTok 登录态，请清理 Chrome 中多余的 TikTok 账号后重试"
    ),
    "UNKNOWN": "导入失败，请重试",
}

_IMPORT_SCRIPT = r'''$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$port = 9222
$outFile = Join-Path $env:TEMP 'dramatools-tiktok-cookies.txt'
$copyRoot = Join-Path $env:TEMP 'dramatools-chrome-copy'

function Get-ChromePath {
    $keys = @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
    )
    foreach ($key in $keys) {
        try {
            $value = (Get-ItemProperty -Path $key -ErrorAction Stop).'(default)'
            if ($value -and (Test-Path $value)) { return $value }
        } catch { }
    }
    foreach ($candidate in @(
        (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe')
    )) {
        if ($candidate -and (Test-Path $candidate)) { return $candidate }
    }
    return $null
}

function Test-Cdp {
    try {
        $null = Invoke-RestMethod -Uri "http://127.0.0.1:$port/json/version" -TimeoutSec 2
        return $true
    } catch { return $false }
}

function Get-UserDataDir {
    $candidate = Join-Path $env:LOCALAPPDATA 'Google\Chrome\User Data'
    if (Test-Path (Join-Path $candidate 'Local State')) { return $candidate }
    return $null
}

function Copy-ChromeProfile {
    # 复制解密 cookie 所需的最小文件集；journal/shm 是 SQLite 临时文件，
    # 与主文件分开复制会破坏一致性导致副本库被重置，必须排除；-wal 保留
    # 可恢复强杀前已提交的写入
    param($srcRoot, $dstRoot)
    if (Test-Path $dstRoot) { Remove-Item -LiteralPath $dstRoot -Recurse -Force }
    $localState = Join-Path $srcRoot 'Local State'
    if (-not (Test-Path $localState)) { return $false }
    New-Item -ItemType Directory -Force -Path $dstRoot | Out-Null
    Copy-Item -LiteralPath $localState -Destination (Join-Path $dstRoot 'Local State') -Force
    $srcNetwork = Join-Path $srcRoot 'Default\Network'
    if (Test-Path $srcNetwork) {
        $dstNetwork = Join-Path $dstRoot 'Default\Network'
        New-Item -ItemType Directory -Force -Path $dstNetwork | Out-Null
        Get-ChildItem -LiteralPath $srcNetwork -File |
            Where-Object { $_.Name -notlike '*-shm' -and $_.Name -notlike '*-journal' } |
            Copy-Item -Destination $dstNetwork -Force
    }
    # 兼容老布局：cookie 库可能仍在 Default 根目录
    $srcCookies = Join-Path $srcRoot 'Default\Cookies'
    if (Test-Path $srcCookies) {
        Copy-Item -LiteralPath $srcCookies -Destination (Join-Path $dstRoot 'Default\Cookies') -Force
    }
    $prefs = Join-Path $srcRoot 'Default\Preferences'
    if (Test-Path $prefs) {
        Copy-Item -LiteralPath $prefs -Destination (Join-Path $dstRoot 'Default\Preferences') -Force
    }
    return $true
}

function Stop-CopyChrome {
    # 只杀副本实例：主进程命令行带副本路径，子进程不带，必须按进程树杀
    # （taskkill /T），否则孤儿子进程会锁住副本目录且让用户 Chrome 无法恢复
    try {
        $copyProcs = Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
            Where-Object { $_.CommandLine -match [regex]::Escape($copyRoot) }
        foreach ($p in $copyProcs) {
            try { taskkill /F /T /PID $p.ProcessId 2>$null | Out-Null } catch { }
        }
    } catch { }
}

function Get-AllCookies {
    # Chrome 158 已移除 browser target 的 Network domain，只能走 page target；
    # 且 getCookies 不带 urls 参数时返回空，必须显式传 URL
    $targets = Invoke-RestMethod -Uri "http://127.0.0.1:$port/json/list" -TimeoutSec 5
    $page = $null
    foreach ($t in @($targets)) {
        if ($t.type -eq 'page' -and $t.url -like '*tiktok.com*') { $page = $t; break }
    }
    if (-not $page) {
        foreach ($t in @($targets)) {
            if ($t.type -eq 'page') { $page = $t; break }
        }
    }
    if (-not $page) {
        # 没有任何标签页（罕见）时新开一个空白页再抓
        $null = Invoke-RestMethod -Uri "http://127.0.0.1:$port/json/new?url=about%3Ablank" -Method Put -TimeoutSec 5
        Start-Sleep -Milliseconds 500
        $targets = Invoke-RestMethod -Uri "http://127.0.0.1:$port/json/list" -TimeoutSec 5
        foreach ($t in @($targets)) {
            if ($t.type -eq 'page') { $page = $t; break }
        }
    }
    if (-not $page) { throw 'DRAMATOOLS_ERR_CDP_FAILED' }
    $ws = New-Object System.Net.WebSockets.ClientWebSocket
    $ws.Options.KeepAliveInterval = [TimeSpan]::FromSeconds(10)
    $task = $ws.ConnectAsync([Uri]$page.webSocketDebuggerUrl, [Threading.CancellationToken]::None)
    if (-not $task.Wait(10000)) { $ws.Dispose(); throw 'DRAMATOOLS_ERR_CDP_FAILED' }
    if ($ws.State -ne [System.Net.WebSockets.WebSocketState]::Open) { $ws.Dispose(); throw 'DRAMATOOLS_ERR_CDP_FAILED' }
    $payload = [System.Text.Encoding]::UTF8.GetBytes('{"id":1,"method":"Network.getCookies","params":{"urls":["https://www.tiktok.com/"]}}')
    $seg = New-Object System.ArraySegment[byte] -ArgumentList (,$payload)
    $task = $ws.SendAsync($seg, [System.Net.WebSockets.WebSocketMessageType]::Text, $true, [Threading.CancellationToken]::None)
    if (-not $task.Wait(10000)) { $ws.Dispose(); throw 'DRAMATOOLS_ERR_CDP_FAILED' }
    $sb = New-Object System.Text.StringBuilder
    $done = $false
    for ($attempt = 0; $attempt -lt 20 -and -not $done; $attempt++) {
        $buffer = New-Object byte[] 262144
        $recvTask = $ws.ReceiveAsync((New-Object System.ArraySegment[byte] -ArgumentList (,$buffer)), [Threading.CancellationToken]::None)
        if (-not $recvTask.Wait(10000)) { break }
        $recv = $recvTask.Result
        if ($recv.Count -le 0) { continue }
        [void]$sb.Append([System.Text.Encoding]::UTF8.GetString($buffer, 0, $recv.Count))
        try {
            $parsed = $sb.ToString() | ConvertFrom-Json
            if ($parsed.id -eq 1) { $done = $true }
        } catch { }
    }
    $ws.Dispose()
    if (-not $done) { throw 'DRAMATOOLS_ERR_CDP_FAILED' }
    return $parsed
}

function Write-NetscapeFile {
    param($cookies, $path)
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add('# Netscape HTTP Cookie File')
    foreach ($cookie in $cookies) {
        if (-not $cookie.name -or -not $cookie.value) { continue }
        if ($cookie.domain -notlike '*tiktok.com') { continue }
        $expires = [double]$cookie.expires
        if ($expires -gt 0 -and $expires -lt $now) { continue }
        $flag = 'FALSE'; if ($cookie.domain.StartsWith('.')) { $flag = 'TRUE' }
        $secure = 'FALSE'; if ($cookie.secure) { $secure = 'TRUE' }
        $expiresOut = '0'; if ($expires -gt 0) { $expiresOut = [string][int64][Math]::Round($expires) }
        $cookiePath = $cookie.path; if (-not $cookiePath) { $cookiePath = '/' }
        $lines.Add("$($cookie.domain)`t$flag`t$cookiePath`t$secure`t$expiresOut`t$($cookie.name)`t$($cookie.value)")
    }
    [System.IO.File]::WriteAllLines($path, $lines, (New-Object System.Text.UTF8Encoding($false)))
}

$wasRunning = $false
$chrome = $null
try {
    $chrome = Get-ChromePath
    if (-not $chrome) { throw 'DRAMATOOLS_ERR_CHROME_NOT_FOUND' }
    $userData = Get-UserDataDir
    if (-not $userData) { throw 'DRAMATOOLS_ERR_USER_DATA_NOT_FOUND' }
    $wasRunning = [bool](Get-Process chrome -ErrorAction SilentlyContinue)
    if ($wasRunning) {
        # taskkill 对无窗口子进程会向 stderr 报错，ErrorActionPreference=Stop 时
        # 该错误会变成终止性异常，必须吞掉；优雅退出会保存会话供恢复
        try { taskkill /IM chrome.exe 2>$null | Out-Null } catch { }
        $deadline = [DateTime]::Now.AddSeconds(6)
        while ((Get-Process chrome -ErrorAction SilentlyContinue) -and [DateTime]::Now -lt $deadline) {
            Start-Sleep -Milliseconds 500
        }
        if (Get-Process chrome -ErrorAction SilentlyContinue) {
            # 卡在确认框或后台进程残留时强杀；会话未保存，标签页由用户手动恢复
            try { taskkill /F /IM chrome.exe /T 2>$null | Out-Null } catch { }
            Start-Sleep -Seconds 2
        }
        # 复制前必须确认锁已释放，否则 Cookies 文件读不了
        if (Get-Process chrome -ErrorAction SilentlyContinue) { throw 'DRAMATOOLS_ERR_CHROME_STILL_RUNNING' }
    }
    if (-not (Copy-ChromeProfile -srcRoot $userData -dstRoot $copyRoot)) { throw 'DRAMATOOLS_ERR_COPY_FAILED' }
    Start-Process -FilePath $chrome -ArgumentList @(
        "--user-data-dir=`"$copyRoot`"",
        "--remote-debugging-port=$port",
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-session-crashed-bubble',
        'about:blank'
    )
    $deadline = [DateTime]::Now.AddSeconds(30)
    $up = $false
    while (-not $up -and [DateTime]::Now -lt $deadline) {
        Start-Sleep -Milliseconds 500
        $up = Test-Cdp
    }
    if (-not $up) { throw 'DRAMATOOLS_ERR_CDP_START_TIMEOUT' }
    $parsed = Get-AllCookies
    $sessionIds = @($parsed.result.cookies | Where-Object { $_.domain -like '*tiktok.com' -and $_.name -eq 'sessionid' -and $_.value } | ForEach-Object { [string]$_.value } | Select-Object -Unique)
    if ($sessionIds.Count -eq 0) { throw 'DRAMATOOLS_ERR_NO_TIKTOK_SESSION' }
    if ($sessionIds.Count -gt 1) { throw 'DRAMATOOLS_ERR_MULTIPLE_TIKTOK_SESSIONS' }
    Write-NetscapeFile -cookies $parsed.result.cookies -path $outFile
    Write-Output 'DRAMATOOLS_RESULT=ok'
    Write-Output "DRAMATOOLS_FILE=$outFile"
} catch {
    $code = 'UNKNOWN'
    if ($_.Exception.Message -match 'DRAMATOOLS_ERR_(\w+)') { $code = $Matches[1] }
    Write-Output "DRAMATOOLS_RESULT=error:$code"
    Write-Output ("DRAMATOOLS_DETAIL=" + ($_.Exception.Message -replace "[\r\n]", ' '))
} finally {
    # 无论成败：杀副本、清副本（含解密后的 cookie，必须删）、恢复用户 Chrome
    if ($chrome) {
        Stop-CopyChrome
        if (Test-Path $copyRoot) { Remove-Item -LiteralPath $copyRoot -Recurse -Force -ErrorAction SilentlyContinue }
        if ($wasRunning -and -not (Get-Process chrome -ErrorAction SilentlyContinue)) {
            Start-Process -FilePath $chrome -ArgumentList '--restore-last-session'
        }
    }
}
'''


def _windows_script_dir(users_root: Path | None = None) -> Path | None:
    """Windows TEMP 目录：Windows 部署用本机 TEMP，WSL 下从 /mnt/c/Users 探测。"""
    if sys.platform == "win32":
        return Path(os.environ.get("TEMP", r"C:\Windows\Temp"))
    root = users_root or Path("/mnt/c/Users")
    if not root.is_dir():
        return None
    skipped = {"public", "default", "default user", "all users"}
    for entry in sorted(root.iterdir(), key=lambda item: item.name.lower()):
        if not entry.is_dir() or entry.name.lower() in skipped:
            continue
        candidate = entry / "AppData" / "Local" / "Temp"
        if candidate.is_dir():
            return candidate
    return None


def _to_windows_path(path: Path) -> str:
    if sys.platform == "win32":
        return str(path)
    text = str(path)
    # WSL 挂载点 /mnt/c/... → C:\...
    if text.startswith("/mnt/") and len(text) >= 7 and text[6] == "/":
        return text[5:6].upper() + ":" + text[6:].replace("/", "\\")
    return text


def _mounted_path(windows_path: str) -> Path:
    """Windows 路径 → 本进程可读路径（WSL 下映射到 /mnt/...）。"""
    if sys.platform != "win32" and re.match(r"^[A-Za-z]:[\\/]", windows_path):
        return Path("/mnt") / windows_path[0].lower() / windows_path[3:].replace("\\", "/")
    return Path(windows_path)


def _parse_script_output(stdout: str) -> tuple[str, str]:
    """返回 (结果码, 中转文件路径)；ok 以外的码来自 _ERROR_MESSAGES 的键。"""
    result_match = _RESULT_PATTERN.search(stdout)
    file_match = _FILE_PATTERN.search(stdout)
    if result_match is None:
        return "UNKNOWN", ""
    if result_match.group(1) == "ok":
        return "ok", file_match.group(1).strip() if file_match else ""
    return result_match.group(2) or "UNKNOWN", ""


def run_import() -> None:
    # 延迟导入：login 的状态机函数在模块加载完成后才需要，避免循环导入
    from apps.analyze.trending import login as login_mod

    def set_status(status: str, message: str) -> None:
        login_mod._set_status(status, message)

    script_dir = _windows_script_dir()
    if script_dir is None:
        set_status("error", "导入仅支持 Windows 或 WSL 环境")
        return
    script_path = script_dir / "dramatools-import-cookies.ps1"
    try:
        # utf-8-sig：PowerShell 5.1 依赖 BOM 识别 UTF-8 脚本
        script_path.write_text(_IMPORT_SCRIPT, encoding="utf-8-sig")
    except OSError as exc:
        logger.warning("写入导入脚本失败：%s", exc)
        set_status("error", "无法写入导入脚本，请检查磁盘权限")
        return
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                _to_windows_path(script_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_IMPORT_TIMEOUT_S,
        )
    except FileNotFoundError:
        set_status("error", "未找到 PowerShell，导入仅支持 Windows 或 WSL 环境")
        return
    except subprocess.TimeoutExpired:
        set_status("timeout", "导入超时，请重试")
        return
    except OSError as exc:
        logger.warning("执行导入脚本失败：%s", exc)
        set_status("error", "执行导入脚本失败，请重试")
        return
    result, out_file = _parse_script_output(completed.stdout)
    if result != "ok":
        logger.warning("导入失败 %s：%s", result, completed.stdout[-400:])
        set_status("error", _ERROR_MESSAGES.get(result, _ERROR_MESSAGES["UNKNOWN"]))
        return
    try:
        cookies = parse_netscape_cookies(_mounted_path(out_file))
    except OSError as exc:
        logger.warning("读取导入中转文件失败：%s", exc)
        set_status("error", "读取导入结果失败，请重试")
        return
    finally:
        # 中转文件含明文登录凭据，读完必须删，不能留在 TEMP
        with contextlib.suppress(OSError):
            _mounted_path(out_file).unlink()
    if not any(cookie["name"] == "sessionid" for cookie in cookies):
        set_status("error", _ERROR_MESSAGES["NO_TIKTOK_SESSION"])
        return
    # 复用登录模块的规范化写入（临时文件 + 权限收紧 + 原子替换）
    login_mod.write_netscape_cookies(cookies)
    set_status("ok", "已从本机 Chrome 导入登录态")

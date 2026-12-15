# -*- mode: python ; coding: utf-8 -*-
# PyInstaller onedir 构建：安装目录已包含运行库，启动时无需从大 exe 重复解包。
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = collect_submodules("sqlalchemy.dialects.sqlite") + [
    "multipart",
    "python_multipart",
    "httpx",
    # yt-dlp 打包后经 Python API 调用（cc_probe），extractor 需整包收集
    "yt_dlp",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
] + collect_submodules("yt_dlp") + collect_submodules("playwright") + collect_submodules("keyring.backends")

# Windows 运行时用系统 Edge（channel="msedge"），避免把 Chromium 打进安装包；
# Playwright 自带的 Node 驱动必须随包分发，否则打包后启动浏览器会报错。
_playwright_datas = collect_data_files("playwright", includes=["driver/**"])

# ffmpeg 及构建包提供的运行时 DLL 随包分发：用户机器不应要求预装 ffmpeg。
# 目标目录保持 binaries/<平台> 与开发目录一致，find_ffmpeg 才能在 _MEIPASS 下按同一相对路径命中。
import sys as _sys

if _sys.platform == "darwin":
    _ffmpeg = Path(SPECPATH) / "binaries" / "macos" / "ffmpeg"
    _ffmpeg_runtime_libs: list[Path] = []
    _ffmpeg_dir = "binaries/macos"
elif _sys.platform.startswith("win"):
    _ffmpeg = Path(SPECPATH) / "binaries" / "win" / "ffmpeg.exe"
    _ffmpeg_runtime_libs = sorted(_ffmpeg.parent.glob("*.dll"))
    _ffmpeg_dir = "binaries/win"
else:
    _ffmpeg = Path(SPECPATH) / "binaries" / "linux" / "ffmpeg"
    _ffmpeg_runtime_libs = []
    _ffmpeg_dir = "binaries/linux"
if not _ffmpeg.is_file():
    raise SystemExit(
        f"缺少 {_ffmpeg}；请先运行 scripts/build_backend.ps1（Windows）"
        "或 scripts/build_backend_mac.sh（macOS）下载 static ffmpeg"
    )

a = Analysis(
    ["core/main.py"],
    pathex=[],
    binaries=[(str(path), _ffmpeg_dir) for path in _ffmpeg_runtime_libs],
    datas=[
        ("migrations", "migrations"),
        ("alembic.ini", "."),
        (str(_ffmpeg), _ffmpeg_dir),
        *_playwright_datas,
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="dramatools-backend",
    debug=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="dramatools-backend",
)

#!/usr/bin/env bash
# 构建 Python sidecar（macOS runner 上执行）
set -euo pipefail
cd "$(dirname "$0")/../backend"

# mac arm64 静态 ffmpeg 随 sidecar 分发，用户机器无需预装。
# eugeneware/ffmpeg-static 是 Node 生态广泛使用的静态构建，darwin-arm64 产物直接可用。
FFMPEG_DIR="binaries/macos"
FFMPEG_BIN="$FFMPEG_DIR/ffmpeg"
if [ ! -x "$FFMPEG_BIN" ]; then
  mkdir -p "$FFMPEG_DIR"
  curl -fL --retry 3 -o "$FFMPEG_BIN" \
    "https://github.com/eugeneware/ffmpeg-static/releases/latest/download/ffmpeg-darwin-arm64"
  chmod +x "$FFMPEG_BIN"
fi
echo "ffmpeg ready: $FFMPEG_BIN ($(stat -f%z "$FFMPEG_BIN") bytes)"

python -m venv .venv-build
.venv-build/bin/python -m pip install --upgrade pip -q
.venv-build/bin/python -m pip install -q .
.venv-build/bin/python -m pip install -q pyinstaller
.venv-build/bin/pyinstaller --noconfirm --clean --distpath dist pyinstaller.spec

BUILT_BIN="dist/dramatools-backend/dramatools-backend"
if [ ! -f "$BUILT_BIN" ]; then
  echo "PyInstaller 未生成 onedir sidecar：$BUILT_BIN" >&2
  exit 1
fi
SIZE=$(stat -f%z "$BUILT_BIN")
if [ "$SIZE" -lt 1000000 ]; then
  echo "PyInstaller sidecar 体积异常（$SIZE bytes）：$BUILT_BIN" >&2
  exit 1
fi
echo "sidecar built: $BUILT_BIN ($SIZE bytes; runtime files stay in _internal)"

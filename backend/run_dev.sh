#!/usr/bin/env bash
# 开发模式启动：迁移 + 固定令牌 + 热重载
set -e
cd "$(dirname "$0")"
export DT_AUTH_TOKEN="${DT_AUTH_TOKEN:-dev-token-local}"
export DT_DATA_DIR="${DT_DATA_DIR:-$HOME/.local/share/dramatools}"
export DT_MIGRATE_ON_START="${DT_MIGRATE_ON_START:-true}"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${DT_PORT:-8870}" --reload --no-access-log

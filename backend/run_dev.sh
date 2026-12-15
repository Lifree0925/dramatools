#!/usr/bin/env bash
# 开发模式启动：迁移 + 随机令牌 + 热重载
set -e
cd "$(dirname "$0")"
# 令牌随机生成：固定令牌 + 任意本机来源可跨域等于裸奔，本地恶意页面即可读写全部数据
export DT_AUTH_TOKEN="${DT_AUTH_TOKEN:-$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')}"
echo "会话令牌：$DT_AUTH_TOKEN"
export DT_DATA_DIR="${DT_DATA_DIR:-$HOME/.local/share/dramatools}"
export DT_MIGRATE_ON_START="${DT_MIGRATE_ON_START:-true}"
exec .venv/bin/uvicorn core.main:app --host 127.0.0.1 --port "${DT_PORT:-8870}" --reload --no-access-log

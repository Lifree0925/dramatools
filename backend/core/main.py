"""DramaTools 本地后端入口。

仅监听 127.0.0.1；会话令牌由 Tauri 传入或启动时自动生成。
"""

import re
import sqlite3
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, cast

# Windows 打包环境里 Python 可能按系统代码页写 stderr，中文告警在
# sidecar.log 中会变成乱码，影响排障；启动时统一固定为 UTF-8。
for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if _reconfigure is not None:
        with suppress(OSError, ValueError):
            _reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from core import __version__, security
from core.config import bootstrap_dir, settings

# import 副作用：全局注册 datetime 序列化编码器（naive 按 UTC 补时区）
from core.datetime_json import UtcJSONResponse
from core.single_instance import (
    acquire_single_instance,
    existing_instance_alive,
    lock_data_directory,
)
from core.storage import migrate_legacy_db_file, migrate_pending_storage

SESSION_TOKEN = settings.auth_token or security.generate_token()
settings.auth_token = SESSION_TOKEN
security.set_token(SESSION_TOKEN)

# 数据库引擎在导入路由时创建，先完成迁移并持有目录锁。
_LOCK_FD = acquire_single_instance()
if _LOCK_FD is None:
    if existing_instance_alive():
        print("backend: existing instance is running; this process exits", flush=True)
        sys.exit(0)
    raise RuntimeError("无法获取后端启动目录锁")
settings.data_dir, _DATA_LOCKS = migrate_pending_storage(bootstrap_dir, lock_data_directory)
# 数据库引擎在下方导入 API 时创建，旧库文件必须在那之前改成新名字。
migrate_legacy_db_file(settings.data_dir)

from apps.analyze.api import (
    analyze as analyze_api,
)
from apps.analyze.api import (
    artifacts as artifacts_api,
)
from apps.analyze.api import (
    preprocess as preprocess_api,
)
from apps.analyze.api import (
    projects as projects_api,
)
from apps.analyze.api import (
    reports as reports_api,
)
from apps.analyze.api import (
    review as review_api,
)
from apps.analyze.api import (
    trending as trending_api,
)
from apps.analyze.api import (
    videos,
)
from apps.translation.api import translation as translation_api
from core.api import (
    health,
)
from core.api import (
    model_services as model_services_api,
)
from core.api import (
    settings as settings_api,
)
from core.api import (
    tasks as tasks_api,
)
from core.tasks.worker import start_worker, stop_worker

ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:1420",
    "http://127.0.0.1:1420",
    "tauri://localhost",
    "https://tauri.localhost",
    "http://tauri.localhost",  # Tauri v2 打包后 WebView 的实际 Origin
]

# 兜底：仅 Tauri 打包页面的动态端口；开发页面的 localhost/127.0.0.1
# 只放行上方白名单里的 5173/1420，避免任意本机端口网页跨域读写 API
ALLOWED_ORIGIN_REGEX = r"https?://tauri\.localhost(:\d+)?"

# 登录态手动导入对 Chrome 扩展开放：扩展经 host_permissions 豁免 CORS，
# 浏览器页面会被 CORS 预检拦截；后端仅监听 127.0.0.1，本机进程写登录态
# 与本机进程读文件系统同属既有信任边界
PUBLIC_PATHS = {
    "/api/health",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/api/trending/login/manual",
}

# 启动时的版本比对不走 alembic（其 import 约 0.3s）：扫描 versions 目录的
# revision/down_revision 求 head 集合，语义与 ScriptDirectory.get_heads()
# 一致（无子节点的 revision 即 head），兼容多父的分支迁移。
# 迁移脚本声明格式不统一：旧式 `revision = "..."`、新式 `revision: str = "..."`，
# 引号也有单双两种，正则全部兼容。
_MIGRATION_REV_RE = re.compile(r'^revision(?::[^=]*)?\s*=\s*["\']([0-9a-fA-F]+)["\']', re.MULTILINE)
_MIGRATION_DOWN_RE = re.compile(r'^down_revision(?::[^=]*)?\s*=\s*(.+)$', re.MULTILINE)


def _migration_heads(script_location: Path) -> set[str]:
    versions_dir = script_location / "versions"
    if not versions_dir.is_dir():
        return set()
    revisions: dict[str, set[str]] = {}
    for path in versions_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        rev = _MIGRATION_REV_RE.search(text)
        if not rev:
            continue
        parents: set[str] = set()
        down = _MIGRATION_DOWN_RE.search(text)
        if down:
            raw = down.group(1).strip()
            if raw not in ("None", "()"):
                parents = {
                    part.strip().strip("\"'")
                    for part in raw.strip("()").split(",")
                    if part.strip() not in ("", "None")
                }
        revisions[rev.group(1)] = parents
    children = {parent for parents in revisions.values() for parent in parents}
    return set(revisions) - children


def run_migrations_if_needed() -> None:
    """打包环境（PyInstaller）启动时自动执行 Alembic 迁移。

    版本已最新时只做轻量文件扫描比对（毫秒级），确需迁移才加载 alembic。
    """
    if not settings.migrate_on_start:
        return

    if getattr(sys, "frozen", False):
        # _MEIPASS 仅 PyInstaller frozen 环境存在，stubs 无此属性
        base = Path(cast(Any, sys)._MEIPASS)
    else:
        # 开发环境优先工作目录；main.py 位于 backend/app/main.py，backend 根是 parents[1]。
        backend_root = Path(__file__).resolve().parents[1]
        candidates = [Path.cwd(), backend_root]
        base = next((c for c in candidates if (c / "alembic.ini").exists()), backend_root)
    heads = _migration_heads(base / "migrations")
    try:
        with sqlite3.connect(settings.data_dir / "dramatools.db") as connection:
            current = {
                row[0]
                for row in connection.execute("SELECT version_num FROM alembic_version")
            }
        # alembic_version 存的是全部已应用版本（多行），heads 只是链尾；
        # 所有 head 都已在库中即无需迁移（每个 head 应用时其分支必然完整）。
        if heads and heads <= current:
            return
    except sqlite3.Error:
        pass
    # 版本落后、库不存在或表缺失：此时才付出 alembic 的导入成本
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(base / "alembic.ini"))
    cfg.set_main_option("script_location", str(base / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    run_migrations_if_needed()
    # 凭据迁移要枚举库里的服务与分层 Key，必须在数据库迁移完成后执行。
    from core.services.secret_store import migrate_legacy_secrets

    migrate_legacy_secrets()
    from apps.analyze.trending.cache import start_cache_cleaner, stop_cache_cleaner

    start_cache_cleaner()
    # Worker 跟随单实例后端生命周期；启动时自动续跑上次未完成任务
    start_worker()
    # 就绪信号：桌面壳监听 stdout 即获知后端可用，前端无需轮询探测
    print("READY", flush=True)
    try:
        yield
    finally:
        stop_worker()
        stop_cache_cleaner()


def create_app() -> FastAPI:
    app = FastAPI(
        title="DramaTools Local API",
        version=__version__,
        lifespan=lifespan,
        # UtcJSONResponse 兜底处理绕过 jsonable_encoder 直接构造响应的 datetime
        default_response_class=UtcJSONResponse,
    )

    # CORS 仅允许本机前端与 Tauri 来源
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_origin_regex=ALLOWED_ORIGIN_REGEX,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        """除公开路径外，所有请求必须携带会话令牌。"""
        # OPTIONS 预检不携带自定义头，放行后交给 CORS 中间件处理
        if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        # <video>/<img> 无法自定义请求头，query token 是媒体流的唯一鉴权通道
        token = request.headers.get("x-auth-token") or request.query_params.get("token")
        if not security.check_token(token):
            return JSONResponse(status_code=401, content={"detail": "未授权"})
        return await call_next(request)

    app.include_router(health.router)
    app.include_router(settings_api.router)
    app.include_router(model_services_api.router)
    app.include_router(preprocess_api.router)
    app.include_router(analyze_api.router)
    app.include_router(projects_api.router)
    app.include_router(reports_api.router)
    app.include_router(review_api.router)
    app.include_router(tasks_api.router)
    app.include_router(videos.router)
    app.include_router(artifacts_api.router)
    app.include_router(trending_api.router)
    app.include_router(translation_api.router)
    return app


app = create_app()


if __name__ == "__main__":
    # PyInstaller sidecar 入口：Tauri 通过 DT_PORT / DT_AUTH_TOKEN / DT_DATA_DIR 注入配置
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=settings.port,
        log_level="info",
        access_log=False,
    )

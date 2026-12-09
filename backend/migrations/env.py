"""Alembic 环境：从应用配置读取数据库 URL，使用 ORM metadata 做 autogenerate。"""

import sys

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.core.config import settings
from app.core.database import Base

# 模型注册进 metadata 只为 autogenerate/check 服务；upgrade/downgrade
# 不需要，惰性导入让每次启动前的迁移检查少付约 0.3s 的模型链导入成本。
if "--autogenerate" in sys.argv or "check" in sys.argv:
    import app.models  # noqa: F401

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url)

target_metadata = Base.metadata


def _include_object(object, name, type_, reflected, compare_to):
    # FTS5 虚拟表及影子表不在 ORM metadata 中，autogenerate 必须跳过，避免被误删
    if type_ == "table" and str(name or "").startswith("shows_fts"):
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_object=_include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

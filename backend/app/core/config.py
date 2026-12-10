"""应用配置：从环境变量读取，Windows 正式环境由 Tauri 注入。"""

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.storage import storage_state


def _default_secret_dir() -> Path:
    base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    if not base:
        base = str(Path.home() / ".config")
    return Path(base) / "dramatools"


class Settings(BaseSettings):
    """本地应用配置。"""

    model_config = SettingsConfigDict(env_prefix="DT_")

    # 用户数据目录；Windows 正式环境由 Tauri 传入
    data_dir: Path = Path.home() / ".local" / "share" / "dramatools"
    # 凭证降级存储的密钥目录：默认系统配置目录（与数据目录分离，拷走
    # 数据目录拿不到解密密钥）；测试注入 tmp_path 隔离
    secret_dir: Path = Field(default_factory=_default_secret_dir)
    # 凭证后端覆盖：keyring/file；空为自动探测（正式环境用凭据管理器，
    # 迁移验证等场景可强制 file 隔离）
    credential_backend: str = ""
    # 仅监听回环地址，不允许 0.0.0.0
    host: str = "127.0.0.1"
    # 默认端口；Tauri 侧可注入动态空闲端口
    port: int = 8870
    # 会话令牌：为空则启动时自动生成；浏览器开发模式由 run_dev.sh 固定为 dev-token-local
    auth_token: str = ""
    # sidecar 模式：启动时自动执行数据库迁移
    migrate_on_start: bool = False
    # 榜单源由用户按需配置，未配置时报告简介回退元数据描述
    ranking_api_base: str = Field(
        default="", validation_alias="DT_RANKING_API"
    )

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'dramatools.db'}"


settings = Settings()
bootstrap_dir = settings.data_dir.resolve()
settings.data_dir = Path(storage_state(bootstrap_dir)["active_path"])

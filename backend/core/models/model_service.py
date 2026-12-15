"""模型服务库：独立保存多个 OpenAI 兼容服务，可设默认与验证状态。"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class ModelService(Base):
    """单条记录是一个可复用的模型端点（服务提供商连接配置）。

    服务条目只提供连接三件套（列表名 / Base URL / API Key）与类型
    （视觉 / 文本）；模型选择发生在主模型与辅助模型槽位，引用本表。
    """

    __tablename__ = "model_services"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(
        String(100), default="", server_default=""
    )
    service_type: Mapped[str] = mapped_column(
        String(20), default="text", server_default="text"
    )
    base_url: Mapped[str] = mapped_column(String(500), default="", server_default="")
    # API Key 只写不读：列表接口仅返回 has_api_key
    api_key: Mapped[str] = mapped_column(Text, default="", server_default="")
    model_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    last_test_error: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

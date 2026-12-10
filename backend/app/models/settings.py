"""模型配置表：单行保存默认模型、ASR 服务与按层覆盖。"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ModelSettings(Base):
    """单行配置（id 固定为 1）。

    API Key 在 S1 按任务要求暂存 SQLite；正式版需迁移到系统凭据库，
    且任何读接口都不得返回明文。
    """

    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)

    default_base_url: Mapped[str] = mapped_column(String(500), default="", server_default="")
    default_api_key: Mapped[str] = mapped_column(Text, default="", server_default="")
    default_model_name: Mapped[str] = mapped_column(
        String(200), default="GLM-5.3-Flash", server_default="GLM-5.3-Flash"
    )

    asr_base_url: Mapped[str] = mapped_column(String(500), default="", server_default="")
    asr_api_key: Mapped[str] = mapped_column(Text, default="", server_default="")
    asr_model_name: Mapped[str] = mapped_column(String(200), default="", server_default="")

    # 结构：{"l1_vision": {...}, "l2_l4_text": {...}}
    layer_overrides: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")

    # 结构：{base_url: [model_name, ...]}，保存端点时自动归集，供前端模型名下拉切换
    model_options: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")

    # 文本模型（L2–L4）的持久验证状态，供设置页卡片显示已验证/未验证
    text_model_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    text_model_last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None
    )

    # 开启后每集锚点生成完、L1 开始前暂停任务，等用户在前端确认角色后再继续
    anchor_review: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

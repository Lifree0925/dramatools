"""拆解模板表：prompt 与渲染模板按版本留档，旧剧不随新模板重拆。"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class Template(Base):
    """一个模板版本。

    version 唯一；渲染默认使用 v1，库中缺行时由代码常量兜底并回填。
    """

    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    prompt_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    render_template: Mapped[str] = mapped_column(Text, default="", server_default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

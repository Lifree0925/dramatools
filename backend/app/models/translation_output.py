"""翻译产出表：译文版本、段落任务项与窗口质量。

从 mangatrans schema 移植。task_items/window_quality 的 task_id 用 Integer
外键指向本项目共享的自增 tasks 表，与参照的 TEXT 任务 id 是刻意差异：
任务队列沿用 DramTools 现有单表设计，翻译任务通过 tasks.task_type 分派。
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Translation(Base):
    """段落译文的一个版本。"""

    __tablename__ = "translations"
    # 同段同版本只允许一条；重试与断点续跑依赖它做幂等
    __table_args__ = (UniqueConstraint("segment_id", "version"),)

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    segment_id: Mapped[str] = mapped_column(
        ForeignKey("source_segments.id"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    stage: Mapped[str] = mapped_column(
        String(20), default="polished", server_default="polished"
    )
    target_text: Mapped[str] = mapped_column(Text)
    review_status: Mapped[str] = mapped_column(
        String(20), default="unreviewed", server_default="unreviewed"
    )
    freshness_status: Mapped[str] = mapped_column(
        String(20), default="current", server_default="current"
    )
    notes_json: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    ambiguity_json: Mapped[list] = mapped_column(
        JSON, default=list, server_default="[]"
    )
    model_name: Mapped[str] = mapped_column(
        String(200), default="", server_default=""
    )
    provider_id: Mapped[str] = mapped_column(
        String(100), default="", server_default=""
    )
    prompt_version: Mapped[str] = mapped_column(
        String(50), default="", server_default=""
    )
    context_snapshot_json: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}"
    )
    source_hash: Mapped[str] = mapped_column(
        String(128), default="", server_default=""
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TaskItem(Base):
    """翻译任务内的段落/窗口工作项。"""

    __tablename__ = "task_items"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    # 见模块说明：指向自增 tasks.id，与参照的 TEXT 任务 id 刻意不同
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    segment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    window_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )
    phase: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft"
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    request_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    window_segments_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class WindowQuality(Base):
    """翻译窗口的质量门结果。"""

    __tablename__ = "window_quality"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    window_id: Mapped[str] = mapped_column(String(36), index=True)
    gate: Mapped[str] = mapped_column(
        String(20), default="passed", server_default="passed"
    )
    details_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

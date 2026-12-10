"""翻译工作流的术语知识表：术语条目、别名与证据。

从 mangatrans schema 原样移植，主键保持 UUID 字符串。参照中的 JSON 文本列
改用 SQLAlchemy JSON 类型，后续 Python 管线读写不必手工序列化。
"""

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class KnowledgeItem(Base):
    """一条术语/设定知识。"""

    __tablename__ = "knowledge_items"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id"), index=True
    )
    item_type: Mapped[str] = mapped_column(String(32))
    canonical_key: Mapped[str] = mapped_column(String(500))
    # 不同 item_type 的载荷差异大，统一存 JSON，避免为每类术语建宽表
    data_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    status: Mapped[str] = mapped_column(
        String(20), default="candidate", server_default="candidate"
    )
    visibility_scope: Mapped[str] = mapped_column(
        String(20), default="global", server_default="global"
    )
    reveal_segment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="ai", server_default="ai")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class KnowledgeAlias(Base):
    """术语的别称/变体，用于跨版本一致性。"""

    __tablename__ = "knowledge_aliases"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_items.id"), index=True
    )
    alias: Mapped[str] = mapped_column(String(500))
    alias_type: Mapped[str] = mapped_column(
        String(20), default="variant", server_default="variant"
    )
    # 作用域随术语类型变化，保持自由结构以对齐参照
    scope_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), default="candidate", server_default="candidate"
    )


class KnowledgeEvidence(Base):
    """术语判定所依据的原文摘录。"""

    __tablename__ = "knowledge_evidence"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_items.id"), index=True
    )
    segment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    quote: Mapped[str] = mapped_column(Text)
    evidence_type: Mapped[str] = mapped_column(
        String(20), default="explicit", server_default="explicit"
    )

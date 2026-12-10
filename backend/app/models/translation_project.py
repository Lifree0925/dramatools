"""翻译工作流的结构层表：项目、源文档、章节、场景与源片段。

表结构按 mangatrans 的 SQLite schema 移植，行为规格以参照为准。主键沿用
参照的 36 位 UUID 字符串，与爆剧拆解表的自增整数并存，避免移植期产生
id 语义偏差。项目表改名 translation_projects：与已有 projects 表语义不同，
不能共用。
"""

import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class TranslationProject(Base):
    """一部待翻译作品。"""

    __tablename__ = "translation_projects"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(500))
    source_language: Mapped[str] = mapped_column(
        String(20), default="zh-CN", server_default="zh-CN"
    )
    target_language: Mapped[str] = mapped_column(
        String(20), default="en", server_default="en"
    )
    # 切换源文档版本时只改这个指针；参照未加外键，保留同样的写入自由度
    active_source_document_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True
    )
    style_config_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    storage_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SourceDocument(Base):
    """导入的源剧本文件及其规范化产物。"""

    __tablename__ = "source_documents"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(500))
    format: Mapped[str] = mapped_column(String(20))
    raw_path: Mapped[str] = mapped_column(Text)
    normalized_text_path: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(
        String(20), default="active", server_default="active"
    )
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Chapter(Base):
    """源文档按章节切分后的区间。"""

    __tablename__ = "chapters"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id"), index=True
    )
    source_document_id: Mapped[str] = mapped_column(
        ForeignKey("source_documents.id"), index=True
    )
    chapter_no: Mapped[int] = mapped_column(Integer)
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_start: Mapped[int] = mapped_column(Integer)
    source_end: Mapped[int] = mapped_column(Integer)


class Scene(Base):
    """章节内按场景头切分出的场景。"""

    __tablename__ = "scenes"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id"), index=True
    )
    source_document_id: Mapped[str] = mapped_column(
        ForeignKey("source_documents.id"), index=True
    )
    chapter_id: Mapped[str] = mapped_column(ForeignKey("chapters.id"), index=True)
    scene_no: Mapped[int] = mapped_column(Integer)
    heading: Mapped[str | None] = mapped_column(String(500), nullable=True)
    location: Mapped[str | None] = mapped_column(String(500), nullable=True)
    time_label: Mapped[str | None] = mapped_column(String(100), nullable=True)
    source_start: Mapped[int] = mapped_column(Integer)
    source_end: Mapped[int] = mapped_column(Integer)


class SourceSegment(Base):
    """翻译的最小单元：对白、动作等源文本片段。"""

    __tablename__ = "source_segments"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id"), index=True
    )
    source_document_id: Mapped[str] = mapped_column(
        ForeignKey("source_documents.id"), index=True
    )
    # 参照中这两列可空且没有外键：切分阶段可能先落片段、后补归属，
    # 加外键会限制合法的写入顺序
    chapter_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    scene_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    segment_no: Mapped[int] = mapped_column(Integer)
    segment_type: Mapped[str] = mapped_column(String(32))
    speaker_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_text: Mapped[str] = mapped_column(Text)
    source_start: Mapped[int] = mapped_column(Integer)
    source_end: Mapped[int] = mapped_column(Integer)
    source_hash: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

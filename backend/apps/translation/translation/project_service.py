"""翻译项目的数据目录与级联删除服务（从 mangatrans project_service.rs 移植）。

与拆解项目（apps.analyze.models.project.Project）不同，翻译项目的主键是 36 位 UUID，
数据目录按 ``settings.data_dir / "translation" / <project_id>`` 约定落盘。
参照把项目文件放在 data_dir/projects 下；这里单独建 translation 子目录，
避免与拆解项目的数字目录混在一起。
"""

from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import (
    KnowledgeAlias,
    KnowledgeEvidence,
    KnowledgeItem,
)
from apps.translation.models.translation_output import TaskItem, Translation, WindowQuality
from apps.translation.models.translation_project import (
    Chapter,
    Scene,
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from core.config import settings
from core.models.task import Task

_MAX_NAME_CHARS = 200


def project_root(project: TranslationProject) -> Path:
    """项目根目录：优先用户指定路径，否则走数据目录约定。"""
    storage = (project.storage_path or "").strip()
    if storage:
        return Path(storage)
    return settings.data_dir / "translation" / project.id


def ensure_project_root(project: TranslationProject) -> Path:
    """创建项目根与 sources 目录，并把默认路径回写到 storage_path。

    参照 ensure_project_root 只建目录不写库；这里额外回写 storage_path，
    因为 DramaTools 的项目 DTO 需要把实际落盘路径暴露给前端（另存文件等）。
    写库由调用方的下一次 commit 完成，避免在服务层隐式提交。
    """
    root = project_root(project)
    try:
        (root / "sources").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"无法创建项目文件夹：{exc}") from exc
    if not (project.storage_path or "").strip():
        project.storage_path = str(root)
    return root


def create_translation_project(
    db: Session,
    name: str,
    source_language: str | None = None,
    target_language: str | None = None,
    storage_path: str | None = None,
) -> TranslationProject:
    """创建翻译项目；错误文案与参照 project_service.rs 一致。"""
    trimmed_name = (name or "").strip()
    if not trimmed_name or len(trimmed_name) > _MAX_NAME_CHARS:
        raise ValueError("项目名称长度必须为 1–200 个字符")

    resolved_path: str | None = None
    custom = (storage_path or "").strip()
    if custom:
        path = Path(custom).expanduser()
        if not path.is_absolute():
            raise ValueError("项目文件夹必须是绝对路径")
        occupied = db.scalar(
            select(TranslationProject.id).where(TranslationProject.storage_path == str(path))
        )
        if occupied is not None:
            raise ValueError("该文件夹已被其他项目使用")
        try:
            (path / "sources").mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建项目文件夹：{exc}") from exc
        resolved_path = str(path)

    project = TranslationProject(
        id=str(uuid.uuid4()),
        name=trimmed_name,
        source_language=(source_language or "").strip() or "zh-CN",
        target_language=(target_language or "").strip() or "en",
        storage_path=resolved_path,
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return project


def _translation_task_ids(db: Session, doc_ids: set[str]) -> list[int]:
    """反查属于该翻译项目的任务：tasks 表没有翻译项目外键，只能看快照。"""
    if not doc_ids:
        return []
    rows = db.execute(
        select(Task.id, Task.config_snapshot_json).where(Task.task_type == "translation")
    ).all()
    return [
        task_id
        for task_id, snapshot in rows
        if isinstance(snapshot, dict) and snapshot.get("source_document_id") in doc_ids
    ]


def project_task_statuses(db: Session, project_id: str) -> list[str]:
    """返回该翻译项目下全部任务的状态列表；删除项目/重解析前用于检查。"""
    doc_ids = set(
        db.scalars(select(SourceDocument.id).where(SourceDocument.project_id == project_id))
    )
    task_ids = _translation_task_ids(db, doc_ids)
    if not task_ids:
        return []
    return list(db.scalars(select(Task.status).where(Task.id.in_(task_ids))))


def delete_translation_project_cascade(db: Session, project_id: str) -> bool:
    """按外键依赖顺序删除项目及全部关联数据；项目不存在返回 False。"""
    project = db.get(TranslationProject, project_id)
    if project is None:
        return False

    doc_ids = set(
        db.scalars(select(SourceDocument.id).where(SourceDocument.project_id == project_id))
    )
    segment_ids = select(SourceSegment.id).where(SourceSegment.project_id == project_id)
    task_ids = _translation_task_ids(db, doc_ids)

    if task_ids:
        db.execute(delete(WindowQuality).where(WindowQuality.task_id.in_(task_ids)))
        db.execute(delete(TaskItem).where(TaskItem.task_id.in_(task_ids)))
        db.execute(delete(Task).where(Task.id.in_(task_ids)))
    db.execute(delete(Translation).where(Translation.segment_id.in_(segment_ids)))
    db.execute(
        delete(KnowledgeAlias).where(
            KnowledgeAlias.knowledge_id.in_(
                select(KnowledgeItem.id).where(KnowledgeItem.project_id == project_id)
            )
        )
    )
    db.execute(
        delete(KnowledgeEvidence).where(
            KnowledgeEvidence.knowledge_id.in_(
                select(KnowledgeItem.id).where(KnowledgeItem.project_id == project_id)
            )
        )
    )
    db.execute(delete(KnowledgeItem).where(KnowledgeItem.project_id == project_id))
    db.execute(delete(SourceSegment).where(SourceSegment.project_id == project_id))
    db.execute(delete(Scene).where(Scene.project_id == project_id))
    db.execute(delete(Chapter).where(Chapter.project_id == project_id))
    db.execute(delete(SourceDocument).where(SourceDocument.project_id == project_id))
    db.delete(project)
    db.commit()

    from apps.translation.translation.context_cache import invalidate_project_knowledge

    invalidate_project_knowledge(project_id)
    return True

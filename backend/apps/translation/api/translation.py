"""翻译工作流 API（/api/v1），后端最小闭环。

路由与响应 DTO 以 mangatrans ``api_http.rs`` 为准；P3 把前端搬入本项目时
不修改契约。与参照的适配：

- 参照的导入/解析是后台任务，这里同步执行 parse_and_persist 并直接返回
  解析报告（本地单用户场景，几秒内完成；省掉解析任务的轮询链路）。
- 翻译任务沿用 DramaTools 共享的 tasks 表（自增 id），通过
  ``task_type="translation"`` 与拆解任务分派；响应里的 status 映射回参照
  的值域（pending→queued、done→completed、canceled→cancelled）。
- 知识条目同时返回参照的 ``data`` 对象与前端实际读取的 ``data_json``
  字符串、``aliases``/``occurrence_count``/``effective_policy`` 字段。

P3.5 已补齐最小闭环所需的 start/project tasks/latest/providers/export POST/
archive 取消归档/delete。仍暂缓（P2.3i+）：knowledge/extract、style-guide、
storylines、story-facts、character-states、qa-issues、quality-report、
approve/batch、providers 写接口、usage、translation/express、translation/trial、
translation/update、pause/resume，以及片段编辑/人工译文提交。
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy import delete, func, select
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
from core.api.tasks import STAGE_LABELS
from core.database import get_db
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.models.task import Task
from core.services import secret_store
from core.tasks.snapshot import capture_model_snapshot
from core.tasks.worker import get_worker

# 翻译管线模块全部在端点内惰性导入：导入链含 httpx/PIL 等重依赖，
# 顶层导入会把它们拖进后端启动路径（约 50ms）。

router = APIRouter(prefix="/api/v1", tags=["translation"])

logger = logging.getLogger(__name__)

_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# storyline 由 prep 自动生成，但允许手工建卡（数据含 chapter_no 才会注入窗口）
_KNOWLEDGE_ITEM_TYPES = {"term", "character", "rule", "storyline"}
_KNOWLEDGE_STATUSES = {"approved", "candidate", "rejected", "auto_approved"}

_ACTIVE_TASK_STATUSES = ("pending", "running", "retrying")
# 参照前端的任务状态值域；内部状态与 Worker 调度保持一致，只在响应层映射
_TASK_STATUS_MAP = {
    "pending": "queued",
    "running": "running",
    "retrying": "queued",
    "done": "completed",
    "failed": "failed",
    "canceled": "cancelled",
}
_CONFLICT_TASK_DETAIL = "该项目已有任务在执行或暂停中，请等待完成或删除后再启动新任务"
_VOICE_GENERATING_DETAIL = "角色声音卡正在生成中，请稍候再创建或重试翻译任务"

# 声音卡生成与翻译任务创建的双向互斥。后端是单进程 sidecar，进程内锁即可：
# 两个方向的 check-then-act 都放进同一把锁的临界区（生成端点「查活动任务 +
# 登记生成中」，创建/重试端点「查登记 + 落库任务」），生成持续数分钟期间
# 创建任务会 409，生成开始时任务刚创建也会 409，不再有 TOCTOU 窗口。
_voice_generation_guard = threading.Lock()
_voice_generating_project_ids: set[str] = set()


def _payload_dict(payload: dict | None) -> dict:
    return payload if isinstance(payload, dict) else {}


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _require_project(db: Session, project_id: str) -> TranslationProject:
    project = db.get(TranslationProject, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _project_item(project: TranslationProject) -> dict:
    return {
        "id": project.id,
        "name": project.name,
        "source_language": project.source_language,
        "target_language": project.target_language,
        "active_source_document_id": project.active_source_document_id,
        "storage_path": project.storage_path,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _document_item(document: SourceDocument) -> dict:
    return {
        "id": document.id,
        "project_id": document.project_id,
        "version": int(document.version),
        "filename": document.filename,
        "format": document.format,
        "content_hash": document.content_hash,
        "status": document.status,
        "imported_at": document.imported_at,
    }


def _report_dict(report) -> dict:
    return asdict(report)


def _ensure_reparse_allowed(db: Session, project: TranslationProject) -> None:
    """重解析会清空全部译文并重建段 ID，任务行的段引用会全部悬空。

    failed/canceled 任务可被 retry 恢复，重解析后重试必失败，所以同样挡住；
    只有任务被显式删除后才能重新解析。
    """
    from apps.translation.translation.project_service import project_task_statuses

    statuses = project_task_statuses(db, project.id)
    if any(
        status in ("pending", "running", "retrying", "done", "failed", "canceled")
        for status in statuses
    ):
        raise HTTPException(
            status_code=409,
            detail="该文档已有翻译任务，请先取消或删除任务后再重新解析",
        )


def _parse_active_document(db: Session, project: TranslationProject, document: SourceDocument):
    """同步解析并把所有失败统一收敛为中文 500；成功返回解析报告。"""
    from apps.translation.translation.importer import read_normalized_text
    from apps.translation.translation.parse_service import build_parse_report, parse_and_persist

    _ensure_reparse_allowed(db, project)
    try:
        text = read_normalized_text(document)
        parse_and_persist(db, project.id, document.id, text)
        return build_parse_report(db, project.id)
    except Exception as exc:
        logger.warning("解析失败（项目 %s）：%s", project.id, exc)
        raise HTTPException(status_code=500, detail="解析失败，请检查文档格式后重试") from exc


# ---------- 项目 ----------


@router.get("/projects")
def list_projects(db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(
        select(TranslationProject).order_by(
            TranslationProject.updated_at.desc(),
            TranslationProject.id,
        )
    ).all()
    return [_project_item(project) for project in rows]


@router.post("/projects")
def create_project(payload: dict | None = None, db: Session = Depends(get_db)) -> dict:
    from apps.translation.translation.project_service import create_translation_project

    body = _payload_dict(payload)
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=400, detail="项目名称不能为空")
    try:
        project = create_translation_project(
            db,
            name,
            _str_or_none(body.get("source_language")),
            _str_or_none(body.get("target_language")),
            _str_or_none(body.get("storage_path")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _project_item(project)


@router.get("/projects/{project_id}")
def get_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    return _project_item(_require_project(db, project_id))


@router.patch("/projects/{project_id}")
def patch_project(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    project = _require_project(db, project_id)
    if payload is not None and not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    body = _payload_dict(payload)

    name = body.get("name")
    if isinstance(name, str):
        trimmed = name.strip()
        if not trimmed or len(trimmed) > 200:
            raise HTTPException(status_code=400, detail="项目名称长度必须为 1–200 个字符")
        project.name = trimmed
    for key in ("source_language", "target_language", "storage_path"):
        value = body.get(key)
        if isinstance(value, str):
            setattr(project, key, value)
    active_doc = body.get("active_source_document_id")
    if isinstance(active_doc, str):
        project.active_source_document_id = active_doc

    db.commit()
    db.refresh(project)
    return _project_item(project)


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: str, db: Session = Depends(get_db)) -> Response:
    from apps.translation.translation.project_service import (
        delete_translation_project_cascade,
        project_task_statuses,
    )

    if any(status in ("pending", "running", "retrying") for status in project_task_statuses(db, project_id)):
        raise HTTPException(status_code=409, detail="项目存在进行中的翻译任务，请先取消或删除任务")
    if not delete_translation_project_cascade(db, project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    return Response(status_code=204)


# ---------- 文档 ----------


@router.get("/projects/{project_id}/documents")
def list_documents(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    _require_project(db, project_id)
    rows = db.scalars(
        select(SourceDocument)
        .where(SourceDocument.project_id == project_id)
        .order_by(SourceDocument.version.desc())
    ).all()
    return [_document_item(document) for document in rows]


@router.post("/projects/{project_id}/documents/import")
async def import_document(
    project_id: str,
    file: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
) -> dict:
    from apps.translation.translation.importer import import_document_bytes

    project = _require_project(db, project_id)
    if file is None or not (file.filename or "").strip():
        raise HTTPException(status_code=400, detail="非法文件名")
    # 门禁必须先于落库：否则 409 时新文档已入库、active 指针已切换，界面与库不一致
    _ensure_reparse_allowed(db, project)
    # 分块读并限制总量，避免超大文件把内存/线程池拖垮
    try:
        chunks: list[bytes] = []
        total = 0
        while chunk := await file.read(1024 * 1024):
            total += len(chunk)
            if total > _MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="文件超过 50MB 上限")
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
    except OSError as exc:
        raise HTTPException(status_code=400, detail="上传读取失败，请重试") from exc
    try:
        document = import_document_bytes(db, project, raw_bytes, file.filename or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    # 参照在解析任务完成时才切换 active 指针；这里同步解析，先切指针，
    # 解析失败时文档仍可重新解析，不会丢失已上传的源文件。
    project.active_source_document_id = document.id
    db.commit()
    report = _parse_active_document(db, project, document)
    return {**_document_item(document), "parse_report": _report_dict(report)}


@router.get("/projects/{project_id}/parse-report")
def get_parse_report(project_id: str, db: Session = Depends(get_db)) -> dict:
    from apps.translation.translation.parse_service import build_parse_report

    _require_project(db, project_id)
    try:
        report = build_parse_report(db, project_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _report_dict(report)


@router.post("/projects/{project_id}/parse")
def parse_document(project_id: str, db: Session = Depends(get_db)) -> dict:
    project = _require_project(db, project_id)
    if _has_active_translation_task(db, project_id):
        raise HTTPException(status_code=409, detail=_CONFLICT_TASK_DETAIL)
    document_id = project.active_source_document_id
    if not document_id:
        raise HTTPException(status_code=404, detail="尚未解析原文")
    document = db.get(SourceDocument, document_id)
    if document is None or document.project_id != project_id:
        raise HTTPException(status_code=404, detail="尚未解析原文")

    report = _parse_active_document(db, project, document)
    # 同步解析没有独立任务可轮询；task_id 置空让旧前端跳过轮询仍能刷新数据。
    return {"task_id": None, "parse_report": _report_dict(report)}


# ---------- 结构只读 ----------


def _active_document_id(project: TranslationProject) -> str | None:
    value = project.active_source_document_id
    return value if isinstance(value, str) and value else None


@router.get("/projects/{project_id}/chapters")
def list_chapters(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    project = _require_project(db, project_id)
    document_id = _active_document_id(project)
    if document_id is None:
        return []
    rows = db.scalars(
        select(Chapter)
        .where(Chapter.source_document_id == document_id)
        .order_by(Chapter.chapter_no)
    ).all()
    return [
        {
            "id": row.id,
            "chapter_no": int(row.chapter_no),
            "title": row.title,
            "source_start": int(row.source_start),
            "source_end": int(row.source_end),
        }
        for row in rows
    ]


@router.get("/projects/{project_id}/scenes")
def list_scenes(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    project = _require_project(db, project_id)
    document_id = _active_document_id(project)
    if document_id is None:
        return []
    rows = (
        db.execute(
            select(Scene)
            .join(Chapter, Chapter.id == Scene.chapter_id)
            .where(Scene.source_document_id == document_id)
            .order_by(Chapter.chapter_no, Scene.scene_no)
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": row.id,
            "chapter_id": row.chapter_id,
            "scene_no": int(row.scene_no),
            "heading": row.heading,
            "location": row.location,
            "time_label": row.time_label,
            "source_start": int(row.source_start),
            "source_end": int(row.source_end),
        }
        for row in rows
    ]


@router.get("/projects/{project_id}/segments")
def list_segments(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    project = _require_project(db, project_id)
    document_id = _active_document_id(project)
    if document_id is None:
        return []
    rows = db.scalars(
        select(SourceSegment)
        .where(SourceSegment.source_document_id == document_id)
        .order_by(SourceSegment.segment_no)
    ).all()
    return [
        {
            "id": row.id,
            "project_id": row.project_id,
            "source_document_id": row.source_document_id,
            "chapter_id": row.chapter_id,
            "scene_id": row.scene_id,
            "segment_no": int(row.segment_no),
            "segment_type": row.segment_type,
            "speaker_name": row.speaker_name,
            "source_text": row.source_text,
            "source_start": int(row.source_start),
            "source_end": int(row.source_end),
        }
        for row in rows
    ]


# ---------- 术语库 ----------


def _clean_aliases(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    aliases: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        alias = value.strip()
        if alias and alias not in seen:
            seen.add(alias)
            aliases.append(alias)
    return aliases


def _alias_map(db: Session, project_id: str) -> dict[str, list[str]]:
    rows = db.execute(
        select(KnowledgeAlias.knowledge_id, KnowledgeAlias.alias)
        .join(KnowledgeItem, KnowledgeAlias.knowledge_id == KnowledgeItem.id)
        .where(KnowledgeItem.project_id == project_id)
        .order_by(KnowledgeAlias.alias)
    ).all()
    result: dict[str, list[str]] = {}
    for knowledge_id, alias in rows:
        result.setdefault(knowledge_id, []).append(alias)
    return result


def _aliases_of(db: Session, knowledge_id: str) -> list[str]:
    return list(
        db.scalars(
            select(KnowledgeAlias.alias)
            .where(KnowledgeAlias.knowledge_id == knowledge_id)
            .order_by(KnowledgeAlias.alias)
        )
    )


def _replace_aliases(db: Session, knowledge_id: str, aliases: list[str]) -> None:
    db.execute(delete(KnowledgeAlias).where(KnowledgeAlias.knowledge_id == knowledge_id))
    for alias in aliases:
        db.add(
            KnowledgeAlias(
                id=str(uuid.uuid4()),
                knowledge_id=knowledge_id,
                alias=alias,
                alias_type="variant",
                status="approved",
            )
        )


def _knowledge_data(payload: dict) -> dict:
    raw = payload.get("data")
    data = dict(raw) if isinstance(raw, dict) else {}
    translation = payload.get("translation")
    if isinstance(translation, str) and translation.strip():
        data["translation"] = translation.strip()
    return data


def _knowledge_payload(
    item: KnowledgeItem,
    aliases: list[str],
    occurrence_count: int | None = None,
    effective_policy: str | None = None,
) -> dict:
    data = item.data_json if isinstance(item.data_json, dict) else {}
    return {
        "id": item.id,
        "item_type": item.item_type,
        "canonical_key": item.canonical_key,
        "data": data,
        # 参照 Rust 后端返回 data 对象；旧前端读取 data_json 字符串，两者都保留
        "data_json": json.dumps(data, ensure_ascii=False),
        "status": item.status,
        "source": item.source,
        "version": int(item.version or 0),
        "aliases": aliases,
        "occurrence_count": occurrence_count,
        "effective_policy": effective_policy,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _speaker_counts(db: Session, project_id: str) -> dict[str, int]:
    rows = db.execute(
        select(SourceSegment.speaker_name, func.count())
        .where(
            SourceSegment.project_id == project_id,
            SourceSegment.speaker_name.is_not(None),
        )
        .group_by(SourceSegment.speaker_name)
    ).all()
    return {name: int(count) for name, count in rows if isinstance(name, str)}


def _occurrence_count(
    item: KnowledgeItem, aliases: list[str], speaker_counts: dict[str, int]
) -> int | None:
    if item.item_type != "character":
        return None
    total = speaker_counts.get(item.canonical_key, 0)
    for alias in aliases:
        total += speaker_counts.get(alias, 0)
    return total


def _effective_policy(item: KnowledgeItem, data: dict) -> str | None:
    from apps.translation.translation.term_match import enforcement_for

    if item.item_type != "term":
        return None
    return enforcement_for(item.canonical_key, data)


def _require_knowledge(db: Session, project_id: str, knowledge_id: str) -> KnowledgeItem:
    item = db.get(KnowledgeItem, knowledge_id)
    if item is None or item.project_id != project_id:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    return item


@router.get("/projects/{project_id}/knowledge")
def list_knowledge(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    _require_project(db, project_id)
    items = db.scalars(
        select(KnowledgeItem)
        .where(KnowledgeItem.project_id == project_id)
        .order_by(KnowledgeItem.updated_at.desc(), KnowledgeItem.id)
    ).all()
    aliases = _alias_map(db, project_id)
    speaker_counts = _speaker_counts(db, project_id)
    result: list[dict] = []
    for item in items:
        item_aliases = aliases.get(item.id, [])
        data = item.data_json if isinstance(item.data_json, dict) else {}
        result.append(
            _knowledge_payload(
                item,
                item_aliases,
                _occurrence_count(item, item_aliases, speaker_counts),
                _effective_policy(item, data),
            )
        )
    return result


@router.post("/projects/{project_id}/knowledge")
def create_knowledge(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    from apps.translation.translation.context_cache import invalidate_project_knowledge

    _require_project(db, project_id)
    body = _payload_dict(payload)
    canonical_key = body.get("canonical_key")
    if not isinstance(canonical_key, str) or not canonical_key.strip():
        raise HTTPException(status_code=400, detail="canonical_key 不能为空")
    if len(canonical_key.strip()) > 500:
        # 超长条目会被拼进每个窗口的提示词，撑爆上下文导致窗口持续失败
        raise HTTPException(status_code=400, detail="canonical_key 不能超过 500 字符")
    item_type = body.get("item_type")
    item_type = item_type if isinstance(item_type, str) and item_type else "term"
    if item_type not in _KNOWLEDGE_ITEM_TYPES:
        raise HTTPException(status_code=400, detail="item_type 取值不合法")
    status = body.get("status")
    status = status if isinstance(status, str) and status.strip() else "approved"
    if status not in _KNOWLEDGE_STATUSES:
        raise HTTPException(status_code=400, detail="status 取值不合法")
    data = _knowledge_data(body)
    aliases_source = (
        body.get("aliases") if isinstance(body.get("aliases"), list) else data.get("aliases")
    )
    aliases = _clean_aliases(aliases_source)

    item = KnowledgeItem(
        id=str(uuid.uuid4()),
        project_id=project_id,
        item_type=item_type,
        canonical_key=canonical_key.strip(),
        data_json=data,
        status=status,
        source="manual",
        version=1,
    )
    db.add(item)
    db.flush()
    _replace_aliases(db, item.id, aliases)
    db.commit()
    db.refresh(item)
    invalidate_project_knowledge(project_id)
    return _knowledge_payload(item, aliases)


@router.patch("/projects/{project_id}/knowledge/{knowledge_id}")
@router.put("/projects/{project_id}/knowledge/{knowledge_id}")
def patch_knowledge(
    project_id: str,
    knowledge_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    from apps.translation.translation.translation_batch import mark_stale_for_knowledge

    item = _require_knowledge(db, project_id, knowledge_id)
    body = _payload_dict(payload)
    data = item.data_json if isinstance(item.data_json, dict) else {}
    changed = False

    new_data = body.get("data")
    if isinstance(new_data, dict):
        # 参照旧实现按字段合并 data；前端编辑浮层会回传完整对象，语义等价
        data = {**data, **new_data}
        changed = True
    translation = body.get("translation")
    if isinstance(translation, str) and translation.strip():
        if len(translation.strip()) > 500:
            raise HTTPException(status_code=400, detail="translation 不能超过 500 字符")
        data["translation"] = translation.strip()
        changed = True

    aliases_source: Any = None
    if isinstance(body.get("aliases"), list):
        aliases_source = body.get("aliases")
    elif isinstance(new_data, dict) and isinstance(new_data.get("aliases"), list):
        aliases_source = new_data.get("aliases")
    aliases: list[str] | None = None
    if aliases_source is not None:
        aliases = _clean_aliases(aliases_source)
        _replace_aliases(db, item.id, aliases)
        changed = True

    canonical_key = body.get("canonical_key")
    if isinstance(canonical_key, str) and canonical_key.strip():
        if len(canonical_key.strip()) > 500:
            raise HTTPException(status_code=400, detail="canonical_key 不能超过 500 字符")
        item.canonical_key = canonical_key.strip()
        changed = True
    status = body.get("status")
    if isinstance(status, str) and status.strip():
        if status not in _KNOWLEDGE_STATUSES:
            raise HTTPException(status_code=400, detail="status 取值不合法")
        item.status = status.strip()
        changed = True

    stale = 0
    if changed:
        item.data_json = data
        item.version = int(item.version or 0) + 1
        # 别名换名但数量不变时，缓存签名只看 count/max(updated_at)，必须刷新时间
        item.updated_at = datetime.now(UTC)
        db.commit()
        db.refresh(item)
        only_weight = (
            isinstance(new_data, dict)
            and bool(new_data)
            and set(new_data) <= {"role_weight"}
            and not any(
                key in body for key in ("status", "canonical_key", "aliases", "translation")
            )
        )
        if not only_weight:
            stale = mark_stale_for_knowledge(db, item.id)
    if aliases is None:
        aliases = _aliases_of(db, item.id)
    return {
        "id": item.id,
        "status": item.status,
        "version": int(item.version or 0),
        "data": data,
        "data_json": json.dumps(data, ensure_ascii=False),
        "aliases": aliases,
        "stale_translations": stale,
    }


@router.delete("/projects/{project_id}/knowledge", status_code=204)
def clear_knowledge(project_id: str, db: Session = Depends(get_db)) -> Response:
    from apps.translation.translation.context_cache import invalidate_project_knowledge

    """清空项目全部知识（保留项目、原文、译文与任务）；前端总览的删除入口。"""
    _require_project(db, project_id)
    knowledge_ids = select(KnowledgeItem.id).where(KnowledgeItem.project_id == project_id)
    db.execute(delete(KnowledgeAlias).where(KnowledgeAlias.knowledge_id.in_(knowledge_ids)))
    db.execute(delete(KnowledgeEvidence).where(KnowledgeEvidence.knowledge_id.in_(knowledge_ids)))
    db.execute(delete(KnowledgeItem).where(KnowledgeItem.project_id == project_id))
    db.commit()
    invalidate_project_knowledge(project_id)
    return Response(status_code=204)


@router.delete("/projects/{project_id}/knowledge/{knowledge_id}", status_code=204)
def delete_knowledge(project_id: str, knowledge_id: str, db: Session = Depends(get_db)) -> Response:
    from apps.translation.translation.context_cache import invalidate_project_knowledge
    from apps.translation.translation.translation_batch import mark_stale_for_knowledge

    item = _require_knowledge(db, project_id, knowledge_id)
    # 删除前先标记受影响译文 stale：与 PATCH 一致，否则删除剧情卡/角色后
    # 窗口继续沿用已注入的旧知识
    mark_stale_for_knowledge(db, knowledge_id)
    db.execute(delete(KnowledgeAlias).where(KnowledgeAlias.knowledge_id == knowledge_id))
    db.execute(delete(KnowledgeEvidence).where(KnowledgeEvidence.knowledge_id == knowledge_id))
    db.delete(item)
    db.commit()
    invalidate_project_knowledge(project_id)
    return Response(status_code=204)


@router.post("/projects/{project_id}/voice-cards/generate")
def generate_voice_cards(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    from apps.translation.translation.voice_cards import VoiceCardGenerationError
    from apps.translation.translation.voice_cards import generate_voice_cards as generate_cards

    _require_project(db, project_id)
    body = _payload_dict(payload)
    raw_task_id = body.get("task_id")
    task_id: int | None = None
    if raw_task_id is not None:
        if isinstance(raw_task_id, bool):
            raise HTTPException(status_code=400, detail="task_id 不合法")
        if isinstance(raw_task_id, int):
            task_id = raw_task_id
        elif isinstance(raw_task_id, str) and raw_task_id.strip().isdigit():
            task_id = int(raw_task_id.strip())
        else:
            raise HTTPException(status_code=400, detail="task_id 不合法")
    # 登记放在临界区内：与创建/重试端点的「查登记 + 落库」互斥，双向无竞态
    with _voice_generation_guard:
        if project_id in _voice_generating_project_ids:
            raise HTTPException(status_code=409, detail="角色声音卡正在生成中，请稍候")
        if _has_active_translation_task(db, project_id):
            raise HTTPException(
                status_code=409,
                detail="翻译任务进行中，完成或取消后才能重新生成角色声音卡",
            )
        _voice_generating_project_ids.add(project_id)
    try:
        result = generate_cards(db, project_id, task_id=task_id)
    except VoiceCardGenerationError as exc:
        if exc.code in ("project_not_found", "task_not_found", "task_not_in_project"):
            status_code = 404
        elif exc.code in ("source_missing", "no_material"):
            status_code = 400
        elif exc.code == "configuration":
            status_code = 409
        else:
            status_code = 503 if exc.retryable else 502
        raise HTTPException(
            status_code=status_code,
            detail={
                "message": exc.message,
                "code": exc.code,
                "retryable": exc.retryable,
            },
        ) from exc
    finally:
        with _voice_generation_guard:
            _voice_generating_project_ids.discard(project_id)
    return {
        "status": "completed",
        "character_count": result.character_count,
        "voice_card_count": result.card_count,
        "batch_count": result.batch_count,
        "model": result.model_name,
        "config_source": result.config_source,
    }


@router.get("/projects/{project_id}/voice-cards")
def list_project_voice_cards(
    project_id: str,
    db: Session = Depends(get_db),
) -> list[dict]:
    from apps.translation.translation.voice_cards import list_voice_cards

    _require_project(db, project_id)
    return list_voice_cards(db, project_id)


@router.get("/knowledge/overview")
def knowledge_overview(db: Session = Depends(get_db)) -> dict:
    projects = db.scalars(
        select(TranslationProject).order_by(TranslationProject.updated_at.desc())
    ).all()
    counts: dict[tuple[str, str], int] = {}
    for project_id, item_type, count in db.execute(
        select(
            KnowledgeItem.project_id,
            KnowledgeItem.item_type,
            func.count(),
        ).group_by(KnowledgeItem.project_id, KnowledgeItem.item_type)
    ).all():
        counts[(project_id, item_type)] = int(count)
    filenames = {
        document_id: filename
        for document_id, filename in db.execute(
            select(SourceDocument.id, SourceDocument.filename)
        ).all()
    }

    items: list[dict] = []
    for project in projects:
        characters = counts.get((project.id, "character"), 0)
        terms = counts.get((project.id, "term"), 0)
        rules = counts.get((project.id, "rule"), 0)
        storylines = counts.get((project.id, "storyline"), 0)
        if characters + terms + rules + storylines == 0:
            continue
        active_doc = project.active_source_document_id
        items.append(
            {
                "project_id": project.id,
                "project_name": project.name,
                "filename": filenames.get(active_doc) if active_doc else None,
                "characters": characters,
                "terms": terms,
                "rules": rules,
                "storylines": storylines,
                "updated_at": project.updated_at,
            }
        )
    return {"items": items}


@router.get("/projects/{project_id}/translations/latest")
def list_latest_translations(
    project_id: str, db: Session = Depends(get_db)
) -> dict:
    """每段的最新译文：优先 polished，尚未润色时回退 draft。

    参照实现只查 polished；本项目 Draft 阶段也会落库，前端正文预览需要
    在润色完成前先显示 draft，因此仅在无 polished 版本时回退。
    """
    _require_project(db, project_id)
    rows = db.execute(
        select(Translation, SourceSegment.id)
        .join(SourceSegment, SourceSegment.id == Translation.segment_id)
        .where(
            SourceSegment.project_id == project_id,
            # 与导出一致：只返回当前活动版本文档的译文，避免预览混入旧版本片段
            SourceSegment.source_document_id
            == db.scalar(
                select(TranslationProject.active_source_document_id).where(
                    TranslationProject.id == project_id
                )
            ),
            Translation.stage.in_(("polished", "draft")),
        )
        .order_by(Translation.version.desc())
    ).all()

    latest: dict[str, Translation] = {}
    for translation, segment_id in rows:
        current = latest.get(segment_id)
        if current is None:
            latest[segment_id] = translation
        elif current.stage != "polished" and translation.stage == "polished":
            # 行按版本倒序；同段一旦出现 polished 就固定下来，后续 draft 不再覆盖
            latest[segment_id] = translation

    return {
        "items": [
            {
                "segment_id": segment_id,
                "target_text": translation.target_text,
                "review_status": translation.review_status,
                "freshness_status": translation.freshness_status,
                "version": int(translation.version),
                "model_name": translation.model_name,
            }
            for segment_id, translation in latest.items()
        ]
    }


# ---------- 翻译任务 ----------


def _task_snapshot(task: Task) -> dict:
    snapshot = task.config_snapshot_json
    return snapshot if isinstance(snapshot, dict) else {}


def _public_snapshot(snapshot: dict) -> dict:
    """任务快照对外脱敏：快照里的 api_key 是加密 token，也不应出现在响应体。"""
    public = dict(snapshot)
    public.pop("api_key", None)
    overrides = public.get("layer_overrides")
    if isinstance(overrides, dict):
        cleaned: dict = {}
        for layer, override in overrides.items():
            if isinstance(override, dict):
                copied = dict(override)
                copied.pop("api_key", None)
                cleaned[layer] = copied
            else:
                cleaned[layer] = override
        public["layer_overrides"] = cleaned
    return public


def _task_document(db: Session, task: Task) -> SourceDocument | None:
    document_id = _task_snapshot(task).get("source_document_id")
    if not isinstance(document_id, str):
        return None
    return db.get(SourceDocument, document_id)


def _has_active_translation_task(db: Session, project_id: str) -> bool:
    document_ids = set(
        db.scalars(select(SourceDocument.id).where(SourceDocument.project_id == project_id))
    )
    if not document_ids:
        return False
    rows = db.execute(
        select(Task.config_snapshot_json).where(
            Task.task_type == "translation",
            Task.status.in_(_ACTIVE_TASK_STATUSES),
        )
    ).all()
    return any(
        isinstance(snapshot, dict) and snapshot.get("source_document_id") in document_ids
        for (snapshot,) in rows
    )


def _translation_task(db: Session, task_id: str) -> Task:
    try:
        numeric_id = int(task_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="任务不存在") from None
    task = db.get(Task, numeric_id)
    if task is None or task.task_type != "translation":
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


def _task_payload(db: Session, task: Task) -> dict:
    snapshot = _task_snapshot(task)
    document = _task_document(db, task)
    project = db.get(TranslationProject, document.project_id) if document is not None else None
    detail = task.progress_detail_json if isinstance(task.progress_detail_json, dict) else {}
    model = snapshot.get("model") or snapshot.get("model_name") or ""
    return {
        # 参照任务 id 是 UUID 字符串；本项目自增 id 统一转字符串避免前端类型变化
        "id": str(task.id),
        "project_id": project.id if project is not None else None,
        "project_name": project.name if project is not None else None,
        "task_type": task.task_type,
        # 参照值域：queued/running/completed/failed/cancelled
        "status": _TASK_STATUS_MAP.get(task.status, task.status),
        "stage": task.stage,
        "stage_label": STAGE_LABELS.get(task.stage, task.stage),
        "progress": detail,
        "progress_detail_json": detail,
        "progress_percent": int(task.progress or 0),
        "config_snapshot": _public_snapshot(snapshot),
        "last_checkpoint": None,
        "error_message": task.error,
        "error_code": None,
        # tasks 表没有 started_at 列；运行中任务用 created_at 兜底，
        # 前端只拿它算已运行时长，排队耗时会被计入但不会为空。
        "started_at": task.created_at if task.status == "running" else None,
        "active_seconds": 0.0,
        "archived": bool(task.archived),
        "model": model if isinstance(model, str) else "",
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _translation_task_context(
    db: Session, project_id: str, body: dict
) -> tuple[SourceDocument, dict]:
    """校验项目/源文档并固化模型快照；两个创建入口共用。"""
    project = _require_project(db, project_id)
    if _has_active_translation_task(db, project_id):
        raise HTTPException(status_code=409, detail=_CONFLICT_TASK_DETAIL)

    document_id = _str_or_none(body.get("source_document_id"))
    if not document_id:
        document_id = _active_document_id(project)
    if not document_id:
        raise HTTPException(status_code=404, detail="尚未解析原文")
    document = db.get(SourceDocument, document_id)
    if document is None or document.project_id != project_id:
        raise HTTPException(status_code=404, detail="源文档不存在")

    snapshot = capture_model_snapshot(db)
    snapshot["source_document_id"] = document.id
    # 与参照 translation/start 的快照字段对齐，便于任务详情回溯启动方式
    snapshot["kind"] = "batch"
    mode = body.get("mode")
    snapshot["mode"] = mode.strip() if isinstance(mode, str) and mode.strip() else "guided"
    model = _str_or_none(body.get("model")) or snapshot.get("model_name") or ""
    snapshot["model"] = model
    return document, snapshot


def _build_translation_task(snapshot: dict) -> Task:
    return Task(
        task_type="translation",
        status="pending",
        stage="preprocessing",
        progress=0,
        config_snapshot_json=snapshot,
        progress_detail_json={},
    )


def _insert_translation_task(db: Session, snapshot: dict) -> Task:
    task = _build_translation_task(snapshot)
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


@router.post("/projects/{project_id}/translation/start")
def start_translation(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """参照 translation/start：创建批量翻译任务并同步展开窗口。"""
    from apps.translation.translation.translation_batch import expand_translation_task

    body = _payload_dict(payload)
    with _voice_generation_guard:
        if project_id in _voice_generating_project_ids:
            raise HTTPException(status_code=409, detail=_VOICE_GENERATING_DETAIL)
        document, snapshot = _translation_task_context(db, project_id, body)

        chapter_ids = body.get("chapter_ids")
        subset: list[str] | None = None
        if isinstance(chapter_ids, list):
            wanted = [
                value for value in chapter_ids if isinstance(value, str) and value.strip()
            ]
            if wanted:
                subset = list(
                    db.scalars(
                        select(SourceSegment.id).where(
                            SourceSegment.source_document_id == document.id,
                            SourceSegment.chapter_id.in_(wanted),
                        )
                    )
                )
                if not subset:
                    raise HTTPException(status_code=400, detail="所选章节没有可翻译片段")
                translatable = db.scalar(
                    select(func.count())
                    .select_from(SourceSegment)
                    .where(
                        SourceSegment.id.in_(subset),
                        SourceSegment.segment_type != "outline",
                    )
                )
                if not translatable:
                    raise HTTPException(status_code=400, detail="所选章节没有可翻译片段")

        # 先 flush 拿到 id，再由 expand_translation_task 一次性提交任务与窗口项：
        # 避免任务先以 pending 落库、Worker 抢到后因窗口为空而走全量展开。
        task = _build_translation_task(snapshot)
        db.add(task)
        db.flush()
        windows = expand_translation_task(db, task.id, document.id, subset)
        if subset is not None and windows == 0:
            # 兜底：窗口规划后仍无可翻译窗口，撤回任务
            db.execute(delete(TaskItem).where(TaskItem.task_id == task.id))
            db.delete(task)
            db.commit()
            raise HTTPException(status_code=400, detail="所选章节没有可翻译片段")
        db.refresh(task)
    get_worker().wake()
    return {"task_id": str(task.id), "windows": windows}


@router.post("/projects/{project_id}/tasks")
def create_translation_task(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    body = _payload_dict(payload)
    with _voice_generation_guard:
        if project_id in _voice_generating_project_ids:
            raise HTTPException(status_code=409, detail=_VOICE_GENERATING_DETAIL)
        _, snapshot = _translation_task_context(db, project_id, body)
        task = _insert_translation_task(db, snapshot)
    get_worker().wake()
    return _task_payload(db, task)


@router.get("/projects/{project_id}/tasks")
def list_project_tasks(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    """项目任务列表。任务行不存项目 UUID，按源文档归属反查。"""
    _require_project(db, project_id)
    document_ids = set(
        db.scalars(select(SourceDocument.id).where(SourceDocument.project_id == project_id))
    )
    if not document_ids:
        return []
    rows = db.scalars(
        select(Task)
        .where(
            Task.task_type == "translation",
            # 归档任务属于历史记录（/tasks?archived=true），不应出现在项目页
            Task.archived == False,  # noqa: E712
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
    ).all()
    return [
        _task_payload(db, task)
        for task in rows
        if _task_snapshot(task).get("source_document_id") in document_ids
    ]


@router.get("/tasks")
def list_tasks(archived: bool = False, db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(
        select(Task)
        .where(
            Task.task_type == "translation",
            Task.archived == archived,
        )
        .order_by(Task.created_at.desc(), Task.id.desc())
    ).all()
    return [_task_payload(db, task) for task in rows]


@router.get("/tasks/{task_id}")
def get_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    return _task_payload(db, _translation_task(db, task_id))


@router.post("/tasks/{task_id}/retry")
def retry_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    task = _translation_task(db, task_id)
    if task.status not in ("failed", "canceled"):
        raise HTTPException(status_code=409, detail="仅失败或已取消的任务可以重试")

    old_snapshot = _task_snapshot(task)
    document_id = old_snapshot.get("source_document_id")
    document = db.get(SourceDocument, document_id) if isinstance(document_id, str) else None
    project_id = document.project_id if document is not None else None
    from apps.translation.translation import driver as translation_driver

    # 重试等同重新激活任务：生成期间重试会与生成共用声音卡写入窗口
    with _voice_generation_guard:
        if project_id is not None and project_id in _voice_generating_project_ids:
            raise HTTPException(status_code=409, detail=_VOICE_GENERATING_DETAIL)
        failed_items = db.scalars(
            select(TaskItem).where(
                TaskItem.task_id == task.id,
                TaskItem.status == "failed",
            )
        ).all()
        for item in failed_items:
            # polish 失败项先验窗口 draft 是否可用：知识编辑会把受影响译文
            # 标记 stale，若只重置状态，重跑 polish 会再次 draft_missing 永久
            # 失败，任务永远无法恢复；此时回退到 draft 阶段重跑才能自愈。
            if item.phase == "polish" and not translation_driver.window_draft_available(db, item):
                item.phase = "draft"
            # attempts 一并归零：否则重试后每个失败窗口只剩「3 次上限的余额」次机会
            item.status = "pending"
            item.error_code = None
            item.finished_at = None
            item.attempts = 0
        # 重试沿用同一源文档，但重新快照模型配置：补配模型后重试才生效
        snapshot = capture_model_snapshot(db)
        if isinstance(document_id, str):
            snapshot["source_document_id"] = document_id
        snapshot["model"] = old_snapshot.get("model") or snapshot.get("model_name") or ""
        task.status = "pending"
        task.stage = "preprocessing"
        task.progress = 0
        task.error = None
        task.config_snapshot_json = snapshot
        # 失败计数随失败项一并重置：failed 字段只增不减，不归零的话重跑
        # 成功后 UI 仍显示上一轮的失败窗口数（draft_carry 等续跑状态保留）。
        detail = dict(task.progress_detail_json or {})
        if detail.get("failed"):
            detail["failed"] = 0
            task.progress_detail_json = detail
        db.commit()
    db.refresh(task)
    get_worker().wake()
    return _task_payload(db, task)


@router.post("/tasks/{task_id}/archive")
def archive_task(
    task_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """参照 archive 语义，并按前端传参支持取消归档；缺省仍为归档。"""
    task = _translation_task(db, task_id)
    if task.status in _ACTIVE_TASK_STATUSES:
        # 归档后任务从默认列表消失但仍在跑，用户会失去取消入口
        raise HTTPException(status_code=409, detail="进行中的任务不能归档，请先取消")
    body = _payload_dict(payload)
    archived = body.get("archived", True)
    task.archived = archived if isinstance(archived, bool) else True
    db.commit()
    return {"ok": True}


@router.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: str, db: Session = Depends(get_db)) -> Response:
    """照参照 delete_task：硬删除任务与其窗口项，保留已生成译文。"""
    task = _translation_task(db, task_id)
    if task.status in _ACTIVE_TASK_STATUSES:
        raise HTTPException(status_code=409, detail="进行中的任务不能删除，请先取消")
    db.execute(delete(TaskItem).where(TaskItem.task_id == task.id))
    db.execute(delete(WindowQuality).where(WindowQuality.task_id == task.id))
    db.delete(task)
    db.commit()
    return Response(status_code=204)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    task = _translation_task(db, task_id)
    if task.status not in _ACTIVE_TASK_STATUSES:
        raise HTTPException(status_code=409, detail="仅排队中或运行中的任务可以取消")
    # 沿用本项目 cancel 语义：只改状态，driver 在窗口边界看到 canceled 后自停
    task.status = "canceled"
    task.stage = "canceled"
    db.commit()
    return {
        "task_id": str(task.id),
        "status": "canceled",
        "stage": "canceled",
        "stage_label": STAGE_LABELS["canceled"],
    }


# ---------- 导出 ----------


def _export_project(
    db: Session,
    project_id: str,
    *,
    fmt: str,
    bilingual: bool,
    delivery: bool,
    title_en: str | None,
    doc_title: str | None,
) -> dict:
    from apps.translation.translation import exporter

    _require_project(db, project_id)
    try:
        return exporter.export_project(
            db,
            project_id,
            bilingual=bilingual,
            fmt=fmt,
            title_en=title_en,
            doc_title=doc_title,
            delivery=delivery,
        )
    except Exception as exc:
        logger.warning("导出失败（项目 %s）：%s", project_id, exc)
        raise HTTPException(status_code=500, detail="导出失败，请稍后重试") from exc


@router.get("/projects/{project_id}/export")
def export_project_route(
    project_id: str,
    fmt: str = Query(default="md"),
    bilingual: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> dict:
    return _export_project(
        db,
        project_id,
        fmt=fmt,
        bilingual=bilingual,
        delivery=False,
        title_en=None,
        doc_title=None,
    )


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


@router.post("/projects/{project_id}/export")
def export_project_post(
    project_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """与 GET 导出等价，DTO 对齐参照：body 可指定交付版/标题。"""
    body = _payload_dict(payload)
    fmt = body.get("format") or body.get("fmt")
    fmt = fmt if isinstance(fmt, str) and fmt else "md"
    bilingual = body.get("bilingual")
    bilingual = bilingual if isinstance(bilingual, bool) else True
    delivery = body.get("delivery")
    delivery = delivery if isinstance(delivery, bool) else False
    return _export_project(
        db,
        project_id,
        fmt=fmt,
        bilingual=bilingual,
        delivery=delivery,
        title_en=_optional_text(body.get("title_en")),
        doc_title=_optional_text(body.get("doc_title")),
    )


# ---------- 模型服务（只读） ----------


def _provider_item(
    provider_id: str,
    display_name: str,
    base_url: str,
    model_name: str,
    *,
    has_api_key: bool,
    is_default: bool,
    is_verified: bool,
    last_test_error: str | None,
) -> dict:
    # 参照 provider DTO 的字段面保留齐全，便于前端类型与后续写接口恢复；
    # 本项目没有 credential_ref/api_mode 等列，给出稳定的等价默认值。
    return {
        "id": provider_id,
        "display_name": display_name,
        "base_url": base_url or "",
        "model_name": model_name or "",
        "credential_ref": "",
        "has_credential": has_api_key,
        "masked_key": None,
        "has_api_key": has_api_key,
        "api_mode": "openai-compatible",
        "timeout_seconds": 120,
        "max_retries": 2,
        "is_default": is_default,
        "is_verified": is_verified,
        "last_tested_at": None,
        "last_test_error": last_test_error,
        "config_version": 1,
    }


@router.get("/settings/providers")
def list_providers(db: Session = Depends(get_db)) -> list[dict]:
    """模型服务只读列表：服务库 + 设置页默认槽位兜底。

    项目页顶栏据此判断是否已有可用模型；参照的写接口暂不实现。
    """
    services = db.scalars(
        select(ModelService).order_by(
            ModelService.is_default.desc(),
            ModelService.created_at,
            ModelService.id,
        )
    ).all()
    rows = [
        _provider_item(
            str(service.id),
            service.model_name or service.base_url or f"服务 {service.id}",
            service.base_url,
            service.model_name,
            has_api_key=bool(secret_store.get_secret(f"service/{service.id}")),
            is_default=bool(service.is_default),
            is_verified=bool(service.is_verified),
            last_test_error=service.last_test_error,
        )
        for service in services
    ]

    if not any(row["is_default"] for row in rows):
        # 设置页默认槽位也能直接驱动翻译任务，但没有独立验证状态；
        # 已填 Key 即视为可尝试，真正不可用时由任务失败信息反馈。
        model_settings = db.get(ModelSettings, 1)
        if model_settings is not None and (
            model_settings.default_base_url or model_settings.default_model_name
        ):
            has_key = bool(secret_store.get_secret("settings/default"))
            rows.insert(
                0,
                _provider_item(
                    "default",
                    model_settings.default_model_name or "默认模型",
                    model_settings.default_base_url,
                    model_settings.default_model_name,
                    has_api_key=has_key,
                    is_default=True,
                    is_verified=has_key,
                    last_test_error=None,
                ),
            )
    return rows

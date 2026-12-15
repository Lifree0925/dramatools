"""术语锁定：Draft 全量完成后统一确定「无译名术语」的标准译名并写回知识库。

从 mangatrans terms/term_lock.rs 移植。Polish 阶段通过上下文强制使用，
保证跨窗口术语一致；定名结果解析失败时返回 0 而不是阻塞润色。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeItem
from apps.translation.models.translation_output import Translation
from apps.translation.models.translation_project import SourceSegment
from apps.translation.translation.llm_adapter import TranslationChat, TranslationLLMError
from apps.translation.translation.prompts import TERM_LOCK_SYSTEM
from apps.translation.translation.term_match import classify_term, enforcement_for

_MAX_SAMPLES = 5
# 模型输出 JSON 本身不可用时按参照「定名失败不阻塞」处理；调用侧错误
# （超时/网络/认证等）仍向上抛出，由任务层决定是否失败。
# context_length 同样非阻塞：待定术语过多导致锁定请求超限时，跳过锁定
# 继续 polish 即可；否则整任务失败，重试时 gate 重跑同样请求必然再失败。
_NON_BLOCKING_CODES = (
    "bad_json",
    "schema_validation",
    "output_truncated",
    "context_length",
)


class TermsLockOutput(BaseModel):
    """术语定名结果；额外字段忽略，缺 terms 视为解析失败。"""

    model_config = ConfigDict(extra="ignore")

    terms: dict[str, str]


@dataclass
class _PendingTerm:
    id: str
    canonical_key: str


def _parse_data(raw: Any) -> dict[str, Any]:
    """知识载荷可能是 JSON 列解码后的 dict，也可能是历史文本行。"""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _translation_of(data: dict[str, Any]) -> str:
    value = data.get("translation")
    return value.strip() if isinstance(value, str) else ""


def has_pending_untranslated_terms(db: Session, project_id: str) -> bool:
    """是否存在尚未锁定译名的已批准术语。

    有待定术语时不能提前润色：术语锁定需要 Draft 样本，必须等全量 Draft
    完成后统一锁名，否则前后窗口可能使用不同译名。
    """
    rows = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project_id,
            KnowledgeItem.item_type == "term",
            KnowledgeItem.status.in_(("approved", "auto_approved")),
        )
    ).all()
    return any(not _translation_of(_parse_data(item.data_json)) for item in rows)


def lock_untranslated_terms(
    db: Session,
    project_id: str,
    source_document_id: str,
    chat: TranslationChat,
    model: str,
) -> int:
    """为无译名的已批准术语确定译名并写回（新版本）。返回锁定数量。"""
    # 第一段：读库，收集待定术语与 Draft 样本
    rows = db.execute(
        select(
            KnowledgeItem.id,
            KnowledgeItem.canonical_key,
            KnowledgeItem.data_json,
        ).where(
            KnowledgeItem.project_id == project_id,
            KnowledgeItem.item_type == "term",
            KnowledgeItem.status.in_(("approved", "auto_approved")),
        )
    ).all()
    pending = [
        _PendingTerm(id=item_id, canonical_key=canonical_key)
        for item_id, canonical_key, data_json in rows
        if not _translation_of(_parse_data(data_json))
    ]
    if not pending:
        return 0

    seg_rows = db.execute(
        select(SourceSegment.id, SourceSegment.source_text)
        .where(SourceSegment.source_document_id == source_document_id)
        .order_by(SourceSegment.segment_no)
    ).all()

    # 最新 draft：version 降序，每个 segment 取第一行
    latest_draft: dict[str, str] = {}
    draft_rows = db.execute(
        select(Translation.segment_id, Translation.target_text)
        .where(Translation.stage == "draft")
        .order_by(Translation.version.desc())
    ).all()
    for segment_id, target_text in draft_rows:
        latest_draft.setdefault(segment_id, target_text)

    # 每个待定术语的原文/草稿样本（最多 5 段）
    samples: dict[str, list[str]] = {term.canonical_key: [] for term in pending}
    for segment_id, source_text in seg_rows:
        for term in pending:
            bucket = samples[term.canonical_key]
            if len(bucket) >= _MAX_SAMPLES:
                continue
            if term.canonical_key in source_text:
                bucket.append(
                    f"{_trim_chars(source_text, 160)} => "
                    f"{_trim_chars(latest_draft.get(segment_id, ''), 160)}"
                )

    # 无正文样本的术语无法定名，跳过
    candidates = {key: value for key, value in samples.items() if value}
    if not candidates:
        return 0

    # 参照 BTreeMap 序列化：键排序、不转义中文
    user = json.dumps(candidates, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        response = chat.chat(
            [
                {"role": "system", "content": TERM_LOCK_SYSTEM},
                {"role": "user", "content": f"Terms and sample context:\n{user}"},
            ],
            TermsLockOutput,
            temperature=0.2,
            thinking="disabled",
            reasoning_effort=None,
            max_tokens=None,
            stage="term_lock",
        )
    except TranslationLLMError as exc:
        if exc.code in _NON_BLOCKING_CODES:
            return 0
        raise

    try:
        if isinstance(response, TermsLockOutput):
            terms = response.terms
        elif isinstance(response, dict):
            terms = TermsLockOutput.model_validate(response).terms
        else:
            return 0
    except ValidationError:
        return 0
    if not terms:
        return 0

    # 第二段：写回（并发/重跑保护：已有译名不动）
    locked = 0
    try:
        for term in pending:
            name = terms.get(term.canonical_key)
            if not isinstance(name, str):
                continue
            name = name.strip()
            if not name:
                continue
            # 重新读取实时行：另一个进程可能已经写入译名，不能覆盖
            live = db.execute(
                select(KnowledgeItem)
                .where(KnowledgeItem.id == term.id)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if live is None:
                continue
            # SQLAlchemy 不追踪 JSON 字典的原地修改：先复制再整体赋值，
            # 否则 data 与原值只差 translation 时不会判定为脏字段。
            data = dict(_parse_data(live.data_json))
            if _translation_of(data):
                continue
            data["translation"] = name
            kind = data.get("term_kind")
            kind = kind.strip() if isinstance(kind, str) else ""
            data["term_kind"] = kind or classify_term(term.canonical_key, data)
            declared = data.get("enforcement")
            declared = declared.strip() if isinstance(declared, str) else ""
            data["enforcement"] = declared or enforcement_for(term.canonical_key, data)
            live.data_json = data
            live.version = int(live.version or 1) + 1
            live.updated_at = datetime.now(UTC)
            locked += 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    return locked


def _trim_chars(value: str, limit: int) -> str:
    """截断到最多 limit 个字符（Python 切片语义，先去除首尾空白）。"""
    trimmed = value.strip()
    return trimmed if len(trimmed) <= limit else trimmed[:limit]

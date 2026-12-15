"""翻译批次层：窗口规划、窗口材料、落库、术语与称谓归一。

从 mangatrans translation_batch.rs 移植不依赖 provider 调用的部分。Draft/
Polish 模型调用、driver 主循环（worker.rs）与 QA 自然化属于 P2.3f 及后续，
本模块暂不包含；风格指南失效标记也随风格基线延后。
"""

import copy
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.translation.models.translation_output import Translation
from apps.translation.models.translation_project import Chapter, SourceSegment
from apps.translation.translation.context_builder import (
    ContextResult,
    build_context,
    build_project_bible,
)
from apps.translation.translation.context_cache import get_project_knowledge
from apps.translation.translation.term_match import (
    build_speaker_map,
    build_term_records,
    forced_term_specs,
    normalize,
)
from apps.translation.translation.title_service import preserved_title_for_segment
from apps.translation.translation.translation import TranslationEntryModel
from apps.translation.translation.window_planner import build_windows

PROMPT_VERSION = "v7"

ADDRESS_TITLES: tuple[tuple[str, str], ...] = (
    ("先生", "Mr."),
    ("夫人", "Mrs."),
    ("小姐", "Miss"),
    ("女士", "Ms."),
)

_TARGET_HONORIFIC_RE = re.compile(r"\b(Mr|Mrs|Ms|Miss|Madam)\.?\s+([A-Z][A-Za-z'’-]*)\b")
_ELDER_SOURCE_RE = re.compile(r"([A-Z][A-Za-z'’-]+)老先生")
_ADDRESS_SOURCE_RE = re.compile(r"([A-Za-z][A-Za-z'’-]{1,20})(先生|夫人|小姐|女士)")
_NAME_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'’-]*")
_RELATION_POSSESSIVE_RE = re.compile(
    r"(?i)\b([A-Z][A-Za-z'’-]*)['’]s\s+(mother|father|wife|husband)\b"
)
_RELATION_OF_RE = re.compile(r"(?i)\b(mother|father|wife|husband)\s+of\s+([A-Z][A-Za-z'’-]*)\b")


@dataclass
class InsertTranslationArgs:
    """与参照 InsertTranslationArgs 对齐；JSON 字段在落库前已序列化为文本。"""

    segment_id: str
    stage: str
    target_text: str
    review_status: str
    freshness_status: str
    notes_json: str
    ambiguity_json: str
    model_name: str
    provider_id: str
    prompt_version: str
    context_snapshot_json: str
    source_hash: str


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _compact_json(value: Any) -> str:
    # serde_json 默认 Map 为 BTreeMap（键排序）且不转义中文；sort_keys 保证
    # 快照文本与参照逐字节同形，compact 分隔符与 serde_json::to_string 一致。
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _json_or(value: Any, fallback: str) -> str:
    # 对齐参照 to_string(...).unwrap_or_else：不可序列化时写空结构而不是中断落库
    try:
        return _compact_json(value)
    except (TypeError, ValueError):
        return fallback


def _utcnow_sqlite() -> str:
    # SQLite DateTime 结果处理器只认 "YYYY-MM-DD HH:MM:SS.ffffff"；参照的
    # RFC3339（带 T/Z）在本项目 ORM 读取时会解析失败。
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _segment_dict(seg: SourceSegment) -> dict[str, Any]:
    return {
        "id": seg.id,
        "project_id": seg.project_id,
        "source_document_id": seg.source_document_id,
        "chapter_id": seg.chapter_id,
        "scene_id": seg.scene_id,
        "segment_no": seg.segment_no,
        "segment_type": seg.segment_type,
        "speaker_name": seg.speaker_name,
        "source_text": seg.source_text,
        "source_start": seg.source_start,
        "source_end": seg.source_end,
        "source_hash": seg.source_hash,
    }


def expand_translation_task(
    db: Session,
    task_id: int,
    source_document_id: str,
    segment_subset: list[str] | None = None,
) -> int:
    """把任务展开为窗口级 task_items（串行执行顺序即窗口顺序）。"""
    rows = db.scalars(
        select(SourceSegment)
        .where(SourceSegment.source_document_id == source_document_id)
        .order_by(SourceSegment.segment_no)
    ).all()
    subset = set(segment_subset) if segment_subset is not None else None
    segments = [_segment_dict(seg) for seg in rows if subset is None or seg.id in subset]
    windows = build_windows(segments)
    if windows:
        db.execute(
            text(
                "INSERT INTO task_items "
                "(id, task_id, segment_id, window_id, status, phase, attempts, "
                "window_segments_json) "
                "VALUES (:id, :task_id, :segment_id, :window_id, 'pending', "
                "'draft', 0, :window_segments_json)"
            ),
            [
                {
                    "id": str(uuid.uuid4()),
                    "task_id": task_id,
                    "segment_id": window[0]["id"],
                    "window_id": f"WIN_{index:04d}",
                    "window_segments_json": _compact_json([seg["id"] for seg in window]),
                }
                for index, window in enumerate(windows)
            ],
        )
    db.commit()
    return len(windows)


def approved_knowledge_entries(
    db: Session, project_id: str, item_types: list[str] | tuple[str, ...]
) -> list[dict[str, Any]]:
    wanted = set(item_types)
    return [
        item
        for item in get_project_knowledge(db, project_id)
        if isinstance(item.get("item_type"), str) and item.get("item_type") in wanted
    ]


def forced_terms_for_text(
    db: Session, project_id: str, window_text: str
) -> dict[str, dict[str, Any]]:
    """文本命中的「精确执行术语」。"""
    entries = approved_knowledge_entries(db, project_id, ["term"])
    records = build_term_records(entries)
    return forced_term_specs(records, window_text)


def speaker_map_for_project(db: Session, project_id: str) -> dict[str, str]:
    """角色名 -> 英文正式名，用于译文说话人锚点校验。"""
    entries = approved_knowledge_entries(db, project_id, ["character"])
    return build_speaker_map(entries)


def window_forced_terms(
    db: Session, project_id: str, window: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """窗口内命中的精确术语：{原文词形: {en, variants, ...}}。"""
    window_text = "".join(seg["source_text"] for seg in window)
    return forced_terms_for_text(db, project_id, window_text)


def insert_translation_row(db: Session, args: InsertTranslationArgs) -> tuple[str, int]:
    """原子版本号写入：INSERT ... SELECT COALESCE(MAX(version), 0) + 1。

    并发写入撞上 UNIQUE(segment_id, version) 时按参照重试 4 次；每次重试
    在 SAVEPOINT 内完成，避免把同批次已写入的其它段落一起回滚。
    """
    sql = text(
        "INSERT INTO translations ("
        "id, segment_id, version, stage, target_text, review_status, "
        "freshness_status, notes_json, ambiguity_json, model_name, provider_id, "
        "prompt_version, context_snapshot_json, source_hash, created_at"
        ") SELECT "
        ":id, :segment_id, COALESCE(MAX(version), 0) + 1, :stage, :target_text, "
        ":review_status, :freshness_status, :notes_json, :ambiguity_json, "
        ":model_name, :provider_id, :prompt_version, :context_snapshot_json, "
        ":source_hash, :created_at "
        "FROM translations WHERE segment_id = :segment_id"
    )
    for attempt in range(4):
        translation_id = str(uuid.uuid4())
        params = {
            "id": translation_id,
            "segment_id": args.segment_id,
            "stage": args.stage,
            "target_text": args.target_text,
            "review_status": args.review_status,
            "freshness_status": args.freshness_status,
            "notes_json": args.notes_json,
            "ambiguity_json": args.ambiguity_json,
            "model_name": args.model_name,
            "provider_id": args.provider_id,
            "prompt_version": args.prompt_version,
            "context_snapshot_json": args.context_snapshot_json,
            "source_hash": args.source_hash,
            "created_at": _utcnow_sqlite(),
        }
        try:
            with db.begin_nested():
                db.execute(sql, params)
            version = db.execute(
                text("SELECT version FROM translations WHERE id = :id"),
                {"id": translation_id},
            ).scalar()
            return translation_id, int(version or 1)
        except SQLAlchemyError as err:
            message = str(err)
            retryable = (
                "locked" in message or "busy" in message or "UNIQUE constraint failed" in message
            )
            if not retryable or attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))
    # 循环内要么返回、要么在最后一次异常时 raise；此行仅满足类型完整性。
    raise RuntimeError("译文写入重试次数耗尽")


def persist_stage(
    db: Session,
    window: list[dict[str, Any]],
    entries: list[TranslationEntryModel],
    stage: str,
    context: ContextResult,
    model: str,
    only_segment_ids: set[str] | None = None,
    review_status: str | None = None,
) -> None:
    """按阶段入库（draft 与 polished 分别持久化）；按 segment_id 映射回填。"""
    by_id = {entry.segment_id: entry for entry in entries}
    try:
        for src in window:
            if only_segment_ids is not None and src["id"] not in only_segment_ids:
                continue
            entry = by_id.get(src["id"])
            if entry is None:
                # 缺失段不入库（调用方必须先过 validate_window）
                continue
            target_text = entry.target_text
            notes = list(entry.notes)
            # 开头已带英文标题的片段：确定性保留原文英文标题
            title = preserved_title_for_segment(
                src["segment_no"], src["segment_type"], src["source_text"], 3
            )
            if title is not None:
                target_text = title
                notes.append("source-title-preserved")
            insert_translation_row(
                db,
                InsertTranslationArgs(
                    segment_id=src["id"],
                    stage=stage,
                    target_text=target_text,
                    review_status=(review_status if review_status is not None else "unreviewed"),
                    freshness_status="current",
                    notes_json=_json_or(notes, "[]"),
                    ambiguity_json=_json_or(entry.ambiguity, "[]"),
                    model_name=model,
                    provider_id="default",
                    prompt_version=PROMPT_VERSION,
                    context_snapshot_json=_json_or(context.snapshot, "{}"),
                    source_hash=sha256(src["source_text"]),
                ),
            )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise




def window_material_internal(
    db: Session,
    project_id: str,
    window: list[dict[str, Any]],
    carry_over: dict[str, Any] | None,
    reserved_tokens: int,
    lean: bool,
    draft_only: bool,
    adjacent_prev: str = "",
    adjacent_next: str = "",
) -> tuple[list[dict[str, Any]], ContextResult, Any | None]:
    """窗口公共材料：segment dicts、style guide、知识/剧情卡、context。"""
    knowledge = get_project_knowledge(db, project_id)
    # 章节剧情卡从预生成知识读取；人物状态与故事事实的数据源仍待接入
    storyline = _storyline_for_window(db, knowledge, window)
    states: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    # 风格基线（style_guides 表）尚未接入，固定 None；接入时在此查询
    style_guide: dict[str, Any] | None = None

    # 模型按窗口内序号复述 segment_id：窗口合并后单窗可达上百段，
    # 复述 32 位 uuid 极易出错导致整窗重试；序号在落库前再映射回 uuid。
    seg_dicts = [
        {
            "segment_id": str(index + 1),
            "segment_uuid": seg["id"],
            "segment_no": seg["segment_no"],
            "segment_type": seg["segment_type"],
            "speaker_name": seg["speaker_name"],
            "source_text": seg["source_text"],
            "line_count_optional": preserved_title_for_segment(
                seg["segment_no"], seg["segment_type"], seg["source_text"], 3
            )
            is not None,
        }
        for index, seg in enumerate(window)
    ]
    # Lean 是上下文撑满后的保命路径，不再塞完整项目前缀
    project_bible = (
        "" if lean else build_project_bible(knowledge, None if draft_only else style_guide, lean)
    )
    context_style = None if draft_only else style_guide
    context = build_context(
        seg_dicts,
        None,
        knowledge,
        context_style,
        carry_over,
        storyline,
        states,
        facts,
        project_bible,
        adjacent_prev,
        adjacent_next,
        6000,
        reserved_tokens,
        lean,
        draft_only,
    )
    return seg_dicts, context, style_guide


def _storyline_for_window(
    db: Session,
    knowledge: list[dict[str, Any]],
    window: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """取窗口所属章节的预生成剧情卡；窗口跨章时按首段章节匹配。

    返回 data 合并知识条目 id：build_context 把 id 并入快照的
    knowledge_ids，编辑剧情卡才能经 mark_stale_for_knowledge 触发译文失效。
    """
    if not window:
        return None
    chapter_id = None
    for seg in window:
        if isinstance(seg.get("chapter_id"), str) and seg["chapter_id"]:
            chapter_id = seg["chapter_id"]
            break
    if chapter_id is None:
        return None
    chapter_no = db.scalar(select(Chapter.chapter_no).where(Chapter.id == chapter_id))
    if chapter_no is None:
        return None
    for item in knowledge:
        if item.get("item_type") != "storyline":
            continue
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        if data.get("chapter_no") == chapter_no:
            return {**data, "id": item.get("id")}
    return None


def _is_empty_snapshot_value(value: Any) -> bool:
    # 对齐参照：只有 null/空串/空数组/空对象算空，0 与 false 不算。
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return not value
    if isinstance(value, dict):
        return not value
    return False


def merge_split_contexts(parts: list[ContextResult]) -> ContextResult:
    """合并拆分窗口的上下文快照，保证译文可追溯。"""
    if len(parts) == 1:
        return copy.deepcopy(parts[0])
    snapshot: dict[str, Any] = {
        "knowledge_ids": [],
        "scene_card_id": None,
        "carry_over_hash": None,
    }
    for ctx in parts:
        source = ctx.snapshot if isinstance(ctx.snapshot, dict) else {}
        for key, value in source.items():
            if key == "knowledge_ids":
                if isinstance(value, list):
                    merged: list[Any] = snapshot["knowledge_ids"]
                    for item in value:
                        if item not in merged:
                            merged.append(item)
                    snapshot["knowledge_ids"] = merged
            elif _is_empty_snapshot_value(snapshot.get(key)):
                snapshot[key] = value
    return ContextResult(
        prompt_text="\n\n".join(ctx.prompt_text for ctx in parts),
        report={"split_window": len(parts)},
        snapshot=snapshot,
        total_tokens=sum(ctx.total_tokens for ctx in parts),
    )


def keep_possessive(original: str, replacement: str) -> str:
    if original.endswith("’") and original.endswith("’s"):
        return f"{replacement}’s"
    if original.endswith("'s"):
        return f"{replacement}'s"
    return replacement


def apply_known_honorifics(text: str, family_by_given: dict[str, str]) -> str:
    """将 Mr./Mrs. + 名字改为姓氏；家庭姓氏只来自项目人物知识。"""
    if not text or not family_by_given:
        return text
    out: list[str] = []
    cursor = 0
    replaced_any = False
    for match in _TARGET_HONORIFIC_RE.finditer(text):
        given = match.group(2)
        family = family_by_given.get(given.lower())
        out.append(text[cursor : match.start()])
        cursor = match.end()
        if family is None:
            # 未知名字保留原文
            out.append(match.group(0))
            continue
        raw_title = match.group(1)
        if raw_title.lower() == "madam":
            replacement = f"Mrs. {family}"
        elif raw_title.lower() == "miss":
            replacement = f"Miss {family}"
        else:
            replacement = f"{raw_title}. {family}"
        out.append(keep_possessive(match.group(0), replacement))
        replaced_any = True
    if not replaced_any:
        return text
    out.append(text[cursor:])
    return "".join(out)


def apply_source_honorifics(
    text: str,
    source_text: str,
    family_by_given: dict[str, str],
    approved_addresses: dict[str, str] | None,
) -> str:
    """按原文称谓顺序修正目标中的头衔组合。"""
    if not text or not source_text:
        return text
    # “Sterling老先生”不是 Mr. + 姓氏的普通称谓，保持「老/先辈」限定
    for elder in _ELDER_SOURCE_RE.finditer(source_text):
        family = elder.group(1)
        pattern = re.compile(rf"\bMr\.?\s+{re.escape(family)}\b")
        elder_ok = re.search(rf"(?i)\bthe\s+elder\s+Mr\.?\s+{re.escape(family)}\b", text)
        if not elder_ok:
            text = pattern.sub(f"the elder Mr. {family}", text, count=1)

    addresses = [
        (match.group(0), match.group(1), match.group(2))
        for match in _ADDRESS_SOURCE_RE.finditer(source_text)
    ]
    targets = [
        (match.group(0), match.group(1), match.group(2))
        for match in _TARGET_HONORIFIC_RE.finditer(text)
    ]
    if not addresses or not targets:
        return text
    known_families = {normalize(family) for family in family_by_given.values() if family}
    aligned = len(targets) == len(addresses)
    expected: list[str | None] = []
    for index, (full_source, given, suffix) in enumerate(addresses):
        title = next(
            (title for address_suffix, title in ADDRESS_TITLES if address_suffix == suffix),
            "Mr.",
        )
        approved = (
            approved_addresses.get(normalize(full_source))
            if approved_addresses is not None
            else None
        )
        family = family_by_given.get(given.lower())
        target_name = targets[index][2] if aligned else ""
        if family is not None:
            expected.append(f"{title} {family}")
        elif approved is not None:
            expected.append(approved)
        elif normalize(given) in known_families:
            expected.append(f"{title} {given}")
        elif target_name and normalize(target_name) in known_families:
            # 目标错误套用了别的已知家族姓：退回自然的名称呼
            expected.append(given)
        elif (
            suffix in ("小姐", "女士", "夫人")
            and target_name
            and normalize(target_name) == normalize(given)
        ):
            # 未知女性姓氏：直接称呼名，避免称谓+名的非母语形式
            expected.append(given)
        else:
            # 无法确认原称谓的姓氏时，保留目标中已有的未知称谓
            expected.append(None)

    if len(targets) == len(expected):
        # 同句多人：按顺序一一替换；未知项的原文称谓保持不动。
        out: list[str] = []
        cursor = 0
        for (full_target, _title, _name), wanted in zip(targets, expected, strict=True):
            position = text.find(full_target, cursor)
            if position == -1:
                continue
            out.append(text[cursor:position])
            out.append(keep_possessive(full_target, wanted) if wanted is not None else full_target)
            cursor = position + len(full_target)
        out.append(text[cursor:])
        return "".join(out)

    if len(addresses) != 1 or expected[0] is None:
        return text
    # 单人且目标只有一处：允许修正错误姓氏；目标多处时交给顺序对齐或修复层
    if len(targets) == 1:
        full_target = targets[0][0]
        wanted = expected[0]
        position = text.find(full_target)
        if position != -1:
            return (
                text[:position]
                + keep_possessive(full_target, wanted)
                + text[position + len(full_target) :]
            )
    return text


def honorific_family_map(db: Session, project_id: str) -> dict[str, str]:
    """从人物知识推出称呼姓氏；只做人名与直系关系可证实的映射。"""
    items = get_project_knowledge(db, project_id)
    chars = [item for item in items if item.get("item_type") == "character"]

    def character_name(character: dict[str, Any]) -> str:
        data = character.get("data")
        data = data if isinstance(data, dict) else {}
        translation = data.get("translation")
        if isinstance(translation, str):
            name = translation.strip()
            if name:
                return name
        canonical = character.get("canonical_key")
        return canonical.strip() if isinstance(canonical, str) else ""

    full: list[tuple[str, str]] = []
    for character in chars:
        tokens = _NAME_TOKEN_RE.findall(character_name(character))
        if len(tokens) >= 2:
            full.append((tokens[0], tokens[-1]))
    mapping = {given.lower(): family for given, family in full}
    full_map = dict(full)
    # 单名人物（如 Helen 是 Damian 的母亲）：从显式直系关系推导家族姓氏
    for character in chars:
        data = character.get("data")
        data = data if isinstance(data, dict) else {}
        tokens = _NAME_TOKEN_RE.findall(character_name(character))
        if len(tokens) != 1:
            continue
        desc = " ".join(
            value
            for key in ("role", "role_translation", "relationships")
            if isinstance(value := data.get(key), str)
        )
        given = None
        relation = _RELATION_POSSESSIVE_RE.search(desc)
        if relation is not None:
            given = relation.group(1)
        else:
            relation = _RELATION_OF_RE.search(desc)
            if relation is not None:
                given = relation.group(2)
        if given is None:
            continue
        family = full_map.get(given)
        if family is not None:
            mapping.setdefault(tokens[0].lower(), family)
    return mapping


def mark_stale_for_knowledge(db: Session, knowledge_id: str) -> int:
    """知识变化后标记受影响译文 stale。"""
    try:
        rows = db.execute(
            select(
                Translation.id,
                Translation.context_snapshot_json,
            ).where(Translation.freshness_status == "current")
        ).all()
        touched = 0
        for translation_id, raw_snapshot in rows:
            snapshot: Any = raw_snapshot
            if isinstance(raw_snapshot, str):
                try:
                    snapshot = json.loads(raw_snapshot)
                except ValueError:
                    snapshot = {}
            if not isinstance(snapshot, dict):
                snapshot = {}
            knowledge_ids = snapshot.get("knowledge_ids")
            if isinstance(knowledge_ids, list) and any(
                item == knowledge_id for item in knowledge_ids
            ):
                db.execute(
                    update(Translation)
                    .where(Translation.id == translation_id)
                    .values(freshness_status="stale")
                )
                touched += 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise
    return touched

"""角色声音卡生成、存储与查询。

声音卡使用独立的 ``voice`` 知识项，canonical_key 保持源角色名，便于窗口按
speaker 精确命中；角色别名继续存 knowledge_aliases，不参与术语匹配。
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeAlias, KnowledgeItem
from apps.translation.models.translation_project import (
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.context_cache import (
    get_project_knowledge,
    invalidate_project_knowledge,
)
from apps.translation.translation.llm_adapter import TranslationChat, TranslationLLMError
from apps.translation.translation.term_match import normalize
from apps.translation.translation.translation import chat_json_validate
from core.llm.errors import ConfigurationError
from core.models.task import Task
from core.tasks.snapshot import capture_model_snapshot, endpoint_from_snapshot

logger = logging.getLogger(__name__)

VOICE_CARD_ITEM_TYPE = "voice"
VOICE_CARD_SOURCE = "voice_card"
VOICE_CARD_PROMPT_VERSION = "voice-card-v1"

_BATCH_SIZE = 8
_MAX_SAMPLES = 20
_MAX_SAMPLE_CHARS = 600
_MAX_OUTLINE_CHARS = 20_000
_MAX_TABOOS = 8
_MAX_REWRITE_EXAMPLES = 3
_VOICE_CARD_MAX_TOKENS = 12_000

_EMOTION_CUES: dict[str, tuple[str, ...]] = {
    "anger": ("怒", "吼", "厉声", "咆哮", "咬牙", "喝斥", "阴沉", "冷硬"),
    "mockery": ("嘲", "讽", "讥", "冷笑", "阴阳", "挖苦"),
    "tenderness": ("温柔", "轻声", "柔声", "低声", "柔和", "哄"),
    "fear": ("恐惧", "害怕", "颤", "慌", "惊恐", "怯"),
}
_CUE_RE = re.compile(r"[（(]([^）)]{1,48})[）)]")
_DIALOGUE_PREFIX_RE = re.compile(
    r"^[^：:\n]{1,80}(?:[（(][^）)]{1,48}[）)])?[：:]\s*(.*)$"
)

VOICE_CARD_SYSTEM = r"""You are a dialogue voice director building reusable English voice cards for a Chinese-to-English screenplay translation pipeline.

Use only the supplied character profiles, outline, and dialogue samples. Do not invent plot facts. Infer delivery patterns from repeated wording, sentence length, rhythm, punctuation, forms of address, self-reference, and explicit parenthetical cues.

For every role in the input, return one card:
- "name": the exact source role name shown in the input.
- "speaking_style": concise English guidance on sentence length, rhythm, verbal habits, register, and recurring expressions.
- "emotional_range": English guidance for anger, mockery, tenderness, and fear, including wording and sentence-shape changes. Use an empty string only when the evidence is genuinely insufficient.
- "address_habits": how the character addresses others and refers to themself; include nicknames, honorifics, insults, and self-reference where evidenced.
- "language_taboos": English descriptions of words or sentence forms this character would not use. Do not invent arbitrary censorship; return an empty list when unsupported.
- "rewrite_examples": 2-3 examples of the SAME neutral English line rewritten in this character's voice. Every example must be English and must preserve the neutral line's meaning.

All card content must be in English. Keep cards practical for a translator, specific rather than generic, and grounded in the supplied evidence. Return only JSON matching the required schema."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class VoiceEmotionalRange(_Model):
    anger: str = ""
    mockery: str = ""
    tenderness: str = ""
    fear: str = ""


class VoiceRewriteExample(_Model):
    neutral_line: str
    in_voice_line: str


class VoiceCardDraft(_Model):
    name: str
    speaking_style: str = Field(min_length=1)
    emotional_range: VoiceEmotionalRange = Field(default_factory=VoiceEmotionalRange)
    address_habits: str = ""
    language_taboos: list[str] = Field(default_factory=list)
    rewrite_examples: list[VoiceRewriteExample] = Field(default_factory=list)


class VoiceCardsOutput(_Model):
    cards: list[VoiceCardDraft] = Field(default_factory=list)


class VoiceCardGenerationError(Exception):
    """声音卡生成失败；retryable 供 API 与前端决定是否直接重试。"""

    def __init__(self, message: str, *, code: str, retryable: bool) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class VoiceSample:
    segment_no: int
    cue: str
    body: str


@dataclass
class VoiceRole:
    name: str
    aliases: set[str] = field(default_factory=set)
    profile: dict[str, Any] | None = None
    samples: list[VoiceSample] = field(default_factory=list)


@dataclass
class VoiceMaterials:
    outline: str
    roles: list[VoiceRole]


@dataclass(frozen=True)
class VoiceCardGenerationResult:
    character_count: int
    card_count: int
    batch_count: int
    model_name: str
    config_source: str


def _character_profiles(knowledge: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in knowledge if item.get("item_type") == "character"]


def _role_forms(role: VoiceRole) -> set[str]:
    return {normalize(role.name), *(normalize(alias) for alias in role.aliases if alias.strip())}


def _profile_index(
    profiles: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]]]:
    by_name: dict[str, dict[str, Any]] = {}
    by_form: dict[str, set[str]] = defaultdict(set)
    for profile in profiles:
        name = profile.get("canonical_key")
        if not isinstance(name, str) or not name.strip():
            continue
        clean_name = name.strip()
        by_name.setdefault(clean_name, profile)
        forms = [clean_name]
        aliases = profile.get("aliases")
        if isinstance(aliases, list):
            forms.extend(alias for alias in aliases if isinstance(alias, str))
        for form in forms:
            if form.strip():
                by_form[normalize(form.strip())].add(clean_name)
    return by_name, by_form


def _dialogue_body(text: str) -> str:
    match = _DIALOGUE_PREFIX_RE.match(text)
    return (match.group(1) if match else text).strip()


def _sample_text(text: str) -> str:
    body = _dialogue_body(text)
    return body if len(body) <= _MAX_SAMPLE_CHARS else body[:_MAX_SAMPLE_CHARS].rstrip() + "…"


def _cues(text: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in _CUE_RE.finditer(text)
        if match.group(1).strip()
    ]


def _categories(cue: str) -> set[str]:
    return {
        category
        for category, markers in _EMOTION_CUES.items()
        if any(marker in cue for marker in markers)
    }


def _spread(values: list[VoiceSample], count: int) -> list[VoiceSample]:
    if count <= 0 or not values:
        return []
    if count >= len(values):
        return list(values)
    if count == 1:
        return [values[len(values) // 2]]
    indexes = {
        round(index * (len(values) - 1) / (count - 1))
        for index in range(count)
    }
    return [values[index] for index in sorted(indexes)]


def representative_samples(samples: list[VoiceSample], limit: int = _MAX_SAMPLES) -> list[VoiceSample]:
    """优先覆盖不同情绪与提示词，再按全剧时间线补足。"""
    unique: list[VoiceSample] = []
    seen: set[tuple[str, str]] = set()
    for sample in sorted(samples, key=lambda row: row.segment_no):
        key = (sample.cue, sample.body)
        if sample.body and key not in seen:
            seen.add(key)
            unique.append(sample)

    selected_ids: set[int] = set()
    selected: list[VoiceSample] = []

    def take(rows: list[VoiceSample], count: int) -> None:
        available = [row for row in rows if id(row) not in selected_ids]
        for row in _spread(available, count):
            selected_ids.add(id(row))
            selected.append(row)

    for category in ("anger", "mockery", "tenderness", "fear"):
        category_rows = [row for row in unique if category in _categories(row.cue)]
        take(category_rows, 3)

    cue_buckets: dict[str, list[VoiceSample]] = defaultdict(list)
    for row in unique:
        if row.cue:
            cue_buckets[row.cue].append(row)
    for cue_rows in cue_buckets.values():
        if len(selected) >= limit:
            break
        take(cue_rows, 1)

    take(unique, limit - len(selected))
    return sorted(selected[:limit], key=lambda row: row.segment_no)


def _active_document(db: Session, project_id: str) -> SourceDocument:
    project = db.get(TranslationProject, project_id)
    if project is None:
        raise VoiceCardGenerationError("项目不存在", code="project_not_found", retryable=False)
    if not project.active_source_document_id:
        raise VoiceCardGenerationError(
            "尚未导入并解析原文", code="source_missing", retryable=False
        )
    document = db.get(SourceDocument, project.active_source_document_id)
    if document is None or document.project_id != project_id:
        raise VoiceCardGenerationError(
            "活动源文档不存在，请重新导入剧本", code="source_missing", retryable=False
        )
    return document


def collect_voice_materials(db: Session, project_id: str) -> VoiceMaterials:
    document = _active_document(db, project_id)
    knowledge = get_project_knowledge(db, project_id)
    profiles = _character_profiles(knowledge)
    by_name, by_form = _profile_index(profiles)

    roles = {
        name: VoiceRole(
            name=name,
            aliases={
                alias.strip()
                for alias in profile.get("aliases", [])
                if isinstance(alias, str) and alias.strip() and alias.strip() != name
            },
            profile=profile,
        )
        for name, profile in by_name.items()
    }

    rows = db.execute(
        select(
            SourceSegment.segment_no,
            SourceSegment.speaker_name,
            SourceSegment.source_text,
        )
        .where(
            SourceSegment.source_document_id == document.id,
            SourceSegment.segment_type == "dialogue",
            SourceSegment.speaker_name.is_not(None),
        )
        .order_by(SourceSegment.segment_no)
    ).all()
    for segment_no, raw_speaker, raw_text in rows:
        if not isinstance(raw_speaker, str) or not raw_speaker.strip():
            continue
        speaker = raw_speaker.strip()
        candidates = by_form.get(normalize(speaker), set())
        canonical = next(iter(candidates)) if len(candidates) == 1 else speaker
        role = roles.setdefault(
            canonical,
            VoiceRole(
                name=canonical,
                profile=by_name.get(canonical),
            ),
        )
        if speaker != canonical:
            role.aliases.add(speaker)
        text = raw_text if isinstance(raw_text, str) else ""
        role.samples.append(
            VoiceSample(
                segment_no=int(segment_no),
                cue=" | ".join(_cues(text)),
                body=_sample_text(text),
            )
        )

    outline_rows = db.scalars(
        select(SourceSegment.source_text)
        .where(
            SourceSegment.source_document_id == document.id,
            SourceSegment.segment_type == "outline",
            SourceSegment.chapter_id.is_(None),
        )
        .order_by(SourceSegment.segment_no)
    ).all()
    outline = "\n".join(
        text.strip()
        for text in outline_rows
        if isinstance(text, str) and text.strip()
    )
    if len(outline) > _MAX_OUTLINE_CHARS:
        outline = outline[:_MAX_OUTLINE_CHARS].rstrip() + "\n[OUTLINE TRUNCATED]"

    for role in roles.values():
        role.samples = representative_samples(role.samples)
    ordered = sorted(roles.values(), key=lambda role: (role.name.casefold(), role.name))
    return VoiceMaterials(outline=outline, roles=ordered)


def _profile_payload(role: VoiceRole) -> dict[str, Any]:
    data = role.profile.get("data") if role.profile else None
    profile = data if isinstance(data, dict) else {}
    keys = (
        "translation",
        "personality",
        "speech_style",
        "emotional_range",
        "forms_of_address",
        "role",
        "relationships",
        "notes",
    )
    return {
        "name": role.name,
        "aliases": sorted(role.aliases),
        "profile": {key: profile[key] for key in keys if key in profile},
    }


def render_voice_card_input(materials: VoiceMaterials, roles: list[VoiceRole]) -> str:
    blocks: list[str] = []
    if materials.outline:
        blocks.append("[SOURCE OUTLINE]\n" + materials.outline)
    blocks.append(
        "[CHARACTER PROFILES]\n"
        + "\n".join(
            json.dumps(_profile_payload(role), ensure_ascii=False, separators=(",", ":"))
            for role in roles
        )
    )
    sample_blocks: list[str] = []
    for role in roles:
        if not role.samples:
            sample_blocks.append(f"### {role.name}\n(no dialogue samples)")
            continue
        lines = []
        for sample in role.samples:
            cue = f" ({sample.cue})" if sample.cue else ""
            lines.append(f"- {sample.body}{cue}")
        sample_blocks.append(f"### {role.name}\n" + "\n".join(lines))
    blocks.append("[DIALOGUE SAMPLES]\n" + "\n\n".join(sample_blocks))
    blocks.append(
        "[ROLES REQUIRED]\n"
        + "\n".join(f"- {role.name}" for role in roles)
    )
    return "\n\n".join(blocks)


def _resolve_generation_endpoint(
    db: Session, project_id: str, task_id: int | None
) -> tuple[Any, str, str]:
    if task_id is None:
        snapshot = capture_model_snapshot(db)
        config = endpoint_from_snapshot(snapshot, "default")
        return config, config.model_name, "project_default"

    task = db.get(Task, task_id)
    if task is None or task.task_type != "translation":
        raise VoiceCardGenerationError(
            "翻译任务不存在", code="task_not_found", retryable=False
        )
    snapshot = task.config_snapshot_json if isinstance(task.config_snapshot_json, dict) else {}
    document_id = snapshot.get("source_document_id")
    document = db.get(SourceDocument, document_id) if isinstance(document_id, str) else None
    if document is None or document.project_id != project_id:
        raise VoiceCardGenerationError(
            "翻译任务不属于该项目", code="task_not_in_project", retryable=False
        )
    config = endpoint_from_snapshot(snapshot, "default")
    return config, config.model_name, "task_snapshot"


def _resolve_output_roles(
    output: VoiceCardsOutput, roles: list[VoiceRole]
) -> dict[str, VoiceCardDraft]:
    role_by_form: dict[str, str] = {}
    ambiguous: set[str] = set()
    by_name = {role.name: role for role in roles}
    for role in roles:
        for form in _role_forms(role):
            if form in role_by_form and role_by_form[form] != role.name:
                ambiguous.add(form)
            role_by_form.setdefault(form, role.name)
    for form in ambiguous:
        role_by_form.pop(form, None)

    resolved: dict[str, VoiceCardDraft] = {}
    for card in output.cards:
        canonical = role_by_form.get(normalize(card.name.strip()))
        if canonical is not None and canonical in by_name:
            resolved.setdefault(canonical, card)

    missing = [role.name for role in roles if role.name not in resolved]
    if missing:
        names = "、".join(missing[:8])
        raise VoiceCardGenerationError(
            f"模型未返回以下角色的完整声音卡：{names}",
            code="incomplete_output",
            retryable=True,
        )
    return resolved


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _card_data(role: VoiceRole, card: VoiceCardDraft, model_name: str) -> dict[str, Any]:
    profile_data = role.profile.get("data") if role.profile else None
    profile = profile_data if isinstance(profile_data, dict) else {}
    english_name = profile.get("translation")
    emotional = {
        "anger": _clean_text(card.emotional_range.anger),
        "mockery": _clean_text(card.emotional_range.mockery),
        "tenderness": _clean_text(card.emotional_range.tenderness),
        "fear": _clean_text(card.emotional_range.fear),
    }
    examples = []
    for example in card.rewrite_examples[:_MAX_REWRITE_EXAMPLES]:
        neutral = _clean_text(example.neutral_line)
        in_voice = _clean_text(example.in_voice_line)
        if neutral and in_voice:
            examples.append({"neutral_line": neutral, "in_voice_line": in_voice})
    speaking_style = _clean_text(card.speaking_style)
    if not speaking_style:
        raise VoiceCardGenerationError(
            f"角色 {role.name} 的声音卡缺少 speaking_style",
            code="incomplete_output",
            retryable=True,
        )
    data: dict[str, Any] = {
        "speaking_style": speaking_style,
        "emotional_range": emotional,
        "address_habits": _clean_text(card.address_habits),
        "language_taboos": [
            cleaned
            for value in card.language_taboos[:_MAX_TABOOS]
            if (cleaned := _clean_text(value))
        ],
        "rewrite_examples": examples,
        "sample_count": len(role.samples),
        "prompt_version": VOICE_CARD_PROMPT_VERSION,
        "generated_model": model_name,
    }
    if isinstance(english_name, str) and english_name.strip():
        data["english_name"] = english_name.strip()
    return data


def _replace_voice_cards(
    db: Session,
    project_id: str,
    cards: list[tuple[VoiceRole, dict[str, Any]]],
) -> None:
    old_ids = list(
        db.scalars(
            select(KnowledgeItem.id).where(
                KnowledgeItem.project_id == project_id,
                KnowledgeItem.item_type == VOICE_CARD_ITEM_TYPE,
            )
        )
    )
    try:
        if old_ids:
            db.execute(
                delete(KnowledgeAlias).where(KnowledgeAlias.knowledge_id.in_(old_ids))
            )
            db.execute(
                delete(KnowledgeItem).where(
                    KnowledgeItem.project_id == project_id,
                    KnowledgeItem.item_type == VOICE_CARD_ITEM_TYPE,
                )
            )
        for role, data in cards:
            item = KnowledgeItem(
                project_id=project_id,
                item_type=VOICE_CARD_ITEM_TYPE,
                canonical_key=role.name,
                data_json=data,
                status="approved",
                source=VOICE_CARD_SOURCE,
                version=1,
            )
            db.add(item)
            db.flush()
            aliases = sorted(
                alias
                for alias in role.aliases
                if alias.strip() and alias.strip() != role.name
            )
            for alias in aliases:
                db.add(
                    KnowledgeAlias(
                        knowledge_id=item.id,
                        alias=alias,
                        alias_type="speaker_form",
                        status="approved",
                    )
                )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise VoiceCardGenerationError(
            "声音卡写入失败，请重试",
            code="storage_error",
            retryable=True,
        ) from exc
    invalidate_project_knowledge(project_id)


def generate_voice_cards(
    db: Session,
    project_id: str,
    *,
    task_id: int | None = None,
    chat: TranslationChat | None = None,
    model_name: str | None = None,
    config_source: str | None = None,
    check_running: Callable[[], None] | None = None,
) -> VoiceCardGenerationResult:
    """生成全部角色的声音卡。check_running 用于管线内取消检查（抛出 _TaskCanceled 类异常即中断）。"""
    try:
        materials = collect_voice_materials(db, project_id)
    except SQLAlchemyError as exc:
        db.rollback()
        raise VoiceCardGenerationError(
            "读取角色材料失败，请重试",
            code="storage_error",
            retryable=True,
        ) from exc
    if not materials.roles:
        raise VoiceCardGenerationError(
            "没有可用于生成声音卡的角色或台词",
            code="no_material",
            retryable=False,
        )

    if chat is None:
        try:
            config, resolved_model, resolved_source = _resolve_generation_endpoint(
                db, project_id, task_id
            )
        except ConfigurationError as exc:
            raise VoiceCardGenerationError(
                str(exc), code="configuration", retryable=False
            ) from exc
        except SQLAlchemyError as exc:
            db.rollback()
            raise VoiceCardGenerationError(
                "读取模型配置失败，请重试",
                code="storage_error",
                retryable=True,
            ) from exc
        chat = TranslationChat(config)
        model = resolved_model
        source = resolved_source
    else:
        model = model_name or ""
        source = config_source or "injected"
    if not model.strip():
        raise VoiceCardGenerationError(
            "模型配置不完整：请先在设置中填写模型名",
            code="configuration",
            retryable=False,
        )

    resolved_cards: dict[str, VoiceCardDraft] = {}
    batch_count = 0
    total_batches = (len(materials.roles) + _BATCH_SIZE - 1) // _BATCH_SIZE
    for start in range(0, len(materials.roles), _BATCH_SIZE):
        if check_running is not None:
            check_running()
        if task_id is not None:
            # 心跳：长批生成期间每批刷新 updated_at，前端据此判定任务活跃
            try:
                db.execute(
                    update(Task).where(Task.id == task_id).values(updated_at=func.now())
                )
                db.commit()
            except Exception:
                db.rollback()
                logger.warning("任务 %s 声音卡批间心跳刷新失败", task_id, exc_info=True)
        batch = materials.roles[start : start + _BATCH_SIZE]
        batch_no = start // _BATCH_SIZE + 1
        try:
            output = chat_json_validate(
                chat,
                model,
                VOICE_CARD_SYSTEM,
                render_voice_card_input(materials, batch),
                VoiceCardsOutput,
                "disabled",
                None,
                _VOICE_CARD_MAX_TOKENS,
                "voice_cards",
            )
            resolved_cards.update(_resolve_output_roles(output, batch))
        except VoiceCardGenerationError as exc:
            # 前 N-1 批结果不落库（全有或全无），失败信息带批次进度便于重试决策
            raise VoiceCardGenerationError(
                f"第 {batch_no}/{total_batches} 批生成失败：{exc.message}",
                code=exc.code,
                retryable=exc.retryable,
            ) from exc
        except TranslationLLMError as exc:
            raise VoiceCardGenerationError(
                f"第 {batch_no}/{total_batches} 批生成失败：{exc.message}",
                code=exc.code,
                retryable=exc.retryable,
            ) from exc
        except ConfigurationError as exc:
            raise VoiceCardGenerationError(
                str(exc), code="configuration", retryable=False
            ) from exc
        batch_count += 1

    cards = [
        (role, _card_data(role, resolved_cards[role.name], model))
        for role in materials.roles
    ]
    _replace_voice_cards(db, project_id, cards)
    return VoiceCardGenerationResult(
        character_count=len(materials.roles),
        card_count=len(cards),
        batch_count=batch_count,
        model_name=model,
        config_source=source,
    )


def list_voice_cards(db: Session, project_id: str) -> list[dict[str, Any]]:
    items = db.scalars(
        select(KnowledgeItem)
        .where(
            KnowledgeItem.project_id == project_id,
            KnowledgeItem.item_type == VOICE_CARD_ITEM_TYPE,
        )
        .order_by(KnowledgeItem.canonical_key, KnowledgeItem.id)
    ).all()
    if not items:
        return []
    aliases: dict[str, list[str]] = defaultdict(list)
    rows = db.execute(
        select(KnowledgeAlias.knowledge_id, KnowledgeAlias.alias).where(
            KnowledgeAlias.knowledge_id.in_([item.id for item in items])
        )
    ).all()
    for knowledge_id, alias in rows:
        if isinstance(alias, str) and alias:
            aliases[knowledge_id].append(alias)
    return [
        {
            "id": item.id,
            "speaker": item.canonical_key,
            "item_type": item.item_type,
            "data": item.data_json if isinstance(item.data_json, dict) else {},
            "status": item.status,
            "source": item.source,
            "version": int(item.version or 0),
            "aliases": sorted(aliases[item.id]),
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }
        for item in items
    ]

"""窗口上下文构建（从 mangatrans context_builder.rs 逐行移植）。

原则：不把整本知识库塞进 Prompt。角色、术语、规则/关系、章节剧情都按当前
窗口原句、说话人、别名和称呼做相关性筛选；只组装本窗口需要的内容。

当前最小闭环的调用方把 scene_card / storyline / character_states / story_facts
传为 None 或空列表，对应数据源尚未接入；这些分支完整保留，后续接入数据时
不需要改动本模块。语义 QA 的 build_qa_reference 属于后续阶段，不在本文件。
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from apps.translation.translation.term_match import (
    build_term_records,
    normalize,
    select_source_matches,
)
from apps.translation.translation.token_budget import estimate_tokens

DEFAULT_BUDGET = 6000
PROJECT_BIBLE_DYNAMIC_RESERVE = 1200
PROFILE_FIELDS: tuple[str, ...] = (
    "translation",
    "personality",
    "speech_style",
    "forms_of_address",
    "role",
    "relationships",
    "emotional_range",
    "notes",
)

# 参照实现每次生成声音卡都会重新编译；预编译只省开销，不改变匹配语义。
_CUE_RE = re.compile(r"[（(]([^）)]{1,48})[）)]")

_STYLE_FIELDS: tuple[str, ...] = (
    "dialogue_register",
    "action_description_style",
    "capitalization_rules",
    "cultural_strategy",
)


@dataclass
class ContextResult:
    prompt_text: str
    report: dict[str, Any]
    snapshot: dict[str, Any]
    total_tokens: int


def stable_json(payload: Any) -> str:
    # serde_json 默认使用紧凑分隔符 + BTreeMap 键序；Python 必须显式指定
    # separators 与 sort_keys，否则空格和插入顺序会让稳定前缀逐字节漂移。
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        # 对齐参照的 unwrap_or_else("{}")：不可序列化时退化为空对象
        return "{}"


def json_block_value(title: str, payload: Any) -> str:
    return f"\n\n[{title}]\n{stable_json(payload)}\n"


def dedupe_sorted(values: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = value.strip() if isinstance(value, str) else ""
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    out.sort(key=lambda item: (item.lower(), item))
    return out


def is_empty_value(value: Any) -> bool:
    """空字符串/空数组/null 视为无内容；空对象与 0/False 不算（对齐参照）。"""
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    return value is None


def sha256_short(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def item_json_str(item: Any, key: str) -> str:
    value = item.get(key) if isinstance(item, dict) else None
    return value if isinstance(value, str) else ""


def data_of(item: Any) -> dict[str, Any]:
    value = item.get("data") if isinstance(item, dict) else None
    return value if isinstance(value, dict) else {}


def aliases_of(item: Any) -> list[str]:
    return [value for value in _array_of(item, "aliases") if isinstance(value, str)]


def _array_of(item: Any, key: str) -> list[Any]:
    value = item.get(key) if isinstance(item, dict) else None
    return value if isinstance(value, list) else []


def build_project_bible(
    knowledge: list[dict[str, Any]],
    style_guide: dict[str, Any] | None,
    lean: bool,
) -> str:
    """构建逐窗稳定的项目前缀：人物固定名、精确术语与风格基线。

    只放不随窗口变化的项目事实；剧情卡、人物关系、状态、carry-over 和原文
    仍留在动态部分，这样 Provider 的前缀缓存可以跨窗口复用，同时不会提前
    泄露后续剧情或秘密。
    """
    # 签名与参照对齐；当前实现不区分 lean。
    _ = lean
    lines: list[str] = [
        "[PROJECT BIBLE — STABLE CANONICAL REFERENCE]",
        "Use these forms only when the source refers to the same entity. "
        "Do not inject an unrelated name or term into a line where it does not appear.",
    ]

    sorted_knowledge = sorted(
        knowledge,
        key=lambda item: (
            item_json_str(item, "canonical_key").lower(),
            item_json_str(item, "id"),
        ),
    )

    characters: list[str] = []
    for item in sorted_knowledge:
        if item_json_str(item, "item_type") != "character":
            continue
        canonical = item_json_str(item, "canonical_key").strip()
        if not canonical:
            continue
        data = data_of(item)
        english = item_json_str(data, "translation").strip()
        aliases = dedupe_sorted(_array_of(item, "aliases"))
        forms = dedupe_sorted(_array_of(data, "forms_of_address"))
        if not english and not aliases and not forms:
            continue
        line = f"- {canonical} => {english or canonical}"
        if aliases:
            line += f" | aliases: {', '.join(aliases)}"
        if forms:
            line += f" | address: {', '.join(forms)}"
        characters.append(line)
    if characters:
        lines.append("[CHARACTER NAMES]")
        lines.extend(characters)

    # build_term_records 已应用泛词、称谓和地点合并规则；稳定前缀只收录
    # 真正需要逐字统一的 exact 术语。
    records = build_term_records(sorted_knowledge)
    exact_records = [
        record
        for record in records
        if record.policy == "exact" and record.en and record.merged_into is None
    ]
    exact_records.sort(key=lambda record: (record.canonical.lower(), record.canonical))
    glossary: list[str] = []
    for record in exact_records:
        line = f"- {record.canonical} => {record.en}"
        if record.kind:
            line += f" | kind: {record.kind}"
        glossary.append(line)
    if glossary:
        lines.append("[EXACT GLOSSARY]")
        lines.extend(glossary)

    if isinstance(style_guide, dict):
        # 项目前缀只放跨窗口稳定、短小且真正需要每窗遵守的风格字段
        style_payload: dict[str, Any] = {}
        for key in _STYLE_FIELDS:
            value = style_guide.get(key)
            if value is not None:
                style_payload[key] = value
        if style_payload:
            lines.append("[STYLE GUIDE]")
            lines.append(stable_json(style_payload))

    return "\n".join(lines)


def item_names(item: Any) -> list[str]:
    data = data_of(item)
    names = [item_json_str(item, "canonical_key")]
    names.extend(aliases_of(item))
    names.extend(value for value in _array_of(data, "forms_of_address") if isinstance(value, str))
    return [name.strip() for name in names if name.strip()]


def item_blob(item: Any) -> str:
    data = data_of(item)
    return f"{' '.join(item_names(item))} {stable_json(data)}"


def profile_view(item: Any) -> dict[str, Any]:
    data = data_of(item)
    view: dict[str, Any] = {"name": item_json_str(item, "canonical_key")}
    for key in PROFILE_FIELDS:
        if key in data and not is_empty_value(data[key]):
            view[key] = data[key]
    return view


def obj_map(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def build_context(
    segments: list[dict[str, Any]],
    scene_card: dict[str, Any] | None,
    knowledge: list[dict[str, Any]],
    style_guide: dict[str, Any] | None,
    carry_over: dict[str, Any] | None,
    storyline: dict[str, Any] | None,
    character_states: list[dict[str, Any]] | None,
    story_facts: list[dict[str, Any]] | None,
    project_bible: str,
    adjacent_prev: str,
    adjacent_next: str,
    budget: int,
    reserved_tokens: int,
    lean: bool,
    draft_only: bool,
) -> ContextResult:
    """组装窗口上下文；reserved_tokens 用于 Polish 预留 Draft 块预算。"""
    blocks: list[str] = []
    report: dict[str, Any] = {
        "matched_characters": [],
        "matched_voice_cards": [],
        "matched_terms": [],
        "matched_rules": [],
        "unmatched_characters": [],
        "filtered_future_knowledge": [],
        "filtered_storyline_items": [],
        "character_states": 0,
        "story_facts": 0,
        "trimmed": [],
        "quality": "complete",
        "reserved_tokens": max(reserved_tokens, 0),
        "lean": lean,
        "draft_only": draft_only,
        "project_bible_tokens": 0,
    }

    snapshot: dict[str, Any] = {
        "knowledge_ids": [],
        "scene_card_id": None,
        "carry_over_hash": None,
        "context_mode": "lean" if lean else "full",
        "draft_only": draft_only,
        "character_state_ids": [],
        "story_fact_ids": [],
        "project_bible_hash": None,
    }

    source_text = "".join(
        f"[{item_json_str(segment, 'segment_id')}] {item_json_str(segment, 'source_text')}"
        for segment in segments
    )
    source_block = (
        "SOURCE SEGMENTS (translate only these, one translation per segment_id):\n"
        + source_text.rstrip("\n")
    )
    if project_bible:
        blocks.append(project_bible)
        report["project_bible_tokens"] = estimate_tokens(project_bible)
        snapshot["project_bible_hash"] = sha256_short(project_bible)

    # 窗口相关性：原句 + 说话人。后续所有知识块都以此为筛选依据。
    window_speakers: set[str] = set()
    window_speaker_forms: set[str] = set()
    for segment in segments:
        speaker = item_json_str(segment, "speaker_name").strip()
        if speaker:
            window_speakers.add(speaker)
            window_speaker_forms.add(normalize(speaker))
            window_speaker_forms.update(
                normalize(part)
                for part in speaker.replace("/", "、").split("、")
                if part.strip()
            )
    window_text = "".join(item_json_str(segment, "source_text") for segment in segments)

    def mentioned(item: dict[str, Any]) -> bool:
        if item_json_str(item, "item_type") == "voice":
            return any(normalize(name) in window_speaker_forms for name in item_names(item))
        key = item_json_str(item, "canonical_key")
        if key and key in window_text:
            return True
        for name in item_names(item)[1:]:
            if name and name in window_text:
                return True
        return key in window_speakers

    chars = [
        item
        for item in knowledge
        if item_json_str(item, "item_type") == "character" and mentioned(item)
    ]
    voice_cards = sorted(
        (
            item
            for item in knowledge
            if item_json_str(item, "item_type") == "voice" and mentioned(item)
        ),
        key=lambda item: (
            item_json_str(item, "canonical_key").casefold(),
            item_json_str(item, "id"),
        ),
    )
    term_records = build_term_records(knowledge)
    term_matches = select_source_matches(term_records, window_text)
    matched_term_ids = {match.record_id for match in term_matches}
    terms = [
        item
        for item in knowledge
        if item_json_str(item, "item_type") == "term"
        and item_json_str(item, "id") in matched_term_ids
    ]

    # 规则/关系不是全局灌入：必须命中窗口文本，或与本窗口人物/术语有关。
    focus_names: set[str] = set(window_speakers)
    for item in chars + terms:
        focus_names.update(item_names(item))

    def related_rule(item: dict[str, Any]) -> bool:
        if mentioned(item):
            return True
        if lean:
            # 精简模式只保留原文直接提到的规则，避免相关人物牵出整片规则库
            return False
        blob = item_blob(item)
        return any(name and name in blob for name in focus_names)

    rules = [
        item
        for item in knowledge
        if item_json_str(item, "item_type") in ("rule", "relation") and related_rule(item)
    ]

    if style_guide is not None:
        version = style_guide.get("_version") if isinstance(style_guide, dict) else None
        snapshot["style_guide"] = (
            version if isinstance(version, int) and not isinstance(version, bool) else 1
        )

    if isinstance(style_guide, dict) and not project_bible and not draft_only:
        style_payload: Any = style_guide
        if lean:
            style_payload = {}
            for key in _STYLE_FIELDS:
                value = style_guide.get(key)
                if value is not None:
                    style_payload[key] = value
        if isinstance(style_payload, dict) and style_payload:
            title = "STYLE GUIDE (frozen, lean)" if lean else "STYLE GUIDE (frozen)"
            blocks.append(json_block_value(title, style_payload))

    if scene_card is not None:
        card_body = obj_map(scene_card)
        card_body.pop("id", None)
        blocks.append(json_block_value("SCENE CONTEXT CARD", card_body))
        snapshot["scene_card_id"] = scene_card.get("id")
        spoiler = scene_card.get("spoiler_guard")
        if spoiler is not None:
            blocks.append(
                "[SPOILER GUARD — MUST NOT use or reveal these facts in translation]\n"
                + stable_json(spoiler)
            )

    if storyline is not None:

        def story_related(text: Any) -> bool:
            # 非字符串事件按 serde_json 的紧凑 JSON 文本参与包含判断
            raw = text if isinstance(text, str) else stable_json(text)
            return any(name and name in raw for name in focus_names)

        summary = item_json_str(storyline, "summary")
        key_events = (
            []
            if lean
            else [value for value in _array_of(storyline, "key_events") if story_related(value)]
        )
        # 前情依赖和伏笔是当前章节连续性的硬约束，即使句中没有人名也必须保留
        prior_deps = list(_array_of(storyline, "prior_deps"))
        foreshadowing = [] if lean else list(_array_of(storyline, "foreshadowing"))
        states = obj_map(storyline.get("character_states"))
        visible_states = {
            name: state
            for name, state in states.items()
            if any(focus and focus in name for focus in focus_names)
        }
        total_events = len(_array_of(storyline, "key_events"))
        skipped = total_events - len(key_events) + len(states) - len(visible_states)
        if skipped > 0:
            report["filtered_storyline_items"].append(skipped)
        story_body = {
            "summary": summary,
            "key_events": key_events,
            "prior_deps": prior_deps,
            "character_states": visible_states,
        }
        has_content = (
            bool(summary)
            or bool(key_events)
            or bool(prior_deps)
            or bool(visible_states)
            or bool(foreshadowing)
        )
        if has_content:
            blocks.append(json_block_value("CHAPTER STORYLINE (current chapter)", story_body))
            if foreshadowing:
                blocks.append(
                    "[FORESHADOWING — MUST NOT reveal these in translation (spoilers)]\n"
                    + stable_json(foreshadowing)
                )
            snapshot["storyline_id"] = storyline.get("id")
            storyline_id = storyline.get("id")
            if isinstance(storyline_id, str) and storyline_id not in snapshot["knowledge_ids"]:
                # 剧情卡编辑/删除要能触发 mark_stale_for_knowledge
                snapshot["knowledge_ids"].append(storyline_id)

    if character_states is not None:
        state_rows: list[dict[str, Any]] = []
        speaker_forms = {normalize(speaker) for speaker in window_speakers if speaker}
        for state in character_states:
            name = item_json_str(state, "name").strip()
            if not name:
                continue
            related = any(
                focus and (focus == name or name in focus or focus in name) for focus in focus_names
            )
            if not related:
                continue
            row: dict[str, Any] = {"name": name}
            for key in (
                "last_chapter",
                "identity",
                "relationship_to_protagonist",
                "faction",
                "emotion",
                "form_of_address",
            ):
                if key in state and state[key] is not None:
                    row[key] = state[key]
            if state.get("known_secrets") is not None:
                row["known_secrets"] = state["known_secrets"]
            name_norm = normalize(name)
            is_speaker = any(
                form and (form in name_norm or name_norm in form) for form in speaker_forms
            )
            if not is_speaker:
                # 非说话人只需身份/关系，避免把旁人的秘密带进台词生成提示
                row.pop("known_secrets", None)
            row = {key: value for key, value in row.items() if not is_empty_value(value)}
            if len(row) > 2:
                state_rows.append(row)
                report["character_states"] += 1
                for state_id in _array_of(state, "ids"):
                    if state_id not in snapshot["character_state_ids"]:
                        snapshot["character_state_ids"].append(state_id)
        if state_rows:
            blocks.append(
                json_block_value(
                    "CHARACTER STATE @ CURRENT CHAPTER (use only this chapter's visible knowledge)",
                    state_rows,
                )
            )

    if story_facts is not None:
        fact_rows: list[dict[str, Any]] = []
        speaker_forms = {normalize(speaker) for speaker in window_speakers if speaker}
        for fact in story_facts:
            if item_json_str(fact, "type") == "foreshadowing":
                continue  # 不让翻译模型提前看到后文伏笔
            text = item_json_str(fact, "text").strip()
            subject = item_json_str(fact, "subject").strip()
            if not text:
                continue
            if item_json_str(fact, "type") == "secret":
                subject_norm = normalize(subject)
                is_speaker = any(
                    form and (form in subject_norm or subject_norm in form)
                    for form in speaker_forms
                )
                if not is_speaker:
                    continue
            related = any(name and (name in text or name == subject) for name in focus_names)
            if not related:
                continue
            fact_rows.append(
                {
                    "chapter": fact.get("chapter"),
                    "type": item_json_str(fact, "type"),
                    "subject": subject,
                    "text": text,
                }
            )
            report["story_facts"] += 1
            fact_id = fact.get("id")
            if isinstance(fact_id, str) and fact_id not in snapshot["story_fact_ids"]:
                snapshot["story_fact_ids"].append(fact_id)
            if len(fact_rows) >= 18:
                break
        if fact_rows:
            blocks.append(
                json_block_value(
                    "ACTIVE STORY FACTS (already established by this chapter; stay consistent)",
                    fact_rows,
                )
            )

    if chars:
        char_rows: list[dict[str, Any]] = []
        for character in chars:
            data = data_of(character)
            role = ""
            for key in ("role_translation", "role", "identity", "occupation"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    role = value
                    break
            char_rows.append(
                {
                    "name": item_json_str(character, "canonical_key"),
                    "aliases": character.get("aliases", []),
                    "translation": data.get("translation", ""),
                    "role": role,
                    "relationships": data.get("relationships", []),
                }
            )
        if not project_bible:
            blocks.append(json_block_value("APPROVED CHARACTERS", char_rows))

        alias_map: list[dict[str, Any]] = []
        for character in chars:
            data = data_of(character)
            translation = data.get("translation")
            if not aliases_of(character) and not (isinstance(translation, str) and translation):
                continue
            formal = (
                translation
                if isinstance(translation, str) and translation
                else item_json_str(character, "canonical_key")
            )
            alias_map.append(
                {
                    "character": item_json_str(character, "canonical_key"),
                    "formal_name": formal,
                    "other_forms": [
                        {
                            "source_form": alias,
                            "note": "按原文使用的称呼翻译，保持同一人物指代一致",
                        }
                        for alias in aliases_of(character)
                        if alias
                    ],
                }
            )
        if alias_map and not lean and not project_bible:
            blocks.append(
                json_block_value(
                    "NAME-FORM MAP (translate each form as used; "
                    "keep the same person referentially consistent)",
                    alias_map,
                )
            )

        profiles: list[dict[str, Any]] = []
        for character in chars:
            data = data_of(character)
            if any(
                key in data and data[key] is not None and not is_empty_value(data[key])
                for key in PROFILE_FIELDS[1:]
            ):
                profiles.append(profile_view(character))
        if profiles and not lean and not draft_only:
            blocks.append(
                json_block_value(
                    "CHARACTER PROFILES (personality & speech style)",
                    profiles,
                )
            )

        # 说话人声音卡：只放窗口内真实说话的人。Draft 只锁事实，不需要表演提示。
        speaker_candidates: dict[str, list[dict[str, Any]]] = {}
        if not draft_only:
            for character in chars:
                forms = [
                    item_json_str(character, "canonical_key"),
                    *aliases_of(character),
                ]
                for raw_form in forms:
                    form = raw_form.strip()
                    if form:
                        speaker_candidates.setdefault(normalize(form), []).append(character)
        speaker_index: dict[str, dict[str, Any]] = {}
        for form, candidates in speaker_candidates.items():
            unique: dict[str, dict[str, Any]] = {}
            for character in candidates:
                key = item_json_str(character, "id") or item_json_str(character, "canonical_key")
                unique[key] = character
            if len(unique) == 1:
                speaker_index[form] = next(iter(unique.values()))
        speaker_rows: list[dict[str, Any]] = []
        if not draft_only:
            for speaker in sorted(window_speakers):
                parts = [
                    part.strip() for part in speaker.replace("/", "、").split("、") if part.strip()
                ]
                matched_chars: list[dict[str, Any]] = []
                for part in parts or [speaker]:
                    character = speaker_index.get(normalize(part))
                    if character is not None and character not in matched_chars:
                        matched_chars.append(character)
                for character in matched_chars:
                    data = data_of(character)
                    cues: list[str] = []
                    speaker_forms = {normalize(item_json_str(character, "canonical_key"))}
                    speaker_forms.update(normalize(alias) for alias in aliases_of(character))
                    for segment in segments:
                        if normalize(item_json_str(segment, "speaker_name")) not in speaker_forms:
                            continue
                        for match in _CUE_RE.finditer(item_json_str(segment, "source_text")):
                            cue = match.group(1).strip()
                            if cue and cue not in cues:
                                cues.append(cue)
                        if len(cues) >= 3:
                            break
                    translation = data.get("translation")
                    en_name = (
                        translation
                        if isinstance(translation, str) and translation
                        else item_json_str(character, "canonical_key")
                    )
                    row: dict[str, Any] = {
                        "speaker": item_json_str(character, "canonical_key"),
                        "en_name": en_name,
                    }
                    if lean:
                        if "speech_style" in data:
                            row["speech_style"] = data["speech_style"]
                    else:
                        for key in ("personality", "speech_style", "emotional_range"):
                            if key in data:
                                row[key] = data[key]
                    row["local_emotional_cues"] = cues
                    has_voice = any(
                        key in row and not is_empty_value(row[key])
                        for key in (
                            "personality",
                            "speech_style",
                            "emotional_range",
                            "local_emotional_cues",
                        )
                    )
                    if has_voice:
                        speaker_rows.append(row)
        if speaker_rows and not draft_only:
            blocks.append(
                json_block_value(
                    "SPEAKER VOICE & LOCAL PERFORMANCE (highest priority for dialogue)",
                    speaker_rows,
                )
            )

        report["matched_characters"] = [
            item_json_str(character, "canonical_key") for character in chars
        ]
        for character in chars:
            character_id = item_json_str(character, "id")
            if character_id not in snapshot["knowledge_ids"]:
                snapshot["knowledge_ids"].append(character_id)

    voice_rows: list[dict[str, Any]] = []
    if voice_cards and not draft_only:
        for voice_card in voice_cards:
            data = data_of(voice_card)
            card_payload: dict[str, Any] = {}
            keys = ("speaking_style",) if lean else (
                "speaking_style",
                "emotional_range",
                "address_habits",
                "language_taboos",
                "rewrite_examples",
            )
            for key in keys:
                value = data.get(key)
                if value is not None and not is_empty_value(value):
                    card_payload[key] = value
            if not card_payload:
                continue
            speaker_forms = {
                normalize(name)
                for name in item_names(voice_card)
                if name.strip()
            }
            cues: list[str] = []
            for segment in segments:
                raw_speaker = item_json_str(segment, "speaker_name")
                segment_forms = {normalize(raw_speaker)} if raw_speaker else set()
                segment_forms.update(
                    normalize(part)
                    for part in raw_speaker.replace("/", "、").split("、")
                    if part.strip()
                )
                if not speaker_forms.intersection(segment_forms):
                    continue
                for match in _CUE_RE.finditer(item_json_str(segment, "source_text")):
                    cue = match.group(1).strip()
                    if cue and cue not in cues:
                        cues.append(cue)
                if len(cues) >= 3:
                    break
            english_name = data.get("english_name")
            voice_rows.append(
                {
                    "speaker": item_json_str(voice_card, "canonical_key"),
                    "en_name": (
                        english_name
                        if isinstance(english_name, str) and english_name
                        else item_json_str(voice_card, "canonical_key")
                    ),
                    "voice_card": card_payload,
                    "local_emotional_cues": cues,
                }
            )
        if voice_rows:
            blocks.append(
                json_block_value(
                    "SPEAKER VOICE CARDS (authoritative when present)",
                    voice_rows,
                )
            )
            report["matched_voice_cards"] = [
                item_json_str(voice_card, "canonical_key")
                for voice_card in voice_cards
            ]
            for voice_card in voice_cards:
                voice_id = item_json_str(voice_card, "id")
                if voice_id not in snapshot["knowledge_ids"]:
                    snapshot["knowledge_ids"].append(voice_id)

    if terms:
        forced_term_ids = {
            match.record_id
            for match in term_matches
            if match.policy == "exact" and match.force and match.en
        }
        term_records_by_id = {record.id: record for record in term_records}
        forced_terms: list[dict[str, Any]] = []
        contextual_terms: list[dict[str, Any]] = []
        for term in terms:
            record = term_records_by_id.get(item_json_str(term, "id"))
            if record is None:
                continue
            row: dict[str, Any] = {
                "term": record.canonical,
                "translation": record.en,
                "variants": record.variants,
            }
            if record.id in forced_term_ids:
                forced_terms.append(row)
            else:
                row["note"] = (
                    "context-sensitive name form/common noun; translate the form used "
                    "in the source naturally, do not force the canonical wording"
                )
                contextual_terms.append(row)
        if forced_terms and not project_bible:
            blocks.append(
                json_block_value("FORCED TERMS (proper names / titles only)", forced_terms)
            )
        if contextual_terms and not lean:
            blocks.append(
                json_block_value(
                    "CONTEXTUAL TERMS (preferred vocabulary, not mandatory)",
                    contextual_terms,
                )
            )
        report["matched_terms"] = [item_json_str(term, "canonical_key") for term in terms]
        for term in terms:
            term_id = item_json_str(term, "id")
            if term_id not in snapshot["knowledge_ids"]:
                snapshot["knowledge_ids"].append(term_id)

    if rules:
        rule_rows = [
            {
                "item": item_json_str(rule, "canonical_key"),
                "data": rule.get("data", {}),
            }
            for rule in rules
        ]
        blocks.append(json_block_value("RELEVANT RULES / RELATIONS", rule_rows))
        report["matched_rules"] = [item_json_str(rule, "canonical_key") for rule in rules]
        for rule in rules:
            rule_id = item_json_str(rule, "id")
            if rule_id not in snapshot["knowledge_ids"]:
                snapshot["knowledge_ids"].append(rule_id)

    if carry_over is not None:
        blocks.append(json_block_value("CARRY-OVER STATE (previous window)", carry_over))
        snapshot["carry_over_hash"] = sha256_short(stable_json(carry_over))

    optional: list[tuple[str, str]] = []
    if adjacent_next and not lean:
        optional.append(
            (
                "adjacent_next",
                f"[NEXT SOURCE (context only, do not translate)]\n{adjacent_next}",
            )
        )
    if adjacent_prev and not lean:
        # 内容是前窗英文译文而非源文，标 SOURCE 会让模型误判语言方向；
        # 与 NEXT（真源文）的命名区分开
        optional.append(
            (
                "adjacent_prev",
                f"[PREVIOUS WINDOW TRANSLATION (context only, do not translate)]\n{adjacent_prev}",
            )
        )

    # 原文和稳定项目前缀是不可裁剪的硬成本；稳定前缀放最前面，
    # 才能让 Provider 跨窗口命中前缀缓存。
    source_tokens = estimate_tokens(source_block)
    bible_tokens = report["project_bible_tokens"]
    protected_tokens = source_tokens + bible_tokens
    total = sum(estimate_tokens(block) for block in blocks) + source_tokens
    effective_budget = max(
        protected_tokens,
        budget + min(bible_tokens, PROJECT_BIBLE_DYNAMIC_RESERVE) - max(reserved_tokens, 0),
    )
    report["effective_budget"] = effective_budget
    for name, text in optional:
        tokens = estimate_tokens(text)
        if total + tokens <= effective_budget:
            blocks.append(text)
            total += tokens
        else:
            report["trimmed"].append(name)

    # 原文最后放入：动态内容越靠后，前面可复用的项目/章节前缀就越长。
    blocks.append(source_block)

    # 真正执行上下文总预算。当前原文永远保留；超预算时按低优先级逐块裁剪。
    trim_order: tuple[tuple[str, str], ...] = (
        ("ACTIVE STORY FACTS", "story_facts"),
        ("RELEVANT RULES", "rules"),
        ("CONTEXTUAL TERMS", "contextual_terms"),
        ("CHARACTER PROFILES", "character_profiles"),
        ("APPROVED CHARACTERS", "approved_characters"),
        ("NAME-FORM MAP", "name_form_map"),
        ("STYLE GUIDE", "style_guide"),
        ("CHAPTER STORYLINE", "storyline"),
        ("FORESHADOWING", "foreshadowing"),
        ("SPEAKER VOICE", "speaker_voice"),
        ("CHARACTER STATE", "character_states"),
        ("CARRY-OVER STATE", "carry_over"),
    )
    while total > effective_budget:
        removed = False
        for prefix, label in trim_order:
            for index in range(len(blocks) - 1, -1, -1):
                block = blocks[index]
                if block.startswith(("SOURCE SEGMENTS", "[PROJECT BIBLE")):
                    continue
                if f"[{prefix}" in block:
                    total -= estimate_tokens(block)
                    blocks.pop(index)
                    report["trimmed"].append(label)
                    removed = True
                    break
            if removed:
                break
        if not removed:
            break

    prompt_text = "\n\n".join(block.rstrip("\n") for block in blocks if block.strip())
    return ContextResult(
        prompt_text=prompt_text,
        report=report,
        snapshot=snapshot,
        total_tokens=total,
    )

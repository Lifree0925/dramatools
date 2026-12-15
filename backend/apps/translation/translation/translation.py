"""翻译窗口的纯函数与输出结构（从 mangatrans translation.rs 移植）。

本模块只保留不依赖 provider/DB 的部分：输出模型、预算估算、提示词片段、
确定性归一化与结构校验。Draft/Polish/Repair 的模型调用在 P2.3d 接入。
"""

import hashlib
import json
import re
from typing import Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from apps.translation.translation.llm_adapter import TranslationChat, TranslationLLMError
from apps.translation.translation.prompts import (
    DRAFT_SYSTEM,
    POLISH_SYSTEM,
    append_thinking_standard,
)
from apps.translation.translation.term_match import (
    expected_speakers_with_vo_tolerance,
    normalize,
)

# serde 默认忽略未知字段；Pydantic 默认也是 ignore，显式写出避免后续配置漂移。
_BASE_CONFIG = ConfigDict(extra="ignore")


class TranslationEntryModel(BaseModel):
    model_config = _BASE_CONFIG

    segment_id: str
    target_text: str
    notes: list[str] = []
    ambiguity: list[str] = []


class CarryOverModel(BaseModel):
    model_config = _BASE_CONFIG

    forms_of_address: list[str] = []
    ongoing_state: str = ""
    open_threads: list[str] = []
    active_expressions: list[str] = []


class DraftOutputModel(BaseModel):
    model_config = _BASE_CONFIG

    window_id: str
    translations: list[TranslationEntryModel]
    carry_over: CarryOverModel | None = None


class PolishOutputModel(BaseModel):
    model_config = _BASE_CONFIG

    window_id: str
    translations: list[TranslationEntryModel]
    carry_over: CarryOverModel = Field(default_factory=CarryOverModel)


class RepairOutputModel(BaseModel):
    model_config = _BASE_CONFIG

    window_id: str
    translations: list[TranslationEntryModel]


SCENE_NO_RE = re.compile(r"^\s*(\d+)\s*[-–]\s*(\d+)")
DIALOGUE_SRC_RE = re.compile(r"^\s*([^（(：:]+?)\s*(?:[（(][^）)]*[）)])?\s*[:：]\s*(.+)$")
DIALOGUE_TARGET_RE = re.compile(
    r"^\s*(?:\*\*|__)?\s*([A-Za-z][A-Za-z0-9 .'’&/+_#-]*?)\s*(?:\s*\([^)]*\))*\s*"
    r"(?:\*\*|__)?\s*(?::|：|—|–|\s-\s)\s*(.+)$"
)
FRONT_MATTER_MARKERS = ("故事大纲", "人物小传", "Story Outline", "Character Bios")

_OS_MARK_RE = re.compile(r"[（(]\s*O\.?\s*S\.?\s*[）)]", re.IGNORECASE)
_ACTION_STRIP_RE = re.compile(r"^\s*[△\[]\s*")
_ACTION_MARK_RE = re.compile(r"^\s*△\s*")
_META_RE = re.compile(r"^\s*(?:人物列表|人物|角色|编剧|作者|类型|集数)\s*[：:]")


def _compact_json(value: object) -> str:
    # serde_json 默认 Map 为 BTreeMap（键排序）且不转义中文；sort_keys 保证哈希逐字节一致。
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _debug_list(items: list[str]) -> str:
    # Rust {:?} 对 Vec<String> 输出双引号列表，用 JSON 渲染保证错误文案与参照一致。
    return json.dumps(items, ensure_ascii=False)


def estimate_window_output_tokens(source_chars: int) -> int:
    """按源文本字符数估算译文输出 token：中文→英文约 1.6x + JSON/carry 冗余 1200。"""
    return max(2048, min(60000, int(source_chars * 1.6) + 1200))


def should_think_for_window(source_chars: int) -> bool:
    """润色思考模式只用于输出预算可控的窗口；阈值跟随窗口上限放大。"""
    return source_chars <= 6000


def draft_prompt_block(draft: list[TranslationEntryModel]) -> str:
    """Polish 只消费 Draft 的事实文本，去掉 notes/ambiguity 压缩上下文。"""
    compact = [
        {"segment_id": entry.segment_id, "target_text": entry.target_text}
        for entry in draft
        if entry.segment_id
    ]
    return f"\n\n[FAITHFUL DRAFT]\n{_compact_json(compact)}"


def localize_screenplay_marks(text: str) -> str:
    """确定性本地化画外音标记，避免同一稿里 OS / voice-over 混用。"""
    out = _OS_MARK_RE.sub("(voice-over)", text)
    return out.replace("（画外音）", "(voice-over)").replace("(画外音)", "(voice-over)")


def _lines(text: str) -> list[str]:
    rows = (row.strip() for row in text.strip().split("\n"))
    return [row for row in rows if row]


def _str_field(seg: dict, key: str) -> str:
    value = seg.get(key)
    return value if isinstance(value, str) else ""


def _is_front_matter_text(text: str) -> bool:
    """仅豁免剧本前置元数据（片名/大纲/人物小传）的行数硬校验。"""
    return len(_lines(text)) > 8 and any(marker in text for marker in FRONT_MATTER_MARKERS)


def restore_scene_number(seg: dict, target_text: str) -> str:
    """模型把「1-2 场景标题」写成 INT. 时，确定性地补回场次号。"""
    if seg.get("segment_type") != "heading":
        return target_text
    src_lines = _lines(_str_field(seg, "source_text"))
    if not src_lines:
        return target_text
    match = SCENE_NO_RE.search(src_lines[0])
    if match is None:
        return target_text
    wanted = f"{match.group(1)}-{match.group(2)}"
    if SCENE_NO_RE.search(target_text):
        return target_text
    if not target_text.strip():
        return target_text
    return f"{wanted} {target_text.lstrip()}"


def split_action_target(src_text: str, target_text: str) -> str:
    """把模型合并的多行动作/音效译文按原文行数拆回，保留全部文字。"""
    src_lines = _lines(src_text)
    tgt_lines = _lines(target_text)
    if len(src_lines) < 2 or len(tgt_lines) >= len(src_lines):
        return target_text
    if not all(line.startswith(("△", "【")) for line in src_lines):
        return target_text
    body = " ".join(
        _ACTION_STRIP_RE.sub("", line).strip().strip("[] ") for line in tgt_lines
    ).strip()
    if not body:
        return target_text
    parts = [part.strip() for part in re.split(r"(?<=[.!?…])\s+", body) if part.strip()]
    if len(parts) < len(src_lines):
        return target_text
    if len(parts) > len(src_lines):
        # 多出的句子并入最后一行，保证行数与原段一致
        tail = " ".join(parts[len(src_lines) - 1 :])
        parts = parts[: len(src_lines) - 1]
        parts.append(tail)
    rendered = [
        f"△ {part}" if source_line.startswith("△") else f"[{part.strip('[] ')}]"
        for source_line, part in zip(src_lines, parts, strict=False)
    ]
    return "\n".join(rendered)


def align_action_markers(src_text: str, target_text: str) -> str:
    """按原文逐行对齐 △ 动作标记。

    模型偶尔给无标记旁白补 △，或漏掉原文已有的 △；锚点校验按数量比对，
    这类格式偏差会让整窗反复失败。行数不一致时交给结构校验，不做猜测。
    """
    src_lines = _lines(src_text)
    tgt_lines = _lines(target_text)
    if not src_lines or len(src_lines) != len(tgt_lines):
        return target_text
    rendered: list[str] = []
    for src_line, tgt_line in zip(src_lines, tgt_lines, strict=False):
        src_marked = src_line.startswith("△")
        tgt_marked = tgt_line.startswith("△")
        if src_marked and not tgt_marked:
            rendered.append(f"△ {tgt_line}")
        elif tgt_marked and not src_marked:
            rendered.append(_ACTION_MARK_RE.sub("", tgt_line).strip())
        else:
            rendered.append(tgt_line)
    return "\n".join(rendered)


def normalize_translation_entries(
    segments: list[dict], entries: list[TranslationEntryModel]
) -> list[TranslationEntryModel]:
    """进入结构校验前修正可恢复偏差。

    丢弃不存在/重复的 ID；条数一致时按顺序重映射（模型常臆造一个 ID）；
    再补回场景号、拆回多行动作行、对齐 △ 动作标记。
    """
    expected: list[str] = []
    for seg in segments:
        sid = seg.get("segment_id")
        if isinstance(sid, str) and sid:
            expected.append(sid)
    if not expected or not entries:
        return [entry.model_copy(deep=True) for entry in entries]

    expected_set = set(expected)
    by_id: dict[str, TranslationEntryModel] = {}
    unknown = 0
    for entry in entries:
        if entry.segment_id not in expected_set:
            unknown += 1
            continue
        by_id.setdefault(entry.segment_id, entry.model_copy(deep=True))

    canonical = by_id
    if len(entries) == len(expected) and (len(by_id) != len(expected) or unknown > 0):
        canonical = {}
        for seg, entry in zip(segments, entries, strict=False):
            sid = seg.get("segment_id")
            if not isinstance(sid, str):
                continue
            remapped = entry.model_copy(deep=True)
            remapped.segment_id = sid
            canonical[sid] = remapped

    out: list[TranslationEntryModel] = []
    for seg in segments:
        sid = seg.get("segment_id")
        if not isinstance(sid, str):
            continue
        entry = canonical.get(sid)
        if entry is None:
            continue
        fixed = entry.model_copy(deep=True)
        fixed.target_text = restore_scene_number(seg, fixed.target_text)
        fixed.target_text = split_action_target(_str_field(seg, "source_text"), fixed.target_text)
        fixed.target_text = align_action_markers(_str_field(seg, "source_text"), fixed.target_text)
        fixed.segment_id = sid
        out.append(fixed)
    return out


def _truncate_chars(text: str, limit: int) -> str:
    return text[:limit]


def _has_wrong_known_speaker(
    target_role: str,
    expected: set[str],
    speaker_map: dict[str, str] | None,
) -> bool:
    """只在译文明确用了另一个已知角色名时判错，避免把意译称呼误判为错位。"""
    if speaker_map is None or not expected:
        return False
    role = normalize(target_role)
    expected_norm = {normalize(name) for name in expected if name}
    known_norm = {normalize(name) for name in speaker_map.values() if name}
    # 命中任一期望名即通过；组合说话人（A/B）译文只标一个也接受
    if any(name and name in role for name in expected_norm):
        return False
    matched_known = {name for name in known_norm if name and name in role}
    return bool(matched_known)


def _anchor_errors(
    src: dict,
    tgt_lines: list[str],
    speaker_map: dict[str, str] | None,
) -> list[str]:
    """校验跨语言仍必须保持的结构锚点：说话人、场次号、舞台标记。"""
    errors: list[str] = []
    sid = _str_field(src, "segment_id")
    src_lines = _lines(_str_field(src, "source_text"))
    if not src_lines:
        return errors
    segment_type = _str_field(src, "segment_type")

    if segment_type == "heading":
        match = SCENE_NO_RE.search(src_lines[0])
        if match is not None:
            scene_no = f"{match.group(1)}-{match.group(2)}"
            target_match = SCENE_NO_RE.search(tgt_lines[0]) if tgt_lines else None
            if target_match is None:
                errors.append(f"场景号丢失: {sid} source={scene_no}")
            else:
                target_no = f"{target_match.group(1)}-{target_match.group(2)}"
                if target_no != scene_no:
                    errors.append(
                        f"场景号错位: {sid} source={scene_no} "
                        f"target={_truncate_chars(tgt_lines[0], 40)}"
                    )

    if segment_type == "dialogue":
        src_speaker = _str_field(src, "speaker_name").strip()
        # VO/OS 变体（DrakeVO）的译文标签允许省略 (V.O.)，基础名也视为命中
        expected = (
            expected_speakers_with_vo_tolerance(src_speaker, speaker_map)
            if speaker_map is not None
            else set()
        )
        for idx, src_line in enumerate(src_lines):
            if DIALOGUE_SRC_RE.search(src_line) is None:
                continue
            if idx >= len(tgt_lines):
                break
            target_match = DIALOGUE_TARGET_RE.search(tgt_lines[idx])
            if target_match is None:
                errors.append(f"对白缺少角色标签: {sid} 第{idx + 1}行")
            elif expected and _has_wrong_known_speaker(
                target_match.group(1), expected, speaker_map
            ):
                source_label = src_speaker or target_match.group(1)
                errors.append(
                    f"说话人错位: {sid} 原文={source_label} "
                    f"预期={_debug_list(sorted(expected))} 译文={target_match.group(1).strip()}"
                )

    src_tri = sum(1 for line in src_lines if line.startswith("△"))
    tgt_tri = sum(1 for line in tgt_lines if line.startswith("△"))
    if src_tri != tgt_tri:
        errors.append(f"动作标记数量不一致: {sid} 原文△{src_tri} / 译文△{tgt_tri}")
    src_bracket = sum(1 for line in src_lines if line.startswith("【"))
    tgt_bracket = sum(1 for line in tgt_lines if line.startswith(("【", "[")))
    if src_bracket != tgt_bracket:
        errors.append(f"音效/方括号标记数量不一致: {sid} 原文{src_bracket} / 译文{tgt_bracket}")
    return errors


def validate_window(
    segments: list[dict],
    translations: list[TranslationEntryModel],
    speaker_map: dict[str, str] | None = None,
) -> list[str]:
    """校验 segment 完整性与跨语言锚点（说话人/场次/标记），不做语义判断。"""
    errors: list[str] = []
    expect: list[str] = []
    for seg in segments:
        sid = seg.get("segment_id")
        if isinstance(sid, str):
            expect.append(sid)
    got = [entry.segment_id for entry in translations]
    if sorted(got) != sorted(expect):
        expect_set = set(expect)
        got_set = set(got)
        missing = sorted(expect_set - got_set)[:5]
        extra = sorted(got_set - expect_set)[:5]
        dup: list[str] = []
        for idx, sid in enumerate(got):
            if sid in got[:idx] and sid not in dup:
                dup.append(sid)
        if missing:
            errors.append(f"缺失 segment: {_debug_list(missing)}")
        if extra:
            errors.append(f"多余 segment: {_debug_list(extra)}")
        if dup:
            errors.append(f"重复 segment: {_debug_list(dup[:5])}")

    # 输出数组顺序不参与结构校验：落库严格按 segment_id 映射
    for entry in translations:
        if not entry.target_text.strip():
            errors.append(f"空译文: {entry.segment_id}")

    # 窗口内重复译文校验：只在「原文确实不同且不是人物表/标题」时判错
    for sid in sorted(duplicate_segment_ids(translations, segments)):
        errors.append(f"重复译文: {sid}")

    # 多行段行数校验：译文缺行会让后续段整体错位
    src_by_id: dict[str, dict] = {}
    for seg in segments:
        sid = seg.get("segment_id")
        if isinstance(sid, str):
            src_by_id[sid] = seg
    for entry in translations:
        src = src_by_id.get(entry.segment_id)
        if src is None:
            continue
        source_text = _str_field(src, "source_text")
        # 已有英文标题可压缩成一行；标题后续会确定性回写
        if src.get("line_count_optional") is True or _is_front_matter_text(source_text):
            continue
        src_lines = _lines(source_text)
        tgt_lines = _lines(entry.target_text)
        if len(src_lines) > 1 and len(tgt_lines) < len(src_lines):
            errors.append(
                f"段内缺行: {entry.segment_id} 原文 {len(src_lines)} 行 / "
                f"译文 {len(tgt_lines)} 行"
            )
        errors.extend(_anchor_errors(src, tgt_lines, speaker_map))
    return errors


def _is_heading_or_meta(src: dict | None) -> bool:
    if src is None:
        return False
    return src.get("segment_type") == "heading" or (
        _META_RE.search(_str_field(src, "source_text")) is not None
    )


def duplicate_segment_ids(
    translations: list[TranslationEntryModel], segments: list[dict]
) -> set[str]:
    """返回疑似错位的重复译文段 id：只有原文内容不同且非人物表/标题才判串段。"""
    src_by_id: dict[str, dict] = {}
    for seg in segments:
        sid = seg.get("segment_id")
        if isinstance(sid, str):
            src_by_id[sid] = seg
    seen: dict[str, str] = {}
    dup: set[str] = set()
    for entry in translations:
        text = entry.target_text.strip()
        sid = entry.segment_id
        if len(text) <= 40:
            continue
        other_id = seen.get(text)
        if other_id is None:
            seen[text] = sid
            continue
        src_a = src_by_id.get(sid)
        src_b = src_by_id.get(other_id)
        text_a = _str_field(src_a, "source_text").strip() if src_a is not None else ""
        text_b = _str_field(src_b, "source_text").strip() if src_b is not None else ""
        if normalize(text_a) == normalize(text_b):
            continue
        if _is_heading_or_meta(src_a) or _is_heading_or_meta(src_b):
            continue
        dup.add(sid)
        dup.add(other_id)
    dup.discard("")
    return dup


def locate_problem_segments(
    segments: list[dict],
    translations: list[TranslationEntryModel],
    speaker_map: dict[str, str] | None = None,
) -> set[str]:
    """整窗校验失败后定位问题段：缺失 / 空译文 / 段内缺行 / 重复译文 / 锚点错位。"""
    bad: set[str] = set()
    got = {entry.segment_id for entry in translations}
    for seg in segments:
        sid = seg.get("segment_id")
        if not isinstance(sid, str):
            continue
        if sid not in got:
            bad.add(sid)
            continue
        one = [entry.model_copy() for entry in translations if entry.segment_id == sid]
        single = {
            "segment_id": sid,
            "segment_type": seg.get("segment_type", ""),
            "speaker_name": seg.get("speaker_name"),
            "source_text": seg.get("source_text", ""),
            "line_count_optional": seg.get("line_count_optional", False),
        }
        if validate_window([single], one, speaker_map):
            bad.add(sid)
    bad |= duplicate_segment_ids(translations, segments)
    return bad


def request_hash_of(
    segments: list[dict],
    snapshot: object,
    model: str,
    prompt_version: str,
) -> str:
    """请求指纹：segment 列表 + 快照 + 模型 + prompt 版本。"""
    segment_ids: list[str] = []
    for seg in segments:
        sid = seg.get("segment_id")
        if isinstance(sid, str):
            segment_ids.append(sid)
    payload = {
        "segments": segment_ids,
        "snapshot": snapshot,
        "model": model,
        "prompt_version": prompt_version,
    }
    return hashlib.sha256(_compact_json(payload).encode("utf-8")).hexdigest()


# ---------- Provider 调用（P2.3d） ----------


class _PromptContext(Protocol):
    """只依赖 prompt_text 属性：与 context_builder 解耦，测试可传简易对象。"""

    prompt_text: str


class _RetranslateOutput(BaseModel):
    model_config = _BASE_CONFIG

    target_text: str


def _truncated_error(exc: TranslationLLMError) -> TranslationLLMError:
    # 参照文案带 usage 供排障；LLMClient 只返回解析后的模型，这里拿不到 usage
    return TranslationLLMError(
        f"模型输出被截断（finish_reason=length）：{exc}", False, "output_truncated"
    )


def _prepare_messages(
    system: str,
    user: str,
    thinking: str | None,
    messages: list[dict] | None,
) -> list[dict]:
    """构造首轮消息：有预置会话时把标准块追加到首个 system 消息。"""
    if messages is None:
        return [
            {"role": "system", "content": append_thinking_standard(system, thinking)},
            {"role": "user", "content": user},
        ]
    prepared = [dict(message) for message in messages]
    if prepared and prepared[0].get("role") == "system":
        content = prepared[0].get("content")
        prepared[0]["content"] = append_thinking_standard(
            content if isinstance(content, str) else "", thinking
        )
    return prepared


def handle_length_retry[T: BaseModel](
    provider: TranslationChat,
    model: str,
    messages: list[dict],
    schema: type[T],
    temperature: float,
    thinking: str | None,
    max_tokens: int | None,
    stage: str,
    timeout: float | None = None,
) -> T | None:
    """截断恢复：思考模式下思维链与译文共享 completion 预算。

    关思考后把预算提升给译文；历史做法把预算砍到 4096 导致反复截断。
    thinking 显式为 disabled 时说明本就没有思考可关，不再做无意义重发。
    """
    # thinking 为 disabled/None 时也重发一次：DeepSeek 系模型默认隐式推理，
    # 显式下发 disabled 才真正关掉推理链，把预算腾给译文。
    try:
        return cast(
            T,
            provider.chat(
                messages,
                schema,
                temperature=temperature,
                thinking="disabled",
                reasoning_effort=None,
                # None 保持默认预算（32768），显式小预算提到至少 16384；
                # 历史做法把预算砍到 4096 导致反复截断
                max_tokens=None if max_tokens is None else max(max_tokens, 16384),
                stage=stage,
                **({"timeout": timeout} if timeout is not None else {}),
            ),
        )
    except TranslationLLMError as exc:
        if exc.code in ("output_truncated", "context_length"):
            return None
        raise


def chat_json[T: BaseModel](
    provider: TranslationChat,
    model: str,
    system: str,
    user: str,
    schema: type[T],
    thinking: str | None,
    reasoning_effort: str | None,
    max_tokens: int | None,
    stage: str,
    messages: list[dict] | None = None,
    temperature: float = 0.0,
    timeout: float | None = None,
) -> T:
    """调用并解析 JSON；输出格式瑕疵时重试一次（带修复提示）。

    timeout 为 None 时走客户端默认（300s，窗口翻译）；预生成等短任务
    显式传更短超时，避免一次调用 ×重试把任务拖到分钟级。
    """
    prepared = _prepare_messages(system, user, thinking, messages)
    try:
        return cast(
            T,
            provider.chat(
                prepared,
                schema,
                temperature=temperature,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
                max_tokens=max_tokens,
                stage=stage,
                **({"timeout": timeout} if timeout is not None else {}),
            ),
        )
    except TranslationLLMError as exc:
        if exc.code == "output_truncated":
            fixed = handle_length_retry(
                provider, model, prepared, schema, temperature, thinking, max_tokens, stage, timeout
            )
            if fixed is not None:
                return fixed
            raise _truncated_error(exc) from exc
        # schema 不符不在这里重试：结构修复由 chat_json_validate 统一负责
        if exc.code != "bad_json":
            raise

    # JSON 本身非法时照参照追加一次修复提示；0.2 低温度降低再次漂移概率
    retry_messages = [dict(message) for message in prepared]
    retry_messages.append(
        {
            "role": "user",
            "content": (
                "Your previous reply was not valid JSON. "
                "Reply again with ONLY the required JSON, no extra text."
            ),
        }
    )
    try:
        return cast(
            T,
            provider.chat(
                retry_messages,
                schema,
                temperature=0.2,
                thinking=thinking,
                reasoning_effort=reasoning_effort,
                max_tokens=max_tokens,
                stage=stage,
                **({"timeout": timeout} if timeout is not None else {}),
            ),
        )
    except TranslationLLMError as exc:
        if exc.code == "output_truncated":
            fixed = handle_length_retry(
                provider, model, retry_messages, schema, 0.2, thinking, max_tokens, stage, timeout
            )
            if fixed is not None:
                return fixed
            raise _truncated_error(exc) from exc
        if exc.code == "bad_json":
            raise TranslationLLMError(
                f"模型输出 JSON 解析失败：{exc}", False, "bad_json"
            ) from exc
        raise


def chat_json_validate[T: BaseModel](
    provider: TranslationChat,
    model: str,
    system: str,
    user: str,
    schema: type[T],
    thinking: str | None,
    reasoning_effort: str | None,
    max_tokens: int | None,
    stage: str,
    messages: list[dict] | None = None,
) -> T:
    """调用 + 解析 + 校验；校验失败带修复提示重试一次（思考模式输出易带瑕疵）。"""
    base_messages = list(messages) if messages is not None else None
    try:
        return chat_json(
            provider,
            model,
            system,
            user,
            schema,
            thinking,
            reasoning_effort,
            max_tokens,
            stage,
            messages,
            0.3,
        )
    except TranslationLLMError as exc:
        if exc.code != "schema_validation":
            raise

    fix_text = (
        "[FIX] Your last reply had schema errors (missing fields or wrong types). "
        "Return ONLY the complete JSON matching the required schema. "
        "No reasoning, no commentary."
    )
    if base_messages is None:
        retry_user = f"{user}\n\n{fix_text}"
        retry_messages = None
    else:
        retry_user = user
        retry_messages = [dict(message) for message in base_messages]
        retry_messages.append({"role": "user", "content": fix_text})
    try:
        return chat_json(
            provider,
            model,
            system,
            retry_user,
            schema,
            thinking,
            reasoning_effort,
            max_tokens,
            stage,
            retry_messages,
            0.3,
        )
    except TranslationLLMError as exc:
        if exc.code != "schema_validation":
            raise

    # 兜底：思考模式输出持续不合格时退到非思考再试一次，保证窗口完成
    if thinking == "enabled":
        try:
            return chat_json(
                provider,
                model,
                system,
                retry_user,
                schema,
                "disabled",
                None,
                max_tokens,
                stage,
                retry_messages,
                0.3,
            )
        except TranslationLLMError as exc:
            if exc.code != "schema_validation":
                raise
            raise TranslationLLMError(
                f"模型输出结构校验失败：{exc}", False, "schema_validation"
            ) from exc
    raise TranslationLLMError(
        "模型输出不符合要求的 JSON 结构", False, "schema_validation"
    )


def translate_window_draft(
    provider: TranslationChat,
    model: str,
    window_id: str,
    context: _PromptContext,
    source_chars: int,
    segments: list[dict] | None,
    task_id: str | None = None,
    window_key: str | None = None,
) -> tuple[list[TranslationEntryModel], CarryOverModel | None]:
    """Draft 阶段：只锁事实，不依赖 carry-over，可安全并发；顺带输出 carry-over。

    conversation 缓存需要 provider.supports_conversation_cache（参照恒为 False），
    本项目最小闭环先不启用；task_id/window_key 预留给后续会话缓存接线。
    """
    draft: DraftOutputModel = chat_json_validate(
        provider,
        model,
        DRAFT_SYSTEM,
        context.prompt_text,
        DraftOutputModel,
        "disabled",
        None,
        min(estimate_window_output_tokens(source_chars), 8192),
        "draft",
        None,
    )
    entries = draft.translations
    if segments is not None:
        entries = normalize_translation_entries(segments, entries)
    return entries, draft.carry_over


def retranslate_incomplete(
    provider: TranslationChat,
    model: str,
    seg: dict,
) -> str | None:
    """漏译段单独重译：只译这一段，明确要求译完整个原文。"""
    user = (
        "Translate the ENTIRE source segment below into English. "
        "A previous attempt stopped early and missed the second half — "
        "you MUST translate every sentence to the end.\n\n"
        f"[{_str_field(seg, 'segment_id')}] {_str_field(seg, 'source_text')}"
    )
    source_len = len(_str_field(seg, "source_text"))
    try:
        data = chat_json(
            provider,
            model,
            DRAFT_SYSTEM,
            user,
            _RetranslateOutput,
            "disabled",
            None,
            None,
            "retranslate",
            None,
            0.3,
        )
    except TranslationLLMError:
        return None
    text = data.target_text.strip()
    # 仍显著短于原文说明这次也没译完，保留原稿而不是落一个更差的半句
    if len(text) >= int(source_len * 0.6):
        return text
    return None


def translate_window_polish(
    provider: TranslationChat,
    model: str,
    window_id: str,
    context: _PromptContext,
    draft: list[TranslationEntryModel],
    carry_over: CarryOverModel | None,
    segments: list[dict] | None,
    force_no_thinking: bool,
    task_id: str | None = None,
    window_key: str | None = None,
) -> tuple[list[TranslationEntryModel], CarryOverModel]:
    """Polish 阶段：情境自然化 + carry-over 生成；单窗口内串行。"""
    # draft 从库读回是 uuid 标识；呈现给模型前换成窗口内序号，
    # 与源段/校验口径一致，模型只需复述短序号。
    if segments:
        seq_by_uuid = {
            seg.get("segment_uuid"): seg.get("segment_id")
            for seg in segments
            if isinstance(seg.get("segment_uuid"), str)
            and isinstance(seg.get("segment_id"), str)
        }
        if seq_by_uuid:
            draft = [
                (
                    entry.model_copy(
                        update={"segment_id": seq_by_uuid[entry.segment_id]}
                    )
                    if entry.segment_id in seq_by_uuid
                    else entry
                )
                for entry in draft
            ]
    draft_block = draft_prompt_block(draft)
    src_chars = 0
    if segments is not None:
        src_chars = sum(len(_str_field(seg, "source_text")) for seg in segments)
    use_thinking = should_think_for_window(src_chars) and not force_no_thinking
    # conversation 缓存同样延后；Polish 当前用 context + draft 重建完整输入
    polish: PolishOutputModel = chat_json_validate(
        provider,
        model,
        POLISH_SYSTEM,
        f"{context.prompt_text}{draft_block}",
        PolishOutputModel,
        "enabled" if use_thinking else "disabled",
        "low" if use_thinking else None,
        None if use_thinking else min(estimate_window_output_tokens(src_chars), 8192),
        "polish",
        None,
    )
    polish_list = polish.translations
    if segments is not None:
        polish_list = normalize_translation_entries(segments, polish_list)
    seg_by_id: dict[str, dict] = {}
    if segments is not None:
        for seg in segments:
            sid = seg.get("segment_id")
            if isinstance(sid, str):
                seg_by_id[sid] = seg
    for entry in polish_list:
        text = localize_screenplay_marks(entry.target_text)
        seg = seg_by_id.get(entry.segment_id)
        if seg is not None and seg.get("segment_type") == "heading":
            src_text = _str_field(seg, "source_text").rstrip()
            # 章节/场景标题不是句子：模型常自作主张加句号，统一去掉
            if (
                src_text
                and not src_text.endswith(("。", "！", "？", "!", "?", "."))
                and text.endswith(".")
            ):
                text = text[:-1].rstrip()
        entry.target_text = text
    # 完整性复查：译文显著短于原文的段判定为漏译（截断），单段重译一次
    src_by_id: dict[str, dict] = {}
    for item in draft:
        seg = seg_by_id.get(item.segment_id)
        if seg is not None:
            src_by_id[item.segment_id] = seg
    incomplete_ids: list[str] = []
    for entry in polish_list:
        seg = src_by_id.get(entry.segment_id)
        if seg is None:
            continue
        src_len = len(_str_field(seg, "source_text"))
        if src_len > 200 and len(entry.target_text) < int(src_len * 0.6):
            incomplete_ids.append(entry.segment_id)
    for sid in incomplete_ids:
        seg = src_by_id.get(sid)
        if seg is None:
            continue
        fixed = retranslate_incomplete(provider, model, seg)
        if fixed is not None:
            for entry in polish_list:
                if entry.segment_id == sid:
                    entry.target_text = fixed
                    entry.notes.append(
                        "incomplete-prev-replaced-by-single-segment-retranslation"
                    )
                    break
    _ = (window_id, carry_over, task_id, window_key)
    return polish_list, polish.carry_over

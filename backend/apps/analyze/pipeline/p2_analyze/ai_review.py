"""AI 预审审核员：拆解完成与人工终审之间的规则自检、语义审查和定点修复。

规则校验负责机械一致性（引用、统计、partial、清单完整性），模型审查只看
L3/L4 相对 L2 依据的事实问题。预审属于质量增强而不是任务门槛：AI 审查或
修复失败都必须降级为人工复核，不能阻断拆解任务进入终审。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apps.analyze.pipeline.p2_analyze._llm import chat_card
from apps.analyze.pipeline.p2_analyze.analyze import _work_dir, _write_json
from apps.analyze.pipeline.p2_analyze.l34_show import is_partial
from apps.analyze.pipeline.p2_analyze.prompts import (
    SINGLE_EPISODE_NOTE,
    build_l3_messages,
    build_l4_messages,
)
from apps.analyze.pipeline.p2_analyze.repair import repair_card
from apps.analyze.pipeline.p2_analyze.schemas import HOOK_CATEGORIES, ArcCard, ShowCard
from core.config import settings

logger = logging.getLogger(__name__)

# 审核只报告高置信、可定位的问题；条数上限防止小模型把复审写成挑刺清单
_AI_MAX_ISSUES = 12
_AI_REVIEW_TIMEOUT = 600.0
_AI_LAYERS = ("L3", "L4")


class AiIssue(BaseModel):
    """AI 审核发现的单条问题；字段宽松接收，避免一条脏数据毁掉整次审查。"""

    model_config = ConfigDict(extra="ignore")

    layer: Literal["L3", "L4"]
    field: str = ""
    detail: str = Field(min_length=1)
    fix_suggestion: str = ""

    @field_validator("field", "fix_suggestion", mode="before")
    @classmethod
    def _text_or_empty(cls, value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (list, dict)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)


class AiReviewResult(BaseModel):
    """AI 审核结果；模型偶尔仍写 L2 或空详情，过滤后保留其余有效问题。"""

    issues: list[AiIssue] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _drop_uncertain(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        raw = value.get("issues")
        if not isinstance(raw, list):
            return {"issues": []}
        kept: list[dict] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            layer = str(item.get("layer") or "").strip().upper()
            detail_raw = item.get("detail")
            detail = "" if detail_raw is None else str(detail_raw).strip()
            if layer not in _AI_LAYERS or not detail:
                continue
            kept.append({**item, "layer": layer, "detail": detail})
        return {**value, "issues": kept}


def _issue(layer: str, field: str, detail: str, fix: str) -> dict:
    return {"layer": layer, "field": field, "detail": detail, "fix": fix}


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _evidence(card: dict, key: str) -> dict | None:
    block = card.get(key)
    if not isinstance(block, dict):
        return None
    evidence = block.get("evidence")
    return evidence if isinstance(evidence, dict) else None


def _check_scene_refs(
    l2_cards: list[dict],
    l1_cards_by_ep: dict[int, list[dict]] | None,
    issues: list[dict],
) -> None:
    if not isinstance(l1_cards_by_ep, dict):
        return
    for card in l2_cards:
        ep = _as_int(card.get("ep"))
        if ep is None:
            continue
        l1_cards = l1_cards_by_ep.get(ep)
        if not isinstance(l1_cards, list):
            # 取不到该集 L1 卡时无法判断引用真伪，按尽力校验跳过
            continue
        scene_ids = {
            str(item.get("scene_id"))
            for item in l1_cards
            if isinstance(item, dict) and item.get("scene_id")
        }
        if not scene_ids:
            continue
        for beat in card.get("beats") or []:
            if not isinstance(beat, dict):
                continue
            refs = beat.get("scene_refs")
            if not isinstance(refs, list):
                continue
            missing = [str(ref) for ref in refs if str(ref) not in scene_ids]
            if missing:
                issues.append(
                    _issue(
                        "L2",
                        f"EP{ep}.beats[{beat.get('seq')}].scene_refs",
                        f"引用的场景 {'、'.join(missing)} 不在本集 L1 场景卡中",
                        "改为本集真实场景 ID；没有对应场景时删除该引用",
                    )
                )


def _check_frames(
    l2_cards: list[dict],
    frames_by_ep: dict[int, set[str]] | None,
    issues: list[dict],
) -> None:
    if not isinstance(frames_by_ep, dict):
        return
    for card in l2_cards:
        ep = _as_int(card.get("ep"))
        if ep is None:
            continue
        available = frames_by_ep.get(ep)
        # None 表示帧目录缺失/未加载，跳过；空集合是真实空目录，仍要报
        if not isinstance(available, set):
            continue
        for label, key in (
            ("ending_hook.evidence.frames", "ending_hook"),
            ("debt_sugar_net.evidence.frames", "debt_sugar_net"),
        ):
            evidence = _evidence(card, key)
            names = evidence.get("frames") if evidence is not None else None
            if not isinstance(names, list) or not names:
                continue
            missing = [str(name) for name in names if str(name) not in available]
            if missing:
                issues.append(
                    _issue(
                        "L2",
                        f"EP{ep}.{label}",
                        f"引用的帧 {'、'.join(missing)} 不存在于本集工作目录",
                        "只引用输入中真实存在的帧名；无对应帧时清空 frames",
                    )
                )


def _check_hook_stats(show: dict | None, issues: list[dict]) -> None:
    if not isinstance(show, dict):
        return
    raw_distribution = show.get("hook_distribution")
    distribution: dict[str, int] = {}
    if isinstance(raw_distribution, dict):
        for category in HOOK_CATEGORIES:
            distribution[category] = _as_int(raw_distribution.get(category)) or 0

    analysis = show.get("hook_analysis")
    samples = analysis.get("per_episode") if isinstance(analysis, dict) else None
    samples = samples if isinstance(samples, list) else []
    counts = {category: 0 for category in HOOK_CATEGORIES}
    for sample in samples:
        if isinstance(sample, dict):
            category = sample.get("category")
            if category in counts:
                counts[category] += 1

    if distribution != counts or sum(distribution.values()) != len(samples):
        issues.append(
            _issue(
                "L4",
                "hook_distribution",
                f"钩子分布合计 {sum(distribution.values())} 与逐集样本 "
                f"{len(samples)} 条不一致；逐集实际分类为 {counts}",
                "按 hook_analysis.per_episode 重新统计六类计数",
            )
        )


def _check_partial(
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
    issues: list[dict],
) -> None:
    multi = len(l2_cards) >= 2
    expected = not multi
    scope = "多集" if multi else "单集"
    for layer, payload in (("L3", arc), ("L4", show)):
        if not isinstance(payload, dict):
            continue
        actual = payload.get("partial")
        if isinstance(actual, bool) and actual == expected:
            continue
        issues.append(
            _issue(
                layer,
                "partial",
                f"{scope}项目（{len(l2_cards)} 张集卡）的 {layer} partial "
                f"必须为 {str(expected).lower()}，当前为 {actual}",
                f"将 partial 置为 {str(expected).lower()}",
            )
        )


def _check_borrow_checklist(show: dict | None, issues: list[dict]) -> None:
    if not isinstance(show, dict):
        return
    items = show.get("borrow_checklist")
    numbers = (
        {_as_int(item.get("q_no")) for item in items if isinstance(item, dict)}
        if isinstance(items, list)
        else set()
    )
    if 9 not in numbers:
        issues.append(
            _issue(
                "L4",
                "borrow_checklist",
                "借鉴清单缺少第 9 问（集末钩子怎么留）",
                "补 q_no=9 的借鉴条目，问题固定为「集末钩子怎么留」并附证据",
            )
        )


def rule_check(
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
    *,
    l1_cards_by_ep: dict[int, list[dict]] | None = None,
    frames_by_ep: dict[int, set[str]] | None = None,
) -> list[dict]:
    """确定性校验，返回可定位的问题列表。

    l1_cards_by_ep / frames_by_ep 属于尽力校验上下文：调用方拿不到对应
    集级产物时传 None，检查直接跳过，而不是把缺失当成错误。
    """

    cards = [card for card in l2_cards or [] if isinstance(card, dict)]
    issues: list[dict] = []
    _check_scene_refs(cards, l1_cards_by_ep, issues)
    _check_frames(cards, frames_by_ep, issues)
    _check_hook_stats(show, issues)
    _check_partial(cards, arc, show, issues)
    _check_borrow_checklist(show, issues)
    return issues


_AI_SYSTEM = f"""你是 DramaTools 拆解报告审核员，在人工终审前找出可定位的事实问题。

## 审核范围
- 只审 L3 弧卡与 L4 全剧卡是否忠实于 L2 集卡依据，不评价文风、篇幅和结构。
- 无依据断言：债务、信息差、反派加码、胜场、引擎或借鉴答案在 L2 中找不到对应集号/时间/事件。
- 明显矛盾：与 L2 的结尾钩子、债/糖、集功能或跨集事实冲突。
- 引用错位：集号、时间、角色键与 L2 不一致。
- 每条问题必须定位到具体字段；推测性、无法定位的问题不要报告。
- 最多报告 {_AI_MAX_ISSUES} 条高置信问题；没有问题时输出空数组。

## 输出格式
只输出一个 JSON 对象：{{"issues":[{{"layer":"L3"或"L4","field":"字段路径","detail":"问题与 L2 依据","fix_suggestion":"修正方向"}}]}}。
不要输出 Markdown、代码块围栏或任何解释文字。"""


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _l2_digest(l2_cards: list[dict]) -> str:
    """只保留节拍摘要行；L2 全文会挤占审核上下文，也容易掩盖真正依据。"""

    lines: list[str] = []
    for card in l2_cards:
        if not isinstance(card, dict):
            continue
        ep = card.get("ep")
        header = [f"EP{ep} 集功能:{card.get('ep_function')}"]
        hook = card.get("ending_hook")
        if isinstance(hook, dict):
            header.append(f"结尾钩子:{hook.get('category')}/{hook.get('strength')}")
        debt = card.get("debt_sugar_net")
        if isinstance(debt, dict):
            header.append(f"债糖:{debt.get('type')}:{debt.get('content')}")
        lines.append(" | ".join(header))
        beats = card.get("beats")
        for beat in beats if isinstance(beats, list) else []:
            if not isinstance(beat, dict):
                continue
            refs = beat.get("scene_refs")
            refs = refs if isinstance(refs, list) else []
            lines.append(
                f"  B{beat.get('seq')} {beat.get('summary')} "
                f"场景:{','.join(str(ref) for ref in refs) or '-'} "
                f"时间:{beat.get('t')}"
            )
    return "\n".join(lines) or "（无 L2 集卡）"


def _review_messages(
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
) -> list[dict]:
    l3_text = _json_text(arc) if isinstance(arc, dict) else "（未产出 L3）"
    l4_text = _json_text(show) if isinstance(show, dict) else "（未产出 L4）"
    user_text = (
        f"L2 集卡摘要（审核依据，逐集节拍）：\n{_l2_digest(l2_cards)}\n\n"
        f"L3 弧卡全文：\n{l3_text}\n\n"
        f"L4 全剧卡全文：\n{l4_text}\n\n"
        "请按系统要求输出审核问题 JSON。"
    )
    return [
        {"role": "system", "content": _AI_SYSTEM},
        {"role": "user", "content": user_text},
    ]


def ai_check(
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
    client,
) -> list[dict]:
    """让模型审查 L3/L4 与 L2 依据的事实一致性；失败由调用方降级处理。"""

    if not isinstance(arc, dict) and not isinstance(show, dict):
        return []
    cards = [card for card in l2_cards or [] if isinstance(card, dict)]
    result = chat_card(
        client,
        _review_messages(cards, arc, show),
        AiReviewResult,
        context="AI 预审",
        timeout=_AI_REVIEW_TIMEOUT,
        thinking=True,
        reasoning_effort="high",
    )
    return [
        {
            "layer": issue.layer,
            "field": issue.field,
            "detail": issue.detail,
            "fix": issue.fix_suggestion,
        }
        for issue in result.issues[:_AI_MAX_ISSUES]
    ]


def _issue_lines(issues: list[dict]) -> str:
    lines: list[str] = []
    for issue in issues:
        field = str(issue.get("field") or "未标注字段")
        detail = str(issue.get("detail") or "")
        suggestion = str(issue.get("fix") or issue.get("fix_suggestion") or "")
        line = f"- {field}：{detail}"
        if suggestion:
            line += f"（修正建议：{suggestion}）"
        lines.append(line)
    return "\n".join(lines)


def _repair_arc(
    issues: list[dict],
    l2_cards: list[dict],
    arc: dict,
    client,
    character_names: dict[int, list[str]] | None,
) -> dict | None:
    partial = len(l2_cards) < 2
    problems = _issue_lines(issues)
    messages = build_l3_messages(
        l2_cards, partial=partial, character_names=character_names
    )
    messages.append(
        {
            "role": "user",
            "content": (
                "AI 预审发现以下问题，请逐条对照 L2 证据修正：\n"
                f"{problems}\n\n"
                "只输出修正后的完整 ArcCard JSON，不要解释。"
            ),
        }
    )
    try:
        card = repair_card(
            client,
            messages,
            ArcCard,
            error=problems,
            raw_output=_json_text(arc),
            context="L3 弧卡预审修复",
        )
    except Exception as exc:  # noqa: BLE001 预审修复失败只降级为人工复核
        logger.warning("L3 弧卡预审修复失败：%s", exc)
        return None
    payload = card.model_dump(mode="json")
    # partial 是数据事实，不能被修复输出改写
    payload["partial"] = partial
    return payload


def _repair_show(
    issues: list[dict],
    l2_cards: list[dict],
    arc: dict | None,
    show: dict,
    client,
    character_names: dict[int, list[str]] | None,
    data_card: dict | None,
    expected_episodes: int | None = None,
) -> dict | None:
    partial = is_partial(l2_cards, expected_episodes)
    problems = _issue_lines(issues)
    arc_cards = [arc] if isinstance(arc, dict) else []
    messages = build_l4_messages(
        arc_cards,
        l2_cards,
        data_card=data_card,
        partial=partial,
        character_names=character_names,
    )
    messages.append(
        {
            "role": "user",
            "content": (
                "AI 预审发现以下问题，请逐条对照 L2 证据修正：\n"
                f"{problems}\n\n"
                "只输出修正后的完整 ShowCard JSON，不要解释。"
            ),
        }
    )
    try:
        card = repair_card(
            client,
            messages,
            ShowCard,
            error=problems,
            raw_output=_json_text(show),
            context="L4 全剧卡预审修复",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("L4 全剧卡预审修复失败：%s", exc)
        return None
    payload = card.model_dump(mode="json")
    payload["partial"] = partial
    if partial:
        payload["hook_distribution_note"] = SINGLE_EPISODE_NOTE
    return payload


def fix_issues(
    issues: list[dict],
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
    client,
    *,
    character_names: dict[int, list[str]] | None = None,
    data_card: dict | None = None,
    expected_episodes: int | None = None,
) -> tuple[dict | None, dict | None, list[dict]]:
    """按层重生成可定点修复的 L3/L4；修不掉的层和 L2 问题原样保留。"""

    cards = [card for card in l2_cards or [] if isinstance(card, dict)]
    l3_issues = [
        issue
        for issue in issues or []
        if isinstance(issue, dict)
        and str(issue.get("layer") or "").strip().upper() == "L3"
    ]
    l4_issues = [
        issue
        for issue in issues or []
        if isinstance(issue, dict)
        and str(issue.get("layer") or "").strip().upper() == "L4"
    ]
    remaining = [
        issue
        for issue in issues or []
        if not (
            isinstance(issue, dict)
            and str(issue.get("layer") or "").strip().upper() in _AI_LAYERS
        )
    ]

    new_arc: dict | None = None
    new_show: dict | None = None
    current_arc = arc

    if l3_issues:
        repaired = (
            _repair_arc(l3_issues, cards, arc, client, character_names)
            if isinstance(arc, dict) and cards
            else None
        )
        if repaired is None:
            remaining.extend(l3_issues)
        else:
            new_arc = current_arc = repaired

    if l4_issues:
        repaired = (
            _repair_show(
                l4_issues,
                cards,
                current_arc,
                show,
                client,
                character_names,
                data_card,
                expected_episodes,
            )
            if isinstance(show, dict) and cards
            else None
        )
        if repaired is None:
            remaining.extend(l4_issues)
        else:
            new_show = repaired

    return new_arc, new_show, remaining


def _issue_key(issue: dict) -> tuple[str, str, str]:
    return (
        str(issue.get("layer") or ""),
        str(issue.get("field") or ""),
        str(issue.get("detail") or ""),
    )


def _dedupe_issues(issues: list[dict]) -> list[dict]:
    seen: set[tuple[str, str, str]] = set()
    result: list[dict] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        key = _issue_key(issue)
        if key in seen:
            continue
        seen.add(key)
        result.append(issue)
    return result


def _review_path(
    project_id: int | None,
    cards_dir: Path | None,
) -> Path | None:
    if cards_dir is not None:
        return Path(cards_dir) / "ai_review.json"
    if project_id is not None:
        return (
            settings.data_dir
            / "work"
            / f"project_{project_id}"
            / "cards"
            / "ai_review.json"
        )
    return None


def _write_review_file(
    result: dict,
    issues: list[dict],
    *,
    project_id: int | None,
    cards_dir: Path | None,
) -> None:
    path = _review_path(project_id, cards_dir)
    if path is None:
        logger.info("AI 预审缺少 project_id/cards_dir，跳过 ai_review.json 落盘")
        return
    payload = {
        "reviewed_at": datetime.now(UTC).isoformat(),
        "repaired": result["repaired"],
        "fixed_count": result["fixed_count"],
        "issue_count": result["issue_count"],
        "ai_skipped": result["ai_skipped"],
        "issues": issues,
        "remaining_issues": result["remaining_issues"],
    }
    _write_json(path, payload)


def pre_review_project(
    l2_cards: list[dict],
    arc: dict | None,
    show: dict | None,
    data_card: dict | None,
    character_names: dict[int, list[str]] | None,
    client,
    *,
    project_id: int | None = None,
    l1_cards_by_ep: dict[int, list[dict]] | None = None,
    frames_by_ep: dict[int, set[str]] | None = None,
    cards_dir: Path | None = None,
    expected_episodes: int | None = None,
) -> dict:
    """规则校验 + AI 审查 → 定点修复 → 落盘 ai_review.json。

    AI 审查失败只记录 warning 并继续规则修复；修复失败的问题保留在
    remaining_issues，由人工终审兜底。
    """

    cards = [card for card in l2_cards or [] if isinstance(card, dict)]
    issues = rule_check(
        cards,
        arc,
        show,
        l1_cards_by_ep=l1_cards_by_ep,
        frames_by_ep=frames_by_ep,
    )

    ai_skipped = False
    if isinstance(arc, dict) or isinstance(show, dict):
        try:
            issues.extend(ai_check(cards, arc, show, client))
        except Exception as exc:  # noqa: BLE001 预审失败不能阻断拆解
            ai_skipped = True
            logger.warning("AI 预审语义审查失败，仅保留规则校验结果：%s", exc)
    issues = _dedupe_issues(issues)

    new_arc, new_show, remaining = fix_issues(
        issues,
        cards,
        arc,
        show,
        client,
        character_names=character_names,
        data_card=data_card,
        expected_episodes=expected_episodes,
    )
    final_arc = new_arc if new_arc is not None else arc
    final_show = new_show if new_show is not None else show
    repaired = new_arc is not None or new_show is not None

    if repaired:
        # 修复输出也要过确定性规则，避免把 partial/统计问题带进终审
        remaining = _dedupe_issues(
            list(remaining)
            + rule_check(
                cards,
                final_arc,
                final_show,
                l1_cards_by_ep=l1_cards_by_ep,
                frames_by_ep=frames_by_ep,
            )
        )

    fixed_count = max(0, len(issues) - len(remaining))
    result = {
        "repaired": repaired,
        "arc": final_arc,
        "show": final_show,
        "remaining_issues": remaining,
        "fixed_count": fixed_count,
        "issue_count": len(issues),
        "ai_skipped": ai_skipped,
    }
    _write_review_file(
        result,
        issues,
        project_id=project_id,
        cards_dir=cards_dir,
    )
    return result


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load_review_inputs(videos) -> dict:
    """从单集工作目录汇总预审输入；缺文件按不可用跳过，不阻断预审。"""

    l2_cards: list[dict] = []
    l1_cards_by_ep: dict[int, list[dict]] = {}
    frames_by_ep: dict[int, set[str]] = {}
    character_names: dict[int, list[str]] = {}

    for index, video in enumerate(videos or [], start=1):
        folder = _work_dir(getattr(video, "id", ""))
        l2 = _read_json(folder / "cards" / "l2.json")
        if not isinstance(l2, dict):
            continue
        ep = _as_int(l2.get("ep"))
        if ep is None or ep < 1:
            ep = _as_int(getattr(video, "ep_no", None)) or index
        l2_cards.append(l2)

        l1_payload = _read_json(folder / "cards" / "l1.json")
        l1_cards = (
            l1_payload.get("cards") if isinstance(l1_payload, dict) else None
        )
        if isinstance(l1_cards, list):
            l1_cards_by_ep[ep] = [
                card for card in l1_cards if isinstance(card, dict)
            ]
            names: list[str] = []
            seen: set[str] = set()
            for card in l1_cards:
                if not isinstance(card, dict):
                    continue
                for raw in card.get("who") or []:
                    name = str(raw).strip()
                    if name and name not in seen:
                        seen.add(name)
                        names.append(name)
            if names:
                character_names[ep] = names

        frames_dir = folder / "frames"
        if frames_dir.is_dir():
            frames_by_ep[ep] = {
                item.name for item in frames_dir.iterdir() if item.is_file()
            }

    l2_cards.sort(key=lambda card: _as_int(card.get("ep")) or 1)
    return {
        "l2_cards": l2_cards,
        "l1_cards_by_ep": l1_cards_by_ep,
        "frames_by_ep": frames_by_ep,
        "character_names": character_names,
    }

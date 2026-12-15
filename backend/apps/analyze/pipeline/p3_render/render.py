"""P3 报告渲染：把 L1–L4 卡片渲染成编剧可读的中文 Markdown。

v3 报告以情绪曲线数据块（dt-chart）开篇，自上而下是定位、结构、反转，以及
人物、冲突升级、信息差、情绪推进、钩子设计与可复用手法；不展示帧文件名、
秒级时间与内部统计口径。渲染前仍按工作流文档第 3 节「无证据不写」兜底：
缺集号/时间戳引用的条目直接跳过，不进入报告。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from jinja2 import Environment

from apps.analyze.pipeline.p2_analyze.schemas import HOOK_CATEGORIES

DEFAULT_TEMPLATE_VERSION = "v3"

CARD_FILENAMES: dict[str, str] = {
    "l1": "l1.json",
    "l2": "l2.json",
    "l3": "l3.json",
    "l4": "l4.json",
}

DEFAULT_REPORT_TEMPLATE = """# 《{{ title }}》拆解报告

```dt-chart
{{ emotion_curve }}
```

## 爆款定位

{% if positioning %}
- **情绪内核**：{{ positioning.emotion_core }}
- **题材外壳**：{{ positioning.genre_shell }}
- **目标观众**：{{ positioning.target_audience }}
{% else %}
拆解更多集数后生成。
{% endif %}

## 全剧结构骨架

{% if structure_rows %}
| 集段 | 阶段 | 做了什么 |
| :--- | :--- | :--- |
{% for row in structure_rows %}
| {{ row.ep_range }} | {{ row.name }} | {{ row.note }} |
{% endfor %}
{% else %}
暂无可归纳的集段结构。
{% endif %}

{% if finale_hook %}
末集强钩：{{ finale_hook }}
{% endif %}

## 反转清单

{% if reversal_rows %}
| 集号 | 节拍 | 反转机制 |
| ---: | :--- | :--- |
{% for row in reversal_rows %}
| EP{{ row.ep }} | {{ row.beat }} | {{ row.mechanism }} |
{% endfor %}
{% else %}
前 {{ episode_count }} 集未出现显式反转。
{% endif %}

## 人物与关系

{% if characters %}
| 角色 | 定位 | 想要什么 | 阻力 | 转变 | 出现集 |
| :--- | :--- | :--- | :--- | :--- | :--- |
{% for row in characters %}
| {{ row.name }} | {{ row.role }} | {{ row.want }} | {{ row.obstacle }} | {{ row.arc }} | {{ row.eps }} |
{% endfor %}
{% else %}
暂无可分析的人物信息。
{% endif %}

## 冲突升级节奏

{% if villain_rows or victory_rows %}
{% if villain_rows %}
| 集号 | 阻力加码 |
| ---: | :--- |
{% for row in villain_rows %}
| EP{{ row.ep }} | {{ row.content }} |
{% endfor %}
{% endif %}

{% if victory_line %}
主角得手节奏：{{ victory_line }}
{% endif %}
{% else %}
暂无可用的冲突升级信息。
{% endif %}

## 悬念与信息差

{% if info_gaps %}
| 集号 | 谁知道什么 | 观众视角 | 产生的效果 |
| ---: | :--- | :--- | :--- |
{% for gap in info_gaps %}
| EP{{ gap.ep }} | {{ gap.who }} | {{ gap.audience }} | {{ gap.effect }} |
{% endfor %}
{% else %}
暂无可用的信息差设计。
{% endif %}

## 情绪推进

{% if debts %}
| 情绪债 | 立债 | 加码 | 预计兑现 |
| :--- | :--- | :--- | :--- |
{% for debt in debts %}
| {{ debt.content }} | {{ debt.established }} | {{ debt.escalations }} | {{ debt.payoff }} |
{% endfor %}
{% endif %}

{% if net_rows %}
| 集号 | 给观众的账 | 事件 |
| ---: | :--- | :--- |
{% for row in net_rows %}
| EP{{ row.ep }} | {{ row.type }} | {{ row.content }} |
{% endfor %}
{% endif %}

{% if not debts and not net_rows %}
暂无可用的情绪推进信息。
{% endif %}

## 钩子设计

{% if engines_line %}
追更引擎：{{ engines_line }}
{% endif %}

{% if hook_analysis_note %}
{{ hook_analysis_note }}
{% endif %}

{% if hook_rows %}
| 集号 | 钩子类型 | 强度 | 集末发生了什么 |
| ---: | :--- | ---: | :--- |
{% for row in hook_rows %}
| EP{{ row.ep }} | {{ row.category }} | {{ row.strength }}/5 | {{ row.beat }} |
{% endfor %}
{% else %}
暂无可用的集末钩子信息。
{% endif %}

## 可借鉴的创作手法

{% if borrow_rows %}
{% for item in borrow_rows %}
{{ item.q_no }}. **{{ item.question }}**：{{ item.answer }}{{ "（" ~ item.ref ~ "）" if item.ref else "" }}
{% endfor %}
{% else %}
暂无可复用的创作手法。
{% endif %}
"""

# 输出目标是 docx 文档而非 HTML，转义会破坏文本内容；此环境不用于渲染网页
_TEMPLATE_ENV = Environment(
    autoescape=False,  # noqa: S701
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def load_cards(cards_dir: Path) -> dict:
    """读取四层卡片文件；缺失或损坏的层直接忽略，由渲染侧降级。"""

    cards: dict = {}
    cards_dir = Path(cards_dir)
    for layer, filename in CARD_FILENAMES.items():
        path = cards_dir / filename
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, (dict, list)):
            cards[layer] = payload
    return cards


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def valid_time_range(value) -> bool:
    """时间引用必须是 [起始秒, 结束秒] 且满足 0 <= 起始 <= 结束。"""

    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return False
    start, end = _as_float(value[0]), _as_float(value[1])
    return start is not None and end is not None and 0 <= start <= end


def valid_evidence(evidence) -> bool:
    """结论条目必须带集号 + 时间戳才允许写入报告。"""

    if not isinstance(evidence, dict):
        return False
    ep = _as_int(evidence.get("ep"))
    return ep is not None and ep >= 1 and valid_time_range(evidence.get("t"))


def _fmt_ref(evidence: dict) -> str:
    """编剧只需要集号定位；秒级时间与帧文件名属于内部证据，不进报告。"""

    return f"EP{_as_int(evidence.get('ep'))}"


def _episode_payloads(cards: dict) -> list[dict]:
    l2 = cards.get("l2")
    if isinstance(l2, dict):
        return [l2]
    if isinstance(l2, list):
        return [item for item in l2 if isinstance(item, dict)]
    return []


def _arc_payloads(cards: dict) -> list[dict]:
    l3 = cards.get("l3")
    if isinstance(l3, dict):
        return [l3]
    if isinstance(l3, list):
        return [item for item in l3 if isinstance(item, dict)]
    return []


def _l4_payload(cards: dict) -> dict:
    l4 = cards.get("l4")
    return l4 if isinstance(l4, dict) else {}


def _emotion_curve(episodes: list[dict]) -> str:
    """生成前端情绪趋势图的数据块。

    旧卡没有 emotion 字段，只能用本集债/糖净值和结尾钩子强度反推，并用
    derived 告诉前端这条曲线不是模型直接标注的。
    """

    ordered = sorted(
        (item for item in episodes if isinstance(item, dict)),
        key=lambda item: _as_int(item.get("ep")) or 1,
    )
    rows: list[dict] = []
    derived_any = False
    for payload in ordered:
        ep = _as_int(payload.get("ep")) or 1
        hook = payload.get("ending_hook")
        hook = hook if isinstance(hook, dict) else {}
        strength = _as_int(hook.get("strength"))
        valid_strength = strength if strength is not None and 1 <= strength <= 5 else None

        emotion = payload.get("emotion")
        if isinstance(emotion, dict) and emotion:
            valence = _as_int(emotion.get("valence"))
            valence = 0 if valence is None else max(-3, min(3, valence))
            intensity = _as_int(emotion.get("intensity"))
            intensity = 3 if intensity is None else max(1, min(5, intensity))
            reason = str(emotion.get("reason") or "").strip()
        else:
            derived_any = True
            net = payload.get("debt_sugar_net")
            net = net if isinstance(net, dict) else {}
            valence = {"debt": -2, "sugar": 2}.get(cast(Any, net.get("type")), 0)
            reason = str(net.get("content") or "").strip()
            intensity = valid_strength or 3

        reversals = _as_int(payload.get("reversal_count"))
        rows.append(
            {
                "ep": ep,
                "valence": valence,
                "intensity": intensity,
                "reason": reason,
                "reversals": max(0, reversals or 0),
                "hook_strength": valid_strength or 0,
                "hook_category": str(hook.get("category") or "").strip(),
                "function": str(payload.get("ep_function") or "").strip(),
            }
        )

    curve = {"version": 1, "derived": derived_any, "eps": rows}
    return json.dumps(curve, ensure_ascii=False, separators=(",", ":"))


def _positioning(l4: dict) -> dict | None:
    """L4 缺定位时返回 None，由模板整体降级为占位提示。"""

    raw = l4.get("positioning")
    if not isinstance(raw, dict):
        return None
    fields = {
        "emotion_core": str(raw.get("emotion_core") or "").strip(),
        "genre_shell": str(raw.get("genre_shell") or "").strip(),
        "target_audience": str(raw.get("target_audience") or "").strip(),
    }
    if not any(fields.values()):
        return None
    fallback = "拆解更多集数后生成"
    return {key: value or fallback for key, value in fields.items()}


def _structure_row(start: int, end: int, name: str) -> dict:
    ep_range = f"EP{start}" if start == end else f"EP{start}-{end}"
    note = "该集段未标注功能" if name == "未标注" else f"该集段承担{name}功能"
    return {"ep_range": ep_range, "name": name, "note": note}


def _structure_from_ep_functions(episodes: list[dict]) -> list[dict]:
    """L4 缺结构时，把逐集 ep_function 聚成连续集段兜底。"""

    ordered = sorted(
        (item for item in episodes if isinstance(item, dict)),
        key=lambda item: _as_int(item.get("ep")) or 1,
    )
    rows: list[dict] = []
    start = end = None
    name = ""
    for payload in ordered:
        ep = _as_int(payload.get("ep")) or 1
        function = str(payload.get("ep_function") or "").strip() or "未标注"
        if start is not None and end is not None and function == name and ep == end + 1:
            end = ep
            continue
        if start is not None:
            # start 与 end 同步赋值，start 非空时 end 必非空
            if end is None:
                end = start
            rows.append(_structure_row(start, end, name))
        start = end = ep
        name = function
    if start is not None:
        if end is None:
            end = start
        rows.append(_structure_row(start, end, name))
    return rows


def _structure_rows(l4: dict, episodes: list[dict]) -> tuple[list[dict], str]:
    structure = l4.get("structure")
    rows: list[dict] = []
    finale_hook = ""
    if isinstance(structure, dict):
        finale_hook = str(structure.get("finale_hook") or "").strip()
        for block in structure.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            ep_range = str(block.get("ep_range") or "").strip()
            name = str(block.get("name") or "").strip()
            note = str(block.get("note") or "").strip()
            if not ep_range and not name:
                continue
            rows.append(
                {
                    "ep_range": ep_range or "—",
                    "name": name or "—",
                    "note": note or "—",
                }
            )
    if not rows:
        rows = _structure_from_ep_functions(episodes)
    return rows, finale_hook


def _reversal_rows(episodes: list[dict]) -> list[dict]:
    """反转清单按 reversal_positions（节拍 seq）映射到 beats[seq-1] 的摘要。"""

    ordered = sorted(
        (item for item in episodes if isinstance(item, dict)),
        key=lambda item: _as_int(item.get("ep")) or 1,
    )
    rows: list[dict] = []
    for payload in ordered:
        ep = _as_int(payload.get("ep")) or 1
        beats = payload.get("beats")
        positions = payload.get("reversal_positions")
        if not isinstance(beats, list) or not isinstance(positions, list):
            continue
        for raw_position in positions:
            position = _as_int(raw_position)
            if position is None or position < 1 or position > len(beats):
                continue
            beat = beats[position - 1]
            if not isinstance(beat, dict):
                continue
            summary = str(beat.get("summary") or "").strip()
            if not summary:
                continue
            rows.append({"ep": ep, "beat": f"B{position}", "mechanism": summary})
    return rows


def _last_beat_summary(payload: dict) -> str:
    """集末钩子落在最后一拍；必须与报告其余条目一样带有效时间引用。"""

    beats = payload.get("beats")
    if not isinstance(beats, list):
        return "—"
    for raw in reversed(beats):
        if isinstance(raw, dict):
            summary = str(raw.get("summary") or "").strip()
            if summary and valid_time_range(raw.get("t")):
                return summary
    return "—"


def _hook_rows(episodes: list[dict]) -> tuple[list[dict], dict[str, int]]:
    rows: list[dict] = []
    counts = {category: 0 for category in HOOK_CATEGORIES}
    for payload in episodes:
        ep = _as_int(payload.get("ep")) or 1
        hook = payload.get("ending_hook")
        if not isinstance(hook, dict):
            continue
        category = hook.get("category")
        strength = _as_int(hook.get("strength"))
        if (
            category not in HOOK_CATEGORIES
            or strength is None
            or not 1 <= strength <= 5
            or not valid_evidence(hook.get("evidence"))
        ):
            continue
        counts[category] += 1
        rows.append(
            {
                "ep": ep,
                "category": category,
                "strength": strength,
                # 集末最后一拍就是钩子落地处，编剧据此判断钩子怎么留
                "beat": _last_beat_summary(payload),
            }
        )
    return rows, counts


def _net_rows(episodes: list[dict]) -> list[dict]:
    rows: list[dict] = []
    labels = {"debt": "虐点（加债）", "sugar": "爽点（发糖）", "neutral": "平缓"}
    for payload in episodes:
        ep = _as_int(payload.get("ep")) or 1
        net = payload.get("debt_sugar_net")
        if not isinstance(net, dict):
            continue
        content = str(net.get("content") or "").strip()
        if net.get("type") not in labels or not content or not valid_evidence(net.get("evidence")):
            continue
        rows.append(
            {
                "ep": ep,
                "type": labels[net["type"]],
                "content": content,
            }
        )
    return rows


def _debts(arc_payloads: list[dict]) -> tuple[list[dict], int]:
    debts: list[dict] = []
    dropped = 0
    for arc in arc_payloads:
        for item in arc.get("debts") or []:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            established = item.get("established_at")
            ep = _as_int(established.get("ep")) if isinstance(established, dict) else None
            t = _as_float(established.get("t")) if isinstance(established, dict) else None
            if not content or ep is None or ep < 1 or t is None or t < 0:
                dropped += 1
                continue

            witnesses = [
                str(name).strip()
                for name in item.get("witnesses") or []
                if str(name).strip()
            ]
            escalations: list[str] = []
            for esc in item.get("escalations") or []:
                if not isinstance(esc, dict):
                    continue
                esc_content = str(esc.get("content") or "").strip()
                esc_ep = _as_int(esc.get("ep"))
                esc_t = _as_float(esc.get("t"))
                if esc_content and esc_ep and esc_ep >= 1 and esc_t is not None and esc_t >= 0:
                    escalations.append(f"EP{esc_ep} {esc_content}")
            payoff = _as_int(item.get("expected_payoff_episode"))
            if payoff is not None and payoff < 1:
                payoff = None
            debts.append(
                {
                    "content": content,
                    "established": f"EP{ep}",
                    "witnesses": "、".join(witnesses) if witnesses else "无公开见证人",
                    "escalations": "；".join(escalations) if escalations else "未加码",
                    "payoff": f"EP{payoff}" if payoff is not None else "未定",
                }
            )
    return debts, dropped


def _info_gaps(arc_payloads: list[dict]) -> list[dict]:
    gaps: list[dict] = []
    for arc in arc_payloads:
        for item in arc.get("info_gaps") or []:
            if not isinstance(item, dict):
                continue
            who = str(item.get("who_knows_what") or "").strip()
            when = item.get("when")
            ep = _as_int(when.get("ep")) if isinstance(when, dict) else None
            t = _as_float(when.get("t")) if isinstance(when, dict) else None
            if not who or ep is None or ep < 1 or t is None or t < 0:
                continue
            audience_more = bool(item.get("audience_knows_more"))
            gaps.append(
                {
                    "ep": ep,
                    "who": who,
                    "audience": "观众先知道" if audience_more else "角色先知道",
                    # 把账本字段翻译成编剧能直接用的效果
                    "effect": (
                        "替角色着急、等着看身份或真相被揭穿"
                        if audience_more
                        else "跟着角色一起猜真相，形成追看悬念"
                    ),
                }
            )
    return gaps


def _villain_rows(arc_payloads: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for arc in arc_payloads:
        for item in arc.get("villain_escalations") or []:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            ep = _as_int(item.get("ep"))
            t = _as_float(item.get("t"))
            if not content or ep is None or ep < 1 or t is None or t < 0:
                continue
            rows.append({"ep": ep, "content": content})
    rows.sort(key=lambda row: row["ep"])
    return rows


def _victory_rows(arc_payloads: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for arc in arc_payloads:
        for item in arc.get("victory_rhythm") or []:
            if not isinstance(item, dict):
                continue
            victory_type = str(item.get("type") or "").strip()
            ep = _as_int(item.get("ep"))
            if victory_type not in ("小胜", "中胜", "大胜") or ep is None or ep < 1:
                continue
            rows.append({"ep": ep, "ep_label": f"EP{ep}", "type": victory_type})
    rows.sort(key=lambda row: row["ep"])
    return rows


def _characters(l4: dict) -> list[dict]:
    rows: list[dict] = []
    for item in l4.get("characters") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        role = str(item.get("role") or "").strip()
        want = str(item.get("want") or "").strip()
        obstacle = str(item.get("obstacle") or "").strip()
        arc = str(item.get("arc") or "").strip()
        eps = [
            ep
            for ep in (_as_int(value) for value in item.get("evidence_eps") or [])
            if ep is not None and ep >= 1
        ]
        if not name or not role or not want or not obstacle or not arc or not eps:
            continue
        rows.append(
            {
                "name": name,
                "role": role,
                "want": want,
                "obstacle": obstacle,
                "arc": arc,
                "eps": "、".join(f"EP{ep}" for ep in sorted(set(eps))),
            }
        )
    return rows


def _engines(l4: dict) -> list[dict]:
    rows: list[dict] = []
    for item in l4.get("engines") or []:
        if not isinstance(item, dict):
            continue
        engine = str(item.get("engine") or "").strip()
        eps = [_as_int(ep) for ep in item.get("evidence_eps") or []]
        eps = [ep for ep in eps if ep is not None and ep >= 1]
        if not engine or not eps:
            continue
        rows.append({"engine": engine, "eps": "、".join(f"EP{ep}" for ep in eps)})
    return rows


def _borrow_rows(l4: dict) -> tuple[list[dict], int]:
    rows: list[dict] = []
    dropped = 0
    for item in l4.get("borrow_checklist") or []:
        if not isinstance(item, dict):
            continue
        q_no = _as_int(item.get("q_no"))
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if q_no is None or not question or not answer:
            dropped += 1
            continue
        if not valid_evidence(item.get("evidence")):
            dropped += 1
            continue
        rows.append(
            {
                "q_no": q_no,
                "question": question,
                "answer": answer,
                "ref": _fmt_ref(item["evidence"]),
            }
        )
    rows.sort(key=lambda row: row["q_no"])
    return rows, dropped



def _render_cards(
    video,
    cards: dict,
    meta: dict,
    partial: bool,
    *,
    template_text: str | None = None,
) -> str:
    """单集/多集共用的渲染核心；video 只需提供 title，项目报告传入 Project。"""

    meta = meta if isinstance(meta, dict) else {}
    cards = cards if isinstance(cards, dict) else {}
    episodes = _episode_payloads(cards)
    arc_payloads = _arc_payloads(cards)
    l4 = _l4_payload(cards)

    emotion_curve = _emotion_curve(episodes)
    positioning = _positioning(l4)
    structure_rows, finale_hook = _structure_rows(l4, episodes)
    reversal_rows = _reversal_rows(episodes)
    hook_rows, _ = _hook_rows(episodes)
    net_rows = _net_rows(episodes)
    debts, _ = _debts(arc_payloads)
    info_gaps = _info_gaps(arc_payloads)
    engines = _engines(l4)
    borrow_rows, _ = _borrow_rows(l4)
    characters = _characters(l4)
    villain_rows = _villain_rows(arc_payloads)
    victory_rows = _victory_rows(arc_payloads)

    analysis = l4.get("hook_analysis")
    hook_analysis_note = ""
    if isinstance(analysis, dict):
        hook_analysis_note = str(analysis.get("intensity_curve_note") or "").strip()

    title = str(getattr(video, "title", "") or meta.get("title") or "").strip() or "未命名视频"
    engines_line = "、".join(f"{row['engine']}（{row['eps']}）" for row in engines)
    victory_line = " → ".join(f"{row['ep_label']} {row['type']}" for row in victory_rows)
    context = {
        "title": title,
        "emotion_curve": emotion_curve,
        "positioning": positioning,
        "structure_rows": structure_rows,
        "finale_hook": finale_hook,
        "reversal_rows": reversal_rows,
        "episode_count": len(episodes),
        "characters": characters,
        "villain_rows": villain_rows,
        "victory_rows": victory_rows,
        "hook_rows": hook_rows,
        "debts": debts,
        "net_rows": net_rows,
        "info_gaps": info_gaps,
        "hook_analysis_note": hook_analysis_note,
        "engines": engines,
        "engines_line": engines_line,
        "victory_line": victory_line,
        "borrow_rows": borrow_rows,
    }
    template = _TEMPLATE_ENV.from_string(template_text or DEFAULT_REPORT_TEMPLATE)
    return template.render(**context)


def render_report(
    video,
    cards: dict,
    meta: dict,
    partial: bool,
    *,
    template_text: str | None = None,
) -> str:
    """渲染单集 report.md；template_text 为空时使用代码内默认模板。"""

    return _render_cards(video, cards, meta, partial, template_text=template_text)


def render_project_report(
    project,
    episodes: list[dict],
    l2_cards: list,
    arc_card,
    show_card,
    meta: dict,
    *,
    template_text: str | None = None,
) -> str:
    """渲染多集项目 report.md：情绪曲线 + 定位/结构/反转 + 项目级 L3/L4 账本。

    复用单集渲染核心：把多张 L2 集卡装进同一 cards 结构，逐集字段用于曲线、
    结构兜底与反转清单，债账本/信息差/引擎/借鉴清单继续由 L3/L4 驱动。
    """

    meta = dict(meta) if isinstance(meta, dict) else {}
    episodes = [item for item in episodes or [] if isinstance(item, dict)]
    payloads = [item for item in l2_cards or [] if isinstance(item, dict)]
    payloads.sort(key=lambda item: _as_int(item.get("ep")) or 1)

    cards: dict = {"l2": payloads}
    if isinstance(arc_card, dict):
        cards["l3"] = arc_card
    if isinstance(show_card, dict):
        cards["l4"] = show_card

    if episodes:
        meta.setdefault("total_episodes", len(episodes))
        sources: list[str] = []
        for episode in episodes:
            for raw_source in episode.get("subtitle_sources") or []:
                source = str(raw_source).strip()
                if source and source not in sources:
                    sources.append(source)
            if episode.get("asr_pending_review"):
                meta.setdefault("asr_pending_review", True)
            if episode.get("l1_observed"):
                meta.setdefault("frame_observed", True)
        if sources:
            meta.setdefault("subtitle_sources", sources)

    if isinstance(show_card, dict) and isinstance(show_card.get("partial"), bool):
        partial = show_card["partial"]
    elif isinstance(arc_card, dict) and isinstance(arc_card.get("partial"), bool):
        partial = arc_card["partial"]
    else:
        partial = True

    return _render_cards(project, cards, meta, partial, template_text=template_text)

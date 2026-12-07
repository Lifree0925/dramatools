"""P3 报告渲染：把 L1–L4 卡片渲染成编剧可读的中文 Markdown。

v2 报告以情绪曲线数据块（dt-chart）开篇，定位、结构、反转均由卡片字段驱动；
渲染前仍按工作流文档第 3 节「无证据不写」做程序化兜底：缺集号/时间戳引用的
结论条目直接跳过，不进入报告。
"""

from __future__ import annotations

import json
from pathlib import Path

from jinja2 import Environment

from app.pipeline.p2_analyze.schemas import HOOK_CATEGORIES

DEFAULT_TEMPLATE_VERSION = "v2"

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
待多集样本补齐。
{% endif %}

**程序化结论**

{% for line in conclusions %}
- {{ line }}
{% endfor %}

## 全剧结构骨架

{% if structure_rows %}
| 集段 | 阶段 | 做了什么 |
| :--- | :--- | :--- |
{% for row in structure_rows %}
| {{ row.ep_range }} | {{ row.name }} | {{ row.note }} |
{% endfor %}
{% else %}
未产出可归纳的集段结构。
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

## 钩子体系

| 钩子分类 | 次数 |
| :--- | ---: |
{% for row in hook_distribution %}
| {{ row.category }} | {{ row.count }} |
{% endfor %}

{% if hook_distribution_note %}
口径说明：{{ hook_distribution_note }}
{% endif %}

{% if hook_rows %}
逐集结尾钩子（仅列带证据条目）：

| 集号 | 分类 | 强度 | 时间引用 |
| ---: | :--- | ---: | :--- |
{% for row in hook_rows %}
| EP{{ row.ep }} | {{ row.category }} | {{ row.strength }}/5 | {{ row.ref }} |
{% endfor %}
{% endif %}

## 情绪债账本

{% if debts %}
| 债务内容 | 立债时间 | 见证人 | 加码 | 预计兑现 |
| :--- | :--- | :--- | :--- | :--- |
{% for debt in debts %}
| {{ debt.content }} | {{ debt.established }} | {{ debt.witnesses }} | {{ debt.escalations }} | {{ debt.payoff }} |
{% endfor %}
{% else %}
未产出带集号与时间戳引用的债务条目。
{% endif %}
{% if dropped_debts %}
（另有 {{ dropped_debts }} 条债务缺立债时间引用，已剔除。）
{% endif %}

{% if net_rows %}
本集债/糖净值：

| 集号 | 类型 | 内容 | 见证 | 时间引用 |
| ---: | :--- | :--- | :--- | :--- |
{% for row in net_rows %}
| EP{{ row.ep }} | {{ row.type }} | {{ row.content }} | {{ row.witness }} | {{ row.ref }} |
{% endfor %}
{% endif %}

## 信息差账本

{% if info_gaps %}
| 谁知道了什么 | 时间 | 观众是否知情更多 |
| :--- | :--- | :--- |
{% for gap in info_gaps %}
| {{ gap.who }} | {{ gap.when }} | {{ gap.audience }} |
{% endfor %}
{% else %}
未产出带时间引用的信息差条目。
{% endif %}

## 追更钩子分析

{{ hook_analysis_note }}

{% if engines %}
引擎识别：

{% for row in engines %}
- {{ row.engine }}（依据：{{ row.eps }}）
{% endfor %}
{% endif %}

## 借鉴清单

{% if borrow_rows %}
{% for item in borrow_rows %}
{{ item.q_no }}. {{ item.question }}
   {{ item.answer }}（引用：{{ item.ref }}）
{% endfor %}
{% else %}
L4 全剧卡未产出带证据的借鉴清单条目。
{% endif %}
{% if dropped_borrow %}
（另有 {{ dropped_borrow }} 条借鉴清单缺证据引用，已剔除。）
{% endif %}

## 质量声明

{% for line in quality_lines %}
- {{ line }}
{% endfor %}
"""

_TEMPLATE_ENV = Environment(
    autoescape=False,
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


def _fmt_range(value) -> str:
    start, end = _as_float(value[0]), _as_float(value[1])
    return f"{start:g}–{end:g}s"


def _fmt_ref(evidence: dict) -> str:
    ep = _as_int(evidence.get("ep"))
    frames = [
        str(name).strip()
        for name in evidence.get("frames") or []
        if str(name).strip()
    ]
    base = f"EP{ep} {_fmt_range(evidence.get('t'))}"
    if frames:
        return f"{base}；帧：{'、'.join(frames)}"
    return f"{base}（时间级）"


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


def _l1_cards(cards: dict) -> list[dict]:
    l1 = cards.get("l1")
    if not isinstance(l1, dict):
        return []
    return [item for item in l1.get("cards") or [] if isinstance(item, dict)]


def _beat_groups(episodes: list[dict]) -> tuple[list[dict], int]:
    groups: list[dict] = []
    dropped = 0
    for payload in episodes:
        ep = _as_int(payload.get("ep")) or 1
        beats: list[dict] = []
        for raw in payload.get("beats") or []:
            if not isinstance(raw, dict):
                continue
            summary = str(raw.get("summary") or "").strip()
            if not summary:
                continue
            if not valid_time_range(raw.get("t")):
                dropped += 1
                continue
            refs = raw.get("scene_refs")
            refs_text = (
                "、".join(str(ref) for ref in refs) if isinstance(refs, list) and refs else "时间级"
            )
            seq = _as_int(raw.get("seq")) or len(beats) + 1
            beats.append(
                {
                    "seq": seq,
                    "range": _fmt_range(raw.get("t")),
                    "summary": summary,
                    "refs": refs_text,
                }
            )
        if beats:
            groups.append({"ep": ep, "beats": beats})
    return groups, dropped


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
            valence = {"debt": -2, "sugar": 2}.get(net.get("type"), 0)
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
    """L4 缺定位时返回 None，由模板整体降级为「待多集样本补齐」。"""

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
    fallback = "待多集样本补齐"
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
        if start is not None and function == name and ep == end + 1:
            end = ep
            continue
        if start is not None:
            rows.append(_structure_row(start, end, name))
        start = end = ep
        name = function
    if start is not None:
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
                "ref": _fmt_ref(hook["evidence"]),
            }
        )
    return rows, counts


def _net_rows(episodes: list[dict]) -> list[dict]:
    rows: list[dict] = []
    labels = {"debt": "加债", "sugar": "发糖", "neutral": "持平"}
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
                "witness": "有公开见证人" if net.get("public_witness") else "无公开见证人",
                "ref": _fmt_ref(net["evidence"]),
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
                    escalations.append(f"EP{esc_ep} {esc_t:g}s {esc_content}")
            payoff = _as_int(item.get("expected_payoff_episode"))
            if payoff is not None and payoff < 1:
                payoff = None
            debts.append(
                {
                    "content": content,
                    "established": f"EP{ep} {t:g}s",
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
            gaps.append(
                {
                    "who": who,
                    "when": f"EP{ep} {t:g}s",
                    "audience": "是" if item.get("audience_knows_more") else "否",
                }
            )
    return gaps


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


def _hook_distribution(l4: dict, derived: dict[str, int]) -> list[dict]:
    raw = l4.get("hook_distribution")
    if isinstance(raw, dict):
        return [
            {
                "category": category,
                "count": max(0, _as_int(raw.get(category)) or 0),
            }
            for category in HOOK_CATEGORIES
        ]
    return [{"category": category, "count": derived.get(category, 0)} for category in HOOK_CATEGORIES]


def _quality_lines(
    *,
    meta: dict,
    partial: bool,
    frame_observed: bool,
    l1_note: str,
    conflict_eps: list[int],
) -> list[str]:
    sources = [
        str(source).strip()
        for source in meta.get("subtitle_sources") or []
        if str(source).strip()
    ]
    if "asr" in sources or meta.get("asr_pending_review"):
        asr_line = (
            "ASR 待核：本次台词证据含 ASR 来源，相关引用需 CC/OCR 或人工复核后"
            "才能作为入库基线。"
        )
    elif sources:
        asr_line = f"台词来源：{'、'.join(sources)}；未使用 ASR 待核证据。"
    elif meta.get("asr_missing"):
        asr_line = "本次 ASR 未产出（未配置或调用失败），报告按无台词证据处理，台词类结论均未写入。"
    else:
        asr_line = "台词来源未标注；凡 ASR 来源一律按「ASR 待核」处理。"

    if frame_observed:
        frame_line = "画面观察：仅收录 L1 场景卡中带帧引用的可见事实，未观察到的画面不写。"
    else:
        reason = f"（原因：{l1_note}）" if l1_note else ""
        frame_line = f"画面未观察：本次未启用 L1 场景卡，报告不含任何画面结论{reason}。"

    if partial:
        sample_line = (
            "样本范围：单集样本（partial=true），钩子分布、弧线与引擎结论仅代表"
            "已拆解单集，需多集样本复核。"
        )
    else:
        sample_line = "样本范围：多集样本（partial=false）。"

    lines = [
        "证据规则：每条叙事结论必须带集号 + 时间戳引用；渲染前已自动剔除缺引用条目。",
        asr_line,
        frame_line,
        sample_line,
    ]
    if conflict_eps:
        eps = "、".join(f"EP{ep}" for ep in dict.fromkeys(conflict_eps))
        lines.append(f"冲突待裁决：{eps} 的官方简介与视频内容存在冲突，未擅自裁决，需人工复核。")
    return lines


def _conclusions(
    *,
    episodes: list[dict],
    beat_groups: list[dict],
    hook_rows: list[dict],
    distribution: list[dict],
    debts: list[dict],
    info_gaps: list[dict],
    engines: list[dict],
    partial: bool,
    dropped_beats: int = 0,
) -> list[str]:
    lines: list[str] = []
    beat_count = sum(len(group["beats"]) for group in beat_groups)
    if episodes:
        lines.append(
            f"已拆解 {len(episodes)} 集，产出 {beat_count} 条带时间引用的有效节拍、"
            f"{len(hook_rows)} 个带证据的结尾钩子。"
        )
        if dropped_beats:
            lines.append(
                f"另有 {dropped_beats} 条节拍缺时间引用，已按「无证据不写」规则剔除。"
            )
    else:
        lines.append("未读取到 L2 集卡，节拍与钩子结论缺失。")

    if engines:
        lines.append("引擎识别：" + "、".join(f"{row['engine']}（依据 {row['eps']}）" for row in engines))
    else:
        lines.append("引擎识别：L4 全剧卡未产出。")

    nonzero = [row for row in distribution if row["count"] > 0]
    if nonzero:
        lines.append(
            "钩子分布：" + "、".join(f"{row['category']} {row['count']} 次" for row in nonzero)
        )
    else:
        lines.append("钩子统计：未产出可计入的六分类钩子。")

    if debts:
        payoff_count = sum(1 for debt in debts if debt["payoff"] != "未定")
        lines.append(
            f"情绪债账本：{len(debts)} 笔债务带立债时间引用，"
            f"其中 {payoff_count} 笔已标注预计兑现集。"
        )
    else:
        lines.append("情绪债账本：L3 未产出带立债时间引用的债务。")

    if info_gaps:
        lines.append(f"信息差账本：{len(info_gaps)} 条带时间引用的信息差。")

    if partial:
        lines.append("样本范围：单集样本（partial=true），跨集统计与结论需多集复核。")
    lines.append(
        "质量口径：缺集号/时间戳引用的条目已在渲染前自动剔除；无证据的结论不写入报告。"
    )
    return lines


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
    l1_cards = _l1_cards(cards)
    l1_payload = cards.get("l1") if isinstance(cards.get("l1"), dict) else {}

    beat_groups, dropped_beats = _beat_groups(episodes)
    emotion_curve = _emotion_curve(episodes)
    positioning = _positioning(l4)
    structure_rows, finale_hook = _structure_rows(l4, episodes)
    reversal_rows = _reversal_rows(episodes)
    hook_rows, derived_counts = _hook_rows(episodes)
    net_rows = _net_rows(episodes)
    debts, dropped_debts = _debts(arc_payloads)
    info_gaps = _info_gaps(arc_payloads)
    engines = _engines(l4)
    borrow_rows, dropped_borrow = _borrow_rows(l4)
    distribution = _hook_distribution(l4, derived_counts)
    hook_total = sum(row["count"] for row in distribution)

    analysis = l4.get("hook_analysis")
    hook_analysis_note = ""
    if isinstance(analysis, dict):
        hook_analysis_note = str(analysis.get("intensity_curve_note") or "").strip()
    if not hook_analysis_note:
        hook_analysis_note = "L4 全剧卡未产出强度曲线说明，追更钩子分析待多集样本补齐。"

    distribution_note = str(l4.get("hook_distribution_note") or "").strip()
    if not distribution_note and partial:
        distribution_note = "单集样本，分布统计需多集。"

    conflict_eps = [
        _as_int(payload.get("ep")) or 1
        for payload in episodes
        if payload.get("conflict")
    ]

    title = str(getattr(video, "title", "") or meta.get("title") or "").strip() or "未命名视频"
    context = {
        "title": title,
        "emotion_curve": emotion_curve,
        "positioning": positioning,
        "structure_rows": structure_rows,
        "finale_hook": finale_hook,
        "reversal_rows": reversal_rows,
        "episode_count": len(episodes),
        "conclusions": _conclusions(
            episodes=episodes,
            beat_groups=beat_groups,
            hook_rows=hook_rows,
            distribution=distribution,
            debts=debts,
            info_gaps=info_gaps,
            engines=engines,
            partial=partial,
            dropped_beats=dropped_beats,
        ),
        "beat_groups": beat_groups,
        "dropped_beats": dropped_beats,
        "hook_distribution": distribution,
        "hook_distribution_note": distribution_note,
        "hook_rows": hook_rows,
        "debts": debts,
        "dropped_debts": dropped_debts,
        "net_rows": net_rows,
        "info_gaps": info_gaps,
        "hook_analysis_note": hook_analysis_note,
        "engines": engines,
        "borrow_rows": borrow_rows,
        "dropped_borrow": dropped_borrow,
        "quality_lines": _quality_lines(
            meta=meta,
            partial=partial,
            # 项目报告不单独传 L1 卡片，由调用方在 meta 里汇总多集观察结果
            frame_observed=bool(l1_cards) or bool(meta.get("frame_observed")),
            l1_note=str(l1_payload.get("skip_reason") or meta.get("l1_note") or "").strip(),
            conflict_eps=conflict_eps,
        ),
        # 便于模板/调试确认单集口径；当前默认模板未直接使用。
        "hook_total": hook_total,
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
            for source in episode.get("subtitle_sources") or []:
                source = str(source).strip()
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

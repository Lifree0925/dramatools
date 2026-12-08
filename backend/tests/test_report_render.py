"""P3 编剧拆解报告（模板 v3）渲染测试。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.pipeline.p3_render.render import (  # noqa: E402
    DEFAULT_REPORT_TEMPLATE,
    DEFAULT_TEMPLATE_VERSION,
    _emotion_curve,
    _reversal_rows,
    render_project_report,
    render_report,
)

SECTIONS = (
    "## 爆款定位",
    "## 全剧结构骨架",
    "## 反转清单",
    "## 人物与关系",
    "## 冲突升级节奏",
    "## 悬念与信息差",
    "## 情绪推进",
    "## 钩子设计",
    "## 可借鉴的创作手法",
)


def _evidence(ep: int, t: tuple[float, float] = (0.0, 4.0)) -> dict:
    return {"ep": ep, "t": [t[0], t[1]], "frames": []}


def _episode(
    ep: int,
    *,
    function: str = "定调",
    emotion: dict | None = None,
    beats: list[dict] | None = None,
    reversal_positions: list[int] | None = None,
    hook: tuple[str, int] | None = ("危机", 4),
    net_type: str = "debt",
    net_content: str | None = None,
) -> dict:
    payload = {
        "ep": ep,
        "beats": beats
        if beats is not None
        else [
            {
                "seq": 1,
                "summary": f"EP{ep} 的节拍。",
                "scene_refs": [f"EP{ep}-S1"],
                "t": [0.0, 4.0],
            }
        ],
        "ep_function": function,
        "debt_sugar_net": {
            "type": net_type,
            "content": net_content or f"EP{ep} 的债/糖",
            "public_witness": True,
            "evidence": _evidence(ep),
        },
        "reversal_count": len(reversal_positions or []),
        "reversal_positions": list(reversal_positions or []),
    }
    if hook is not None:
        payload["ending_hook"] = {
            "category": hook[0],
            "strength": hook[1],
            "evidence": _evidence(ep),
        }
    if emotion is not None:
        payload["emotion"] = emotion
    return payload


def _chart(report: str) -> dict:
    match = re.search(r"```dt-chart\n(.*?)\n```", report, re.S)
    assert match, "报告缺少 dt-chart 数据块"
    return json.loads(match.group(1))


def _arc_card() -> dict:
    return {
        "debts": [
            {
                "content": "角色A欠角色B一个解释",
                "established_at": {"ep": 1, "t": 2.0},
                "witnesses": ["角色B"],
                "escalations": [{"content": "误会加深", "ep": 2, "t": 3.0}],
                "expected_payoff_episode": 2,
            }
        ],
        "info_gaps": [
            {
                "who_knows_what": "观众知道角色A没有背叛，角色B不知道",
                "when": {"ep": 1, "t": 3.0},
                "audience_knows_more": True,
            }
        ],
        "villain_escalations": [
            {"content": "对手当众羞辱角色A", "ep": 2, "t": 1.0}
        ],
        "victory_rhythm": [
            {"type": "小胜", "ep": 1, "evidence": _evidence(1)},
            {"type": "中胜", "ep": 2, "evidence": _evidence(2)},
        ],
        "partial": False,
    }


def _show_card(**overrides) -> dict:
    show = {
        "engines": [{"engine": "虐恋", "evidence_eps": [1, 2]}],
        "characters": [
            {
                "name": "角色A",
                "role": "主角",
                "want": "拿回属于自己的身份",
                "obstacle": "角色B的误会与对手打压",
                "arc": "从隐忍到开始反击",
                "evidence_eps": [1, 2],
            }
        ],
        "hook_analysis": {
            "per_episode": [],
            "intensity_curve_note": "两集悬念强度从 4 升到 5。",
        },
        "hook_distribution": {"危机": 2},
        "hook_distribution_note": "",
        "borrow_checklist": [
            {
                "q_no": 1,
                "question": "集末钩子怎么留",
                "answer": "在误会最深时切断。",
                "evidence": _evidence(1),
            }
        ],
        "partial": False,
    }
    show.update(overrides)
    return show


def _render(l2_cards: list[dict], show_card: dict, *, episodes=None) -> str:
    return render_project_report(
        SimpleNamespace(id=1, title="双集测试剧"),
        episodes if episodes is not None else [{"ep": item["ep"]} for item in l2_cards],
        l2_cards,
        _arc_card(),
        show_card,
        {"total_episodes": len(l2_cards)},
    )


def test_v3_template_renders_chart_and_writer_sections() -> None:
    l2_cards = [
        _episode(
            1,
            emotion={"valence": -2, "intensity": 4, "reason": "压抑开场"},
            beats=[
                {"seq": 1, "summary": "开场建立债务。", "t": [0.0, 4.0]},
                {"seq": 2, "summary": "第一次身份反转。", "t": [4.0, 8.0]},
            ],
            reversal_positions=[2],
        ),
        _episode(
            2,
            emotion={"valence": 1, "intensity": 5, "reason": "短暂和解"},
            function="升温",
            hook=("反转", 5),
        ),
    ]
    show_card = _show_card(
        positioning={
            "emotion_core": "压抑后的爆发",
            "genre_shell": "豪门虐恋",
            "target_audience": "25-35 岁女性",
        },
        structure={
            "blocks": [
                {"ep_range": "EP1-2", "name": "定调与升温", "note": "建立债务并升级冲突"}
            ],
            "finale_hook": "真正的继承人现身",
        },
    )

    report = _render(l2_cards, show_card)

    assert DEFAULT_TEMPLATE_VERSION == "v3"
    assert "```dt-chart" in DEFAULT_REPORT_TEMPLATE
    assert report.startswith("# 《双集测试剧》拆解报告")
    assert report.index("```dt-chart") < report.index("## 爆款定位")

    chart = _chart(report)
    assert chart["version"] == 1
    assert chart["derived"] is False
    assert [row["ep"] for row in chart["eps"]] == [1, 2]
    assert chart["eps"][0] == {
        "ep": 1,
        "valence": -2,
        "intensity": 4,
        "reason": "压抑开场",
        "reversals": 1,
        "hook_strength": 4,
        "hook_category": "危机",
        "function": "定调",
    }
    assert chart["eps"][1] == {
        "ep": 2,
        "valence": 1,
        "intensity": 5,
        "reason": "短暂和解",
        "reversals": 0,
        "hook_strength": 5,
        "hook_category": "反转",
        "function": "升温",
    }

    for section in SECTIONS:
        assert section in report
    positions = [report.index(section) for section in SECTIONS]
    assert positions == sorted(positions)
    for removed in (
        "## 数据卡",
        "## 逐集节拍表",
        "## 钩子统计",
        "## 一页结论",
        "## 质量声明",
        "程序化结论",
        "口径说明",
    ):
        assert removed not in report

    assert "- **情绪内核**：压抑后的爆发" in report
    assert "- **题材外壳**：豪门虐恋" in report
    assert "- **目标观众**：25-35 岁女性" in report
    assert "| EP1-2 | 定调与升温 | 建立债务并升级冲突 |" in report
    assert "末集强钩：真正的继承人现身" in report
    assert "| EP1 | B2 | 第一次身份反转。 |" in report
    # 人物分析进入报告
    assert "| 角色A | 主角 | 拿回属于自己的身份 |" in report
    # 冲突升级：阻力加码 + 得手节奏
    assert "| EP2 | 对手当众羞辱角色A |" in report
    assert "主角得手节奏：EP1 小胜 → EP2 中胜" in report
    # 信息差翻译成观众视角效果
    assert "| EP1 | 观众知道角色A没有背叛，角色B不知道 | 观众先知道 |" in report
    assert "替角色着急" in report
    # 情绪推进：集号定位，不带秒数与帧名
    assert "角色A欠角色B一个解释" in report
    assert "| EP2 | 虐点（加债） | EP2 的债/糖 |" in report
    # 钩子设计：类型/强度/集末发生了什么
    assert "| EP1 | 危机 | 4/5 | 第一次身份反转。 |" in report
    assert "1. **集末钩子怎么留**：在误会最深时切断。（EP1）" in report
    # 编剧报告不出现帧文件名与秒级引用
    assert ".jpg" not in report
    assert "帧：" not in report
    assert "s |" not in report.replace("strength", "")


def test_legacy_cards_without_emotion_derive_curve() -> None:
    l2_cards = [
        _episode(1, net_type="debt", net_content="旧卡留下债务", hook=("危机", 4)),
        _episode(2, net_type="sugar", net_content="旧卡发糖", hook=None),
        {
            "ep": 3,
            "beats": [],
            "ep_function": "任务",
            "debt_sugar_net": {
                "type": "neutral",
                "content": "旧卡持平",
                "evidence": _evidence(3),
            },
            "reversal_count": 0,
            "reversal_positions": [],
        },
        {"ep": 4},
    ]

    report = render_report(
        SimpleNamespace(id=1, title="旧卡测试剧"),
        {"l2": l2_cards},
        {},
        True,
    )

    chart = _chart(report)
    assert chart["derived"] is True
    assert [row["ep"] for row in chart["eps"]] == [1, 2, 3, 4]
    assert chart["eps"][0] == {
        "ep": 1,
        "valence": -2,
        "intensity": 4,
        "reason": "旧卡留下债务",
        "reversals": 0,
        "hook_strength": 4,
        "hook_category": "危机",
        "function": "定调",
    }
    # 缺结尾钩子时 intensity 回落到 3
    assert chart["eps"][1]["valence"] == 2
    assert chart["eps"][1]["intensity"] == 3
    assert chart["eps"][1]["hook_strength"] == 0
    assert chart["eps"][1]["hook_category"] == ""
    assert chart["eps"][2]["valence"] == 0
    # 整张卡几乎为空时也只给默认值，不能抛异常
    assert chart["eps"][3] == {
        "ep": 4,
        "valence": 0,
        "intensity": 3,
        "reason": "",
        "reversals": 0,
        "hook_strength": 0,
        "hook_category": "",
        "function": "",
    }


def test_emotion_curve_sorts_episodes_and_marks_mixed_curve_derived() -> None:
    curve = json.loads(
        _emotion_curve(
            [
                {"ep": 2, "debt_sugar_net": {"type": "sugar", "content": "发糖"}},
                {"ep": 1, "emotion": {"valence": 3, "intensity": 5, "reason": "爽点"}},
            ]
        )
    )

    assert [row["ep"] for row in curve["eps"]] == [1, 2]
    assert curve["eps"][0]["valence"] == 3
    assert curve["derived"] is True


def test_reversal_rows_map_positions_to_beat_summary() -> None:
    episodes = [
        {
            "ep": 1,
            "beats": [
                {"seq": 1, "summary": "开场。"},
                {"seq": 2, "summary": "误会。"},
                {"seq": 3, "summary": "身份揭露。"},
            ],
            "reversal_positions": [3, 1, 99],
        }
    ]

    rows = _reversal_rows(episodes)

    assert rows == [
        {"ep": 1, "beat": "B3", "mechanism": "身份揭露。"},
        {"ep": 1, "beat": "B1", "mechanism": "开场。"},
    ]


def test_missing_positioning_and_structure_fall_back_to_ep_function() -> None:
    l2_cards = [
        _episode(1, function="定调"),
        _episode(2, function="任务"),
        _episode(3, function="任务"),
    ]

    report = _render(l2_cards, _show_card())

    assert "拆解更多集数后生成" in report
    assert "| EP1 | 定调 | 该集段承担定调功能 |" in report
    assert "| EP2-3 | 任务 | 该集段承担任务功能 |" in report
    assert "末集强钩：" not in report
    assert "前 3 集未出现显式反转" in report


def test_structure_blocks_take_precedence_over_ep_function() -> None:
    l2_cards = [
        _episode(1, function="定调"),
        _episode(2, function="定调"),
        _episode(3, function="高潮"),
    ]
    show_card = _show_card(
        structure={
            "blocks": [{"ep_range": "EP1-3", "name": "全剧", "note": "三段式推进"}],
            "finale_hook": "",
        }
    )

    report = _render(l2_cards, show_card)

    assert "| EP1-3 | 全剧 | 三段式推进 |" in report
    assert "该集段承担定调功能" not in report

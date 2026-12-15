"""AI 预审单元测试：规则校验、审查消息、定点修复与落盘。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze.ai_review import (
    AiReviewResult,
    ai_check,
    fix_issues,
    pre_review_project,
    rule_check,
)
from apps.analyze.pipeline.p2_analyze.provider import ProviderError
from apps.analyze.pipeline.p2_analyze.schemas import (
    ArcCard,
    ShowCard,
)
from core.config import settings

HOOK_KEYS = ("危机", "反转", "揭秘", "误会", "新角色新威胁", "情感未决")


def _evidence(ep: int = 1, frames: list[str] | None = None) -> dict:
    return {
        "ep": ep,
        "t": [0.0, 4.0],
        "frames": frames if frames is not None else [f"ep{ep}_s1_0.jpg"],
    }


def _l2_payload(
    ep: int = 1,
    *,
    scene_refs: list[str] | None = None,
    hook_frames: list[str] | None = None,
    debt_frames: list[str] | None = None,
) -> dict:
    return {
        "ep": ep,
        "beats": [
            {
                "seq": 1,
                "summary": f"EP{ep} 节拍摘要唯一标记",
                "scene_refs": (
                    scene_refs if scene_refs is not None else [f"EP{ep}-S1"]
                ),
                "t": [0.0, 4.0],
            }
        ],
        "ep_function": "定调",
        "emotion": {
            "valence": -2,
            "intensity": 4,
            "reason": f"EP{ep} 角色B误会角色A。",
        },
        "ending_hook": {
            "category": "危机",
            "strength": 4,
            "evidence": _evidence(ep, hook_frames),
        },
        "debt_sugar_net": {
            "type": "debt",
            "content": f"EP{ep} 留下债务",
            "public_witness": True,
            "evidence": _evidence(ep, debt_frames),
        },
        "reversal_count": 0,
        "reversal_positions": [],
        "conflict": False,
    }


def _arc_payload(*, partial: bool = False, debts: list[dict] | None = None) -> dict:
    return {
        "debts": debts or [],
        "info_gaps": [],
        "villain_escalations": [],
        "victory_rhythm": [],
        "partial": partial,
    }


def _hook_samples(*eps: int) -> list[dict]:
    return [
        {"ep": ep, "category": "危机", "strength": 4}
        for ep in (eps or (1,))
    ]


def _distribution(samples: list[dict]) -> dict[str, int]:
    counts = {key: 0 for key in HOOK_KEYS}
    for sample in samples:
        counts[sample["category"]] += 1
    return counts


def _show_payload(
    *,
    partial: bool = False,
    per_episode: list[dict] | None = None,
    checklist: list[dict] | None = None,
    note: str = "",
) -> dict:
    samples = per_episode if per_episode is not None else _hook_samples(1, 2)
    items = (
        checklist
        if checklist is not None
        else [
            {
                "q_no": 9,
                "question": "集末钩子怎么留",
                "answer": "在两集误会最深时切断。",
                "evidence": _evidence(1),
            }
        ]
    )
    return {
        "engines": [{"engine": "虐恋", "evidence_eps": [1, 2]}],
        "hook_analysis": {
            "per_episode": samples,
            "intensity_curve_note": "悬念强度 4→5。",
        },
        "hook_distribution": _distribution(samples),
        "hook_distribution_note": note,
        "borrow_checklist": items,
        "partial": partial,
    }


class FakeClient:
    """按卡片类型返回预设结果，供审查与修复链路复用。"""

    def __init__(
        self,
        *,
        ai_issues: list[dict] | None = None,
        ai_error: Exception | None = None,
        arc_result=None,
        show_result=None,
    ) -> None:
        self.ai_issues = ai_issues or []
        self.ai_error = ai_error
        self.arc_result = arc_result
        self.show_result = show_result
        self.calls: list[SimpleNamespace] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        self.calls.append(
            SimpleNamespace(model=model, messages=messages, kwargs=kwargs)
        )
        if model is AiReviewResult:
            if self.ai_error is not None:
                raise self.ai_error
            return {"issues": self.ai_issues}
        if model is ArcCard:
            if isinstance(self.arc_result, Exception):
                raise self.arc_result
            return self.arc_result
        if model is ShowCard:
            if isinstance(self.show_result, Exception):
                raise self.show_result
            return self.show_result
        raise AssertionError(f"未知卡片类型：{model}")


# ---------- rule_check ----------


def test_rule_check_flags_scene_refs_and_missing_frames() -> None:
    card = _l2_payload(
        1,
        scene_refs=["EP1-S1", "EP1-S9"],
        hook_frames=["missing.jpg"],
        debt_frames=["also_missing.jpg"],
    )
    issues = rule_check(
        [card],
        _arc_payload(partial=True),
        _show_payload(partial=True, per_episode=_hook_samples(1)),
        l1_cards_by_ep={1: [{"scene_id": "EP1-S1"}]},
        frames_by_ep={1: {"ep1_s1_0.jpg"}},
    )

    refs = [item for item in issues if "scene_refs" in item["field"]]
    frames = [item for item in issues if "frames" in item["field"]]
    assert len(refs) == 1
    assert "EP1-S9" in refs[0]["detail"]
    assert {item["field"] for item in frames} == {
        "EP1.ending_hook.evidence.frames",
        "EP1.debt_sugar_net.evidence.frames",
    }
    assert all(item["layer"] == "L2" for item in refs + frames)
    assert all(item["fix"] for item in refs + frames)


def test_rule_check_skips_when_l1_or_frames_unavailable() -> None:
    card = _l2_payload(
        1,
        scene_refs=["EP1-S9"],
        hook_frames=["missing.jpg"],
        debt_frames=["also_missing.jpg"],
    )
    issues = rule_check(
        [card],
        _arc_payload(partial=True),
        _show_payload(partial=True, per_episode=_hook_samples(1)),
    )
    assert issues == []


def test_rule_check_flags_hook_distribution_mismatch() -> None:
    samples = _hook_samples(1)
    show = _show_payload(partial=True, per_episode=samples)
    show["hook_distribution"] = {key: 0 for key in HOOK_KEYS}
    show["hook_distribution"]["危机"] = 2

    issues = rule_check(
        [_l2_payload(1)],
        _arc_payload(partial=True),
        show,
    )
    hook_issues = [item for item in issues if item["field"] == "hook_distribution"]
    assert len(hook_issues) == 1
    assert hook_issues[0]["layer"] == "L4"
    assert "不一致" in hook_issues[0]["detail"]


def test_rule_check_enforces_partial_by_card_count() -> None:
    multi_cards = [_l2_payload(1), _l2_payload(2)]
    multi_show = _show_payload(
        partial=False, per_episode=_hook_samples(1, 2)
    )
    issues = rule_check(multi_cards, _arc_payload(partial=True), multi_show)
    assert [item["layer"] for item in issues if item["field"] == "partial"] == ["L3"]

    single_issues = rule_check(
        [_l2_payload(1)],
        _arc_payload(partial=False),
        _show_payload(partial=False, per_episode=_hook_samples(1)),
    )
    assert {
        item["layer"] for item in single_issues if item["field"] == "partial"
    } == {"L3", "L4"}


def test_rule_check_requires_borrow_question_nine() -> None:
    show = _show_payload(
        partial=True,
        per_episode=_hook_samples(1),
        checklist=[{"q_no": 1, "question": "引擎是什么", "answer": "虐恋"}],
    )
    issues = rule_check(
        [_l2_payload(1)],
        _arc_payload(partial=True),
        show,
    )
    assert any(
        item["layer"] == "L4" and item["field"] == "borrow_checklist"
        for item in issues
    )


# ---------- ai_check ----------


def test_ai_check_uses_thinking_and_truncates_l2() -> None:
    card = _l2_payload(1)
    # 未知字段模拟 L2 全文中的冗余内容，不应进入审核消息
    card["conflict_note"] = "L2全文标记不应出现"
    arc = _arc_payload(debts=[{"content": "弧卡全文标记"}])
    show = _show_payload(
        partial=False,
        per_episode=_hook_samples(1),
        note="全剧卡全文标记",
    )
    client = FakeClient(
        ai_issues=[
            {
                "layer": "L3",
                "field": "debts[0]",
                "detail": "L2 中没有对应立债",
                "fix_suggestion": "删除该债",
            },
            {"layer": "L2", "field": "x", "detail": "越界层"},
        ]
    )

    issues = ai_check([card], arc, show, client)

    assert issues == [
        {
            "layer": "L3",
            "field": "debts[0]",
            "detail": "L2 中没有对应立债",
            "fix": "删除该债",
        }
    ]
    call = client.calls[0]
    assert call.model is AiReviewResult
    assert call.kwargs["thinking"] is True
    user_text = call.messages[1]["content"]
    assert "EP1 节拍摘要唯一标记" in user_text
    assert "弧卡全文标记" in user_text
    assert "全剧卡全文标记" in user_text
    assert "L2全文标记不应出现" not in user_text
    assert "最多报告 12 条" in call.messages[0]["content"]


# ---------- fix_issues ----------


def test_fix_issues_regenerates_l3_then_l4() -> None:
    cards = [_l2_payload(1), _l2_payload(2)]
    arc = _arc_payload(partial=False)
    show = _show_payload(partial=False, per_episode=_hook_samples(1, 2))
    arc_result = _arc_payload(
        partial=True,
        debts=[
            {
                "content": "修复后的弧卡标记",
                "established_at": {"ep": 1, "t": 2.0},
                "witnesses": [],
                "escalations": [],
                "expected_payoff_episode": None,
            }
        ],
    )
    show_result = _show_payload(partial=True, per_episode=_hook_samples(1, 2))
    client = FakeClient(arc_result=arc_result, show_result=show_result)
    issues = [
        {
            "layer": "L3",
            "field": "debts[0]",
            "detail": "L2 中没有对应立债",
            "fix": "删除该债",
        },
        {
            "layer": "L4",
            "field": "hook_distribution",
            "detail": "计数与逐集样本不符",
            "fix": "按逐集重算",
        },
    ]

    new_arc, new_show, remaining = fix_issues(
        issues,
        cards,
        arc,
        show,
        client,
        character_names={1: ["角色A"], 2: ["角色A"]},
        data_card={"title": "双集测试剧"},
    )

    assert remaining == []
    assert new_arc is not None and new_arc["partial"] is False
    assert new_show is not None and new_show["partial"] is False
    arc_call = next(item for item in client.calls if item.model is ArcCard)
    show_call = next(item for item in client.calls if item.model is ShowCard)
    arc_prompt = json.dumps(arc_call.messages, ensure_ascii=False)
    show_prompt = json.dumps(show_call.messages, ensure_ascii=False)
    assert "L2 中没有对应立债" in arc_prompt
    assert "角色键集合" in arc_prompt
    assert arc_call.kwargs["thinking"] is True
    assert arc_call.kwargs["max_retries"] == 0
    # L4 修复必须基于刚修好的 L3，而不是旧弧卡
    assert "修复后的弧卡标记" in show_prompt
    assert "计数与逐集样本不符" in show_prompt


def test_fix_issues_keeps_failed_and_unrepairable_issues() -> None:
    cards = [_l2_payload(1), _l2_payload(2)]
    arc = _arc_payload(partial=False)
    show = _show_payload(partial=False, per_episode=_hook_samples(1, 2))
    client = FakeClient(arc_result=ProviderError("模拟上游失败"))
    issues = [
        {
            "layer": "L3",
            "field": "debts[0]",
            "detail": "无依据断言",
            "fix": "删除",
        },
        {
            "layer": "L2",
            "field": "EP1.beats[1].scene_refs",
            "detail": "引用不存在",
            "fix": "修正引用",
        },
    ]

    new_arc, new_show, remaining = fix_issues(issues, cards, arc, show, client)

    assert new_arc is None
    assert new_show is None
    assert {item["layer"] for item in remaining} == {"L3", "L2"}
    # repair_card 内部两次修复尝试后放弃，不能无限重试
    assert sum(1 for item in client.calls if item.model is ArcCard) == 2


# ---------- pre_review_project ----------


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


def test_pre_review_project_applies_fix_and_writes_review_file(
    data_dir: Path,
) -> None:
    cards = [_l2_payload(1), _l2_payload(2)]
    arc = _arc_payload(partial=False)
    show = _show_payload(partial=False, per_episode=_hook_samples(1, 2))
    repaired_show = _show_payload(
        partial=False,
        per_episode=_hook_samples(1, 2),
        note="AI 修复标记",
    )
    client = FakeClient(
        ai_issues=[
            {
                "layer": "L4",
                "field": "hook_distribution",
                "detail": "计数需要复核",
                "fix_suggestion": "按逐集重算",
            }
        ],
        show_result=repaired_show,
    )

    result = pre_review_project(
        cards,
        arc,
        show,
        {"title": "双集测试剧"},
        {1: ["角色A"], 2: ["角色A"]},
        client,
        project_id=7,
    )

    assert result["repaired"] is True
    assert result["fixed_count"] == 1
    assert result["remaining_issues"] == []
    assert result["show"]["hook_distribution_note"] == "AI 修复标记"

    path = data_dir / "work" / "project_7" / "cards" / "ai_review.json"
    assert path.is_file()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["repaired"] is True
    assert saved["fixed_count"] == 1
    assert saved["issue_count"] == 1
    assert saved["ai_skipped"] is False
    assert saved["remaining_issues"] == []
    assert saved["issues"][0]["layer"] == "L4"
    assert saved["reviewed_at"]


def test_pre_review_project_survives_ai_failure(data_dir: Path) -> None:
    card = _l2_payload(1, scene_refs=["EP1-S9"])
    client = FakeClient(ai_error=TimeoutError("模拟审核超时"))

    result = pre_review_project(
        [card],
        _arc_payload(partial=True),
        _show_payload(partial=True, per_episode=_hook_samples(1)),
        None,
        None,
        client,
        project_id=3,
        l1_cards_by_ep={1: [{"scene_id": "EP1-S1"}]},
    )

    assert result["repaired"] is False
    assert result["ai_skipped"] is True
    assert result["fixed_count"] == 0
    assert [item["layer"] for item in result["remaining_issues"]] == ["L2"]
    # 没有可修复层时不应调用修复模型
    assert all(item.model is AiReviewResult for item in client.calls)

    saved = json.loads(
        (
            data_dir
            / "work"
            / "project_3"
            / "cards"
            / "ai_review.json"
        ).read_text(encoding="utf-8")
    )
    assert saved["ai_skipped"] is True
    assert saved["remaining_issues"][0]["field"] == "EP1.beats[1].scene_refs"

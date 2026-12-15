"""S4b P2 分层拆解单测：schema、prompt、L1 分档与编排落盘。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import analyze as analyze_api
from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import l1_scene, l2_episode, l34_show, prompts
from apps.analyze.pipeline.p2_analyze._llm import CardValidationError, chat_card
from apps.analyze.pipeline.p2_analyze.provider import ConfigurationError, ProviderError
from apps.analyze.pipeline.p2_analyze.schemas import (
    HOOK_CATEGORIES,
    ArcCard,
    Beat,
    BorrowItem,
    DebtItem,
    DebtSugarNet,
    EndingHook,
    EngineMatch,
    EpisodeCard,
    EpisodeEmotion,
    Escalation,
    EstablishedAt,
    EvidenceRef,
    HookAnalysis,
    HookSample,
    InfoGap,
    InfoGapWhen,
    OnScreenText,
    SceneCard,
    ShowCard,
    VictoryBeat,
)
from core.config import settings
from core.database import get_db

# ---------- 构造合法卡片 ----------


def _evidence(frames: list[str] | None = None) -> EvidenceRef:
    return EvidenceRef(ep=1, t=(0.0, 4.0), frames=frames or ["ep1_s1_0.jpg"])


def make_scene_card(scene_id: str = "EP1-S1", frames: list[str] | None = None) -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        who=["角色A", "未知角色"],
        location="客厅/白天",
        physical_action="角色A站在门边，角色B坐在沙发上",
        emotion=["紧张"],
        wardrobe_props=["红色外套"],
        shot_type="中景",
        on_screen_text=OnScreenText(
            burned_subtitle="你走吧",
            ui_overlay="@afterdarkdramas",
        ),
        review=False,
        evidence=_evidence(frames),
    )


def make_episode_card() -> EpisodeCard:
    return EpisodeCard(
        ep=1,
        beats=[
            Beat(seq=1, summary="角色A把真相说了一半。", scene_refs=["EP1-S1"], t=(0.0, 4.0)),
            Beat(seq=2, summary="角色B误会后摔门离开。", scene_refs=["EP1-S2"], t=(4.0, 8.0)),
        ],
        ep_function="定调",
        emotion=EpisodeEmotion(
            valence=-2,
            intensity=4,
            reason="角色B误会角色A后摔门离开。",
        ),
        ending_hook=EndingHook(category="危机", strength=4, evidence=_evidence()),
        debt_sugar_net=DebtSugarNet(
            type="debt",
            content="角色B误以为角色A背叛，愤怒离场",
            public_witness=True,
            evidence=_evidence(),
        ),
        reversal_count=1,
        reversal_positions=[2],
    )


def make_arc_card() -> ArcCard:
    return ArcCard(
        debts=[
            DebtItem(
                content="角色B误以为角色A背叛",
                established_at=EstablishedAt(ep=1, t=6.0),
                witnesses=["角色C"],
                escalations=[Escalation(content="证据被角色C看见", ep=1, t=7.0)],
                expected_payoff_episode=None,
            )
        ],
        info_gaps=[
            InfoGap(
                who_knows_what="观众知道角色A没背叛，角色B不知道",
                when=InfoGapWhen(ep=1, t=3.0),
                audience_knows_more=True,
            )
        ],
        villain_escalations=[],
        victory_rhythm=[VictoryBeat(type="小胜", ep=1, evidence=_evidence())],
        partial=True,
    )


def make_show_card() -> ShowCard:
    return ShowCard(
        engines=[EngineMatch(engine="逆袭", evidence_eps=[1])],
        hook_analysis=HookAnalysis(
            per_episode=[HookSample(ep=1, category="危机", strength=4)],
            intensity_curve_note="单集以误会危机收尾，强度 4。",
        ),
        hook_distribution={"危机": 1},
        borrow_checklist=[
            BorrowItem(
                q_no=9,
                question="集末钩子怎么留",
                answer="在误会最深处切断，留一个未解释的画面。",
                evidence=_evidence(),
            )
        ],
        partial=True,
    )


def _scene(
    index: int,
    start: float,
    end: float,
    subtitle: list[str] | None = None,
    frames: list[str] | None = None,
) -> dict:
    return {
        "id": f"EP1-S{index}",
        "start": start,
        "end": end,
        "subtitle": subtitle or [],
        "asr_text": " ".join(subtitle or []),
        "frames": frames or [],
    }


def make_episode_payload(level: str, scenes: list[dict]) -> dict:
    return {
        "ep": 1,
        "duration": 20.0,
        "video_id": 7,
        "coverage": {"high": 0.95, "mid": 0.75, "low": 0.3}[level],
        "coverage_level": level,
        "subtitle_sources": ["asr"],
        "asr_pending_review": True,
        "low_subtitle": level == "low",
        "scenes": scenes,
    }


# ---------- schema 校验 ----------


def test_four_layer_schemas_accept_valid_cards() -> None:
    assert SceneCard.model_validate(make_scene_card().model_dump(mode="json"))
    assert EpisodeCard.model_validate(make_episode_card().model_dump(mode="json"))
    assert ArcCard.model_validate(make_arc_card().model_dump(mode="json"))
    assert ShowCard.model_validate(make_show_card().model_dump(mode="json"))


def test_scene_card_rejects_unknown_shot_type() -> None:
    payload = make_scene_card().model_dump(mode="json")
    payload["shot_type"] = "特写"
    with pytest.raises(ValidationError):
        SceneCard.model_validate(payload)


def test_scene_card_rejects_extra_narrative_field() -> None:
    payload = make_scene_card().model_dump(mode="json")
    payload["interpretation"] = "这是一场复仇戏"
    with pytest.raises(ValidationError):
        SceneCard.model_validate(payload)


def test_evidence_requires_orderly_time_range() -> None:
    with pytest.raises(ValidationError):
        EvidenceRef(ep=1, t=(8.0, 2.0))


def test_episode_card_reversal_count_must_match_positions() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["reversal_count"] = 2
    with pytest.raises(ValidationError):
        EpisodeCard.model_validate(payload)


def test_episode_card_rejects_unknown_hook_category() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["ending_hook"]["category"] = "悬念"
    with pytest.raises(ValidationError):
        EpisodeCard.model_validate(payload)


def test_episode_card_rejects_hook_strength_out_of_range() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["ending_hook"]["strength"] = 6
    with pytest.raises(ValidationError):
        EpisodeCard.model_validate(payload)


def test_episode_emotion_rejects_valence_out_of_range() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["emotion"]["valence"] = 4
    with pytest.raises(ValidationError):
        EpisodeCard.model_validate(payload)


def test_episode_emotion_requires_reason() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["emotion"].pop("reason")
    with pytest.raises(ValidationError):
        EpisodeCard.model_validate(payload)


def test_episode_emotion_rejoins_reason_list() -> None:
    payload = make_episode_card().model_dump(mode="json")
    payload["emotion"]["reason"] = ["角色A当众被羞辱", "角色B冷眼旁观"]
    card = EpisodeCard.model_validate(payload)
    assert card.emotion.reason == "角色A当众被羞辱；角色B冷眼旁观"


def test_arc_card_rejects_unknown_victory_type() -> None:
    payload = make_arc_card().model_dump(mode="json")
    payload["victory_rhythm"][0]["type"] = "险胜"
    with pytest.raises(ValidationError):
        ArcCard.model_validate(payload)


def test_show_card_rejects_unknown_engine() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["engines"][0]["engine"] = "穿越"
    with pytest.raises(ValidationError):
        ShowCard.model_validate(payload)


def test_show_card_fills_all_hook_categories() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["hook_distribution"] = {"危机": 2}
    card = ShowCard.model_validate(payload)
    assert set(card.hook_distribution) == set(HOOK_CATEGORIES)
    assert card.hook_distribution["危机"] == 2
    assert card.hook_distribution["反转"] == 0


def test_show_card_rejects_duplicate_checklist_numbers() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["borrow_checklist"].append(dict(payload["borrow_checklist"][0]))
    with pytest.raises(ValidationError):
        ShowCard.model_validate(payload)


def test_show_card_question_nine_is_fixed() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["borrow_checklist"][0]["question"] = "结尾怎么写"
    with pytest.raises(ValidationError):
        ShowCard.model_validate(payload)


def test_show_card_positioning_and_structure_are_optional() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload.pop("positioning", None)
    payload.pop("structure", None)
    card = ShowCard.model_validate(payload)
    assert card.positioning is None
    assert card.structure is None


def test_show_card_drops_string_drifted_positioning_and_structure() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["positioning"] = "离婚逆袭，情绪内核是打脸"
    payload["structure"] = "1-3 定调，4-10 爆发"
    card = ShowCard.model_validate(payload)
    assert card.positioning is None
    assert card.structure is None


def test_show_card_repairs_single_structure_block_and_finale_hook_list() -> None:
    payload = make_show_card().model_dump(mode="json")
    payload["positioning"] = {
        "emotion_core": "受辱→隐忍→掉马→当众打脸",
        "genre_shell": "离婚逆袭",
        "target_audience": "30+ 女性，代入被轻视后逆袭的爽感",
    }
    payload["structure"] = {
        "blocks": {"ep_range": "1-3", "name": "定调期", "note": "先抑后扬"},
        "finale_hook": ["主角身份曝光", "反派当场崩溃"],
    }
    card = ShowCard.model_validate(payload)
    assert card.positioning is not None
    assert card.positioning.genre_shell == "离婚逆袭"
    assert card.structure is not None
    assert card.structure.blocks[0].ep_range == "1-3"
    assert card.structure.finale_hook == "主角身份曝光；反派当场崩溃"


# ---------- prompt 组装 ----------


HARD_RULE_KEYWORDS = [
    "无证据不写",
    "来源标注",
    "多模态不越权",
    "冲突即上报",
    "角色不确定标红",
    "引用可抽检",
]


def test_all_layer_systems_embed_hard_rules() -> None:
    for system in (
        prompts.L1_SYSTEM,
        prompts.L2_SYSTEM,
        prompts.L3_SYSTEM,
        prompts.L4_SYSTEM,
    ):
        for keyword in HARD_RULE_KEYWORDS:
            assert keyword in system


def test_l1_prompt_contains_frames_and_forbidden_narrative_words() -> None:
    scene = _scene(1, 0.0, 4.0, ["你走吧"], ["ep1_s1_0.jpg"])
    frames = [("ep1_s1_0.jpg", "data:image/jpeg;base64,AAAA")]
    messages = prompts.build_l1_messages(
        scene,
        frames,
        ep=1,
        subtitle_source="asr",
        asr_pending_review=True,
    )
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "只写帧上实际可见的内容" in system
    assert "禁止出现节拍、钩子、反转、引擎" in system
    assert "asr（待核）" in user[0]["text"]
    assert any(part.get("type") == "image_url" for part in user)
    image_parts = [part for part in user if part.get("type") == "image_url"]
    assert image_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "帧文件名：ep1_s1_0.jpg" in json.dumps(user, ensure_ascii=False)
    assert "evidence.t 必须为 [0.000, 4.000]" in user[-1]["text"]


def test_l2_prompt_uses_scene_cards_and_official_synopsis() -> None:
    messages = prompts.build_l2_messages(
        make_episode_payload("high", [_scene(1, 0.0, 4.0, ["台词"])]),
        [make_scene_card()],
        official_synopsis="官方简介：两人因误会分开。",
    )
    user = messages[1]["content"]
    assert "官方分集简介（仅用于校验，不用于创作）" in user
    assert "两人因误会分开" in user
    assert "本集场景卡" in user
    assert "本集完整台词时间轴" in user
    assert "EpisodeCard" in user
    assert "净情绪感受" in prompts.L2_SYSTEM
    assert "emotion" in user
    assert "conflict=true" in prompts.L2_SYSTEM


def test_l2_dialogue_fallback_uses_dialogue_turns() -> None:
    episode = make_episode_payload(
        "low",
        [_scene(1, 0.0, 10.0, ["第一句", "第二句"]), _scene(2, 10.0, 12.0)],
    )
    timeline = l2_episode.build_dialogue_timeline(episode)
    assert [turn["t"] for turn in timeline] == [[0.0, 5.0], [5.0, 10.0]]
    assert [turn["turn"] for turn in timeline] == [1, 2]
    assert timeline[0]["source"] == "asr"
    messages = prompts.build_l2_messages(
        episode,
        [],
        dialogue_timeline=timeline,
    )
    user = messages[1]["content"]
    assert "台词时间轴" in user
    assert "以对话轮次为节拍边界" in user
    assert "scene_refs 可留空" in user


def test_l34_prompts_mark_single_episode_degradation() -> None:
    l3_messages = prompts.build_l3_messages([make_episode_card()], partial=True)
    l3_user = l3_messages[1]["content"]
    assert "当前只有 1 集样本" in l3_user
    assert "partial=true" in l3_user

    l4_messages = prompts.build_l4_messages(
        [make_arc_card()],
        [make_episode_card()],
        data_card={"title": "测试剧"},
        partial=True,
    )
    l4_user = l4_messages[1]["content"]
    assert prompts.SINGLE_EPISODE_NOTE in l4_user
    assert "positioning" in prompts.L4_SYSTEM
    assert "structure" in prompts.L4_SYSTEM
    assert "positioning" in l4_user
    assert "第 9 问固定为「集末钩子怎么留」" in l4_user


def test_l34_prompts_require_character_keys_from_l1() -> None:
    character_names = {1: ["角色A", "角色B"], 2: ["角色A", "未知角色"]}
    for system in (prompts.L3_SYSTEM, prompts.L4_SYSTEM):
        assert "角色键集合" in system
        # 泛称是现网产物里的实际退化形态，系统提示必须显式禁止
        assert "男生" in system and "女生" in system

    l3_user = prompts.build_l3_messages(
        [make_episode_card()], character_names=character_names
    )[1]["content"]
    assert "角色键集合" in l3_user
    assert "EP1：角色A、角色B" in l3_user
    assert "EP2：角色A、未知角色" in l3_user

    l4_user = prompts.build_l4_messages(
        [make_arc_card()],
        [make_episode_card()],
        character_names=character_names,
    )[1]["content"]
    assert "EP2：角色A、未知角色" in l4_user

    # L1 不可用时没有角色键可约束，不应注入空集合
    l3_without = prompts.build_l3_messages([make_episode_card()])[1]["content"]
    assert "角色键集合" not in l3_without


# ---------- L1 启用策略 ----------


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("high", ["EP1-S1", "EP1-S2", "EP1-S3"]),
        ("mid", ["EP1-S2", "EP1-S4"]),
        ("low", ["EP1-S1", "EP1-S2", "EP1-S3", "EP1-S4"]),
    ],
)
def test_select_l1_scenes_by_coverage_level(level: str, expected: list[str]) -> None:
    episode = make_episode_payload(
        level,
        [
            _scene(1, 0.0, 4.0, ["台词"]),
            _scene(2, 4.0, 8.0),
            _scene(3, 8.0, 12.0, ["台词"]),
            _scene(4, 12.0, 16.0),
        ],
    )
    selected = l1_scene.select_l1_scenes(episode)
    assert [scene["id"] for scene in selected] == expected


def test_run_l1_skips_when_no_frames_available(tmp_path: Path) -> None:
    episode = make_episode_payload(
        "low",
        [_scene(1, 0.0, 4.0, ["台词"], ["missing.jpg"])],
    )

    class BoomClient:
        def chat_json(self, *_args, **_kwargs):
            raise AssertionError("无帧时不应调用视觉模型")

    outcome = l1_scene.run_l1(
        episode,
        client=BoomClient(),
        video_id=7,
        frames_dir=tmp_path,
    )
    assert outcome.skipped is True
    assert outcome.cards == []
    assert "无可用帧" in outcome.reason


def test_run_l1_skips_when_vision_endpoint_rejects_images(tmp_path: Path) -> None:
    (tmp_path / "ep1_s1_0.jpg").write_bytes(b"fake-jpeg")
    episode = make_episode_payload(
        "low",
        [_scene(1, 0.0, 4.0, [], ["ep1_s1_0.jpg"])],
    )

    class NoVisionClient:
        def chat_json(self, *_args, **_kwargs):
            raise ProviderError("model does not support image_url")

    outcome = l1_scene.run_l1(
        episode,
        client=NoVisionClient(),
        video_id=7,
        frames_dir=tmp_path,
    )
    assert outcome.skipped is True
    assert outcome.cards == []
    assert "视觉模型不可用" in outcome.reason


# ---------- 校验重试 ----------


class _RecordingClient:
    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        self.calls.append(messages)
        return self.responses.pop(0)


def test_chat_card_retries_once_with_validation_feedback() -> None:
    client = _RecordingClient([{"scene_id": "bad"}, make_scene_card()])
    card = chat_card(client, [{"role": "user", "content": "观察场景"}], SceneCard)
    assert isinstance(card, SceneCard)
    assert len(client.calls) == 2
    assert len(client.calls[1]) == len(client.calls[0]) + 1
    assert "结构校验" in client.calls[1][-1]["content"]


def test_chat_card_raises_after_second_validation_failure() -> None:
    # 重试 2 次 = 共 3 次尝试；第 3 次仍失败才抛 CardValidationError
    client = _RecordingClient([{"scene_id": "bad"}, {"scene_id": "bad"}, {"scene_id": "bad"}])
    with pytest.raises(CardValidationError):
        chat_card(client, [{"role": "user", "content": "观察场景"}], SceneCard)
    assert len(client.calls) == 3


class _ExceptionClient:
    """按顺序返回卡片或抛异常，模拟真实 Provider 把校验失败包成 ProviderError。"""

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        self.calls.append(messages)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_chat_card_retries_provider_wrapped_schema_failure() -> None:
    client = _ExceptionClient(
        [
            ProviderError("模型返回内容不符合 SceneCard 结构"),
            make_scene_card(),
        ]
    )
    card = chat_card(client, [{"role": "user", "content": "观察场景"}], SceneCard)
    assert isinstance(card, SceneCard)
    assert len(client.calls) == 2
    assert "结构校验" in client.calls[1][-1]["content"]


def test_chat_card_does_not_retry_transport_provider_error() -> None:
    client = _ExceptionClient([ProviderError("模型服务返回 HTTP 400：image unsupported")])
    with pytest.raises(ProviderError):
        chat_card(client, [{"role": "user", "content": "观察场景"}], SceneCard)
    assert len(client.calls) == 1


def test_chat_card_attaches_raw_output_to_validation_error() -> None:
    raw = '{"scene_id": "bad"}'
    client = _ExceptionClient(
        [
            ProviderError(
                "模型返回内容不符合 SceneCard 结构", raw_content=raw
            )
            for _ in range(3)
        ]
    )

    with pytest.raises(CardValidationError) as excinfo:
        chat_card(client, [{"role": "user", "content": "观察场景"}], SceneCard)

    assert excinfo.value.raw_output == raw


def test_chat_card_auto_repair_reuses_raw_output() -> None:
    raw = '{"scene_id": "bad"}'
    client = _ExceptionClient(
        [ProviderError("模型返回内容不符合 SceneCard 结构", raw_content=raw) for _ in range(3)]
        + [make_scene_card()]
    )

    card = chat_card(
        client,
        [{"role": "user", "content": "观察场景"}],
        SceneCard,
        auto_repair=True,
    )

    assert isinstance(card, SceneCard)
    assert len(client.calls) == 4
    assert "上一次输出如下" in client.calls[3][-1]["content"]
    assert raw in client.calls[3][-1]["content"]


def test_run_l3_enables_auto_repair() -> None:
    raw = "{}"
    client = _ExceptionClient(
        [ProviderError("模型返回内容不符合 ArcCard 结构", raw_content=raw) for _ in range(3)]
        + [make_arc_card()]
    )

    card = l34_show.run_l3(
        [make_episode_card().model_dump(mode="json")],
        client=client,
    )

    assert isinstance(card, ArcCard)
    assert len(client.calls) == 4
    assert "上一次输出如下" in client.calls[3][-1]["content"]


# ---------- 编排落盘 ----------


class _FakeLLMClient:
    def __init__(self, cfg) -> None:
        self.layer = getattr(cfg, "layer", "")
        self.scene_calls = 0

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        if model is SceneCard:
            self.scene_calls += 1
            index = self.scene_calls
            return make_scene_card(f"EP1-S{index}", [f"ep1_s{index}_0.jpg"])
        if model is EpisodeCard:
            return make_episode_card()
        if model is ArcCard:
            return make_arc_card()
        if model is ShowCard:
            return make_show_card()
        raise AssertionError(f"未知卡片类型：{model}")


def _install_fake_llm(monkeypatch) -> None:
    monkeypatch.setattr(
        analyze_mod,
        "resolve_layer",
        lambda _db, layer: SimpleNamespace(layer=layer),
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", _FakeLLMClient)


def _write_episode(tmp_path: Path, episode: dict) -> Path:
    work_dir = tmp_path / "work" / "7"
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "episodes.json").write_text(
        json.dumps(episode, ensure_ascii=False),
        encoding="utf-8",
    )
    return frames_dir


def test_analyze_video_runs_four_layers_and_writes_cards(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    frames_dir = _write_episode(
        tmp_path,
        make_episode_payload(
            "high",
            [
                _scene(1, 0.0, 4.0, ["台词一"], ["ep1_s1_0.jpg"]),
                _scene(2, 4.0, 8.0, ["台词二"], ["ep1_s2_0.jpg"]),
            ],
        ),
    )
    (frames_dir / "ep1_s1_0.jpg").write_bytes(b"fake-jpeg")
    (frames_dir / "ep1_s2_0.jpg").write_bytes(b"fake-jpeg")
    _install_fake_llm(monkeypatch)

    video = SimpleNamespace(
        id=7,
        title="冰球队长与书呆子女孩",
        meta_json={"desc": "官方简介：两人因误会分开。"},
        duration_s=20.0,
    )
    summary = analyze_mod.analyze_video(video, None)

    assert summary["l1_count"] == 2
    assert summary["l2_count"] == 1
    assert summary["l3_count"] == 1
    assert summary["l4_count"] == 1
    assert summary["l1_skipped"] is False
    assert summary["partial"] is True
    assert summary["degraded_l2_dialogue_only"] is False
    assert summary["errors"] == []

    cards_dir = tmp_path / "work" / "7" / "cards"
    l1_payload = json.loads((cards_dir / "l1.json").read_text(encoding="utf-8"))
    assert l1_payload["skipped"] is False
    assert [card["scene_id"] for card in l1_payload["cards"]] == ["EP1-S1", "EP1-S2"]

    l2_payload = json.loads((cards_dir / "l2.json").read_text(encoding="utf-8"))
    assert l2_payload["ep"] == 1
    assert l2_payload["ending_hook"]["category"] == "危机"

    l3_payload = json.loads((cards_dir / "l3.json").read_text(encoding="utf-8"))
    assert l3_payload["partial"] is True
    assert l3_payload["debts"][0]["established_at"] == {"ep": 1, "t": 6.0}

    l4_payload = json.loads((cards_dir / "l4.json").read_text(encoding="utf-8"))
    assert l4_payload["partial"] is True
    assert l4_payload["hook_distribution_note"] == prompts.SINGLE_EPISODE_NOTE
    assert set(l4_payload["hook_distribution"]) == set(HOOK_CATEGORIES)
    assert l4_payload["hook_distribution"]["危机"] == 1


def test_analyze_video_degrades_to_dialogue_when_no_frames(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_episode(
        tmp_path,
        make_episode_payload(
            "low",
            [_scene(1, 0.0, 8.0, ["第一句", "第二句"])],
        ),
    )
    _install_fake_llm(monkeypatch)

    summary = analyze_mod.analyze_video(SimpleNamespace(id=7, title="无帧样本", meta_json={}), None)

    assert summary["l1_count"] == 0
    assert summary["l1_skipped"] is True
    assert summary["degraded_l2_dialogue_only"] is True
    assert summary["l2_count"] == 1
    assert summary["l3_count"] == 1
    assert summary["l4_count"] == 1
    assert summary["errors"] == []

    l1_payload = json.loads(
        (tmp_path / "work" / "7" / "cards" / "l1.json").read_text(encoding="utf-8")
    )
    assert l1_payload["cards"] == []
    assert l1_payload["skipped"] is True


def test_analyze_video_propagates_configuration_error(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _write_episode(tmp_path, make_episode_payload("high", [_scene(1, 0.0, 4.0, ["台词"])]))

    def reject_config(*_args, **_kwargs):
        raise ConfigurationError("未配置模型服务")

    monkeypatch.setattr(analyze_mod, "resolve_layer", reject_config)

    with pytest.raises(ConfigurationError):
        analyze_mod.analyze_video(SimpleNamespace(id=7, title="", meta_json={}), None)


def test_analyze_video_requires_preprocess_output(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with pytest.raises(analyze_mod.AnalyzeInputError):
        analyze_mod.analyze_video(SimpleNamespace(id=7, title="", meta_json={}), None)


# ---------- API 端点 ----------


def _api_client(monkeypatch, analyze_impl) -> TestClient:
    app = FastAPI()
    app.include_router(analyze_api.router)
    video = SimpleNamespace(
        id=7, title="测试剧", meta_json={}, duration_s=20.0, project_id=None
    )

    class _NoResult:
        @staticmethod
        def scalar_one_or_none():
            return None

    class FakeDb:
        def get(self, _model, _pk):
            return video

        def execute(self, _stmt):
            return _NoResult()

    app.dependency_overrides[get_db] = FakeDb
    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze.analyze_video", analyze_impl)
    return TestClient(app)


def test_analyze_endpoint_returns_summary(monkeypatch) -> None:
    summary = {"video_id": 7, "l1_count": 2, "l2_count": 1, "l1_skipped": False}
    client = _api_client(monkeypatch, lambda _video, _db: summary)
    response = client.post("/api/videos/7/analyze")
    assert response.status_code == 200
    assert response.json() == summary


def test_analyze_endpoint_missing_model_config_returns_409(monkeypatch) -> None:
    def reject(*_args, **_kwargs):
        raise ConfigurationError("未配置模型服务")

    client = _api_client(monkeypatch, reject)
    response = client.post("/api/videos/7/analyze")
    assert response.status_code == 409
    assert response.json()["detail"] == "请先在设置页配置模型服务"


def test_arc_card_repairs_common_structural_drift() -> None:
    """快速模型常见漂移：外壳包裹、单对象列表、字符串污染列表字段。"""
    from apps.analyze.pipeline.p2_analyze.schemas import ArcCard

    # 外壳 + null 字段 + 单对象
    repaired = ArcCard.model_validate(
        {
            "arc_card": {
                "debts": None,
                "info_gaps": None,
                "villain_escalations": {
                    "content": "反派施压",
                    "ep": 1,
                    "t": 12.5,
                },
                "victory_rhythm": None,
                "partial": True,
            }
        }
    )
    assert repaired.debts == []
    assert repaired.info_gaps == []
    assert len(repaired.villain_escalations) == 1
    assert repaired.villain_escalations[0].content == "反派施压"
    assert repaired.partial is True

    # 字符串污染的列表字段被丢弃，不拖垮整卡
    polluted = ArcCard.model_validate(
        {
            "debts": "无法结构化的长文本",
            "info_gaps": [],
            "villain_escalations": [],
            "victory_rhythm": [],
            "partial": False,
        }
    )
    assert polluted.debts == []

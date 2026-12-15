"""L1 场景级 checkpoint：崩溃续跑、指纹校验、打回重跑与终态清理。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import l1_scene as l1_scene_mod
from apps.analyze.pipeline.p2_analyze.char_anchors import AnchorLibrary
from apps.analyze.pipeline.p2_analyze.l1_scene import run_l1
from apps.analyze.pipeline.p2_analyze.schemas import (
    Beat,
    DebtSugarNet,
    EndingHook,
    EpisodeCard,
    EpisodeEmotion,
    EvidenceRef,
    OnScreenText,
    SceneCard,
)
from core.config import settings

# ---------- fixture ----------


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # 串行分支让场景按输入顺序完成，checkpoint 内容可预测
    monkeypatch.setattr(l1_scene_mod, "L1_SCENE_WORKERS", 1)


# ---------- 卡片构造 ----------


def _evidence(ep: int = 1) -> EvidenceRef:
    return EvidenceRef(ep=ep, t=(0.0, 4.0), frames=["ep1_s1_0.jpg"])


def _scene_card(scene_id: str, ep: int) -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        who=["角色A"],
        location="客厅/白天",
        physical_action="角色A站在门边",
        emotion=["紧张"],
        wardrobe_props=[],
        shot_type="中景",
        on_screen_text=OnScreenText(burned_subtitle="", ui_overlay=""),
        review=False,
        evidence=_evidence(ep),
    )


def _episode_card(ep: int) -> EpisodeCard:
    return EpisodeCard(
        ep=ep,
        beats=[
            Beat(
                seq=1,
                summary=f"EP{ep} 的节拍。",
                scene_refs=[f"EP{ep}-S1"],
                t=(0.0, 4.0),
            )
        ],
        ep_function="定调",
        emotion=EpisodeEmotion(
            valence=-2,
            intensity=4,
            reason=f"EP{ep} 中角色B误会角色A。",
        ),
        ending_hook=EndingHook(category="危机", strength=4, evidence=_evidence(ep)),
        debt_sugar_net=DebtSugarNet(
            type="debt",
            content=f"EP{ep} 留下债务",
            public_witness=True,
            evidence=_evidence(ep),
        ),
        reversal_count=0,
        reversal_positions=[],
        conflict=False,
    )


# ---------- 假模型 ----------


class _State:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.crash_scene: str | None = None


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def _scene_from(messages: list[dict]) -> tuple[str, int]:
    # 打回意见追加在末尾且是纯文本，场景头在更早的消息里，必须扫全量消息
    text = "\n".join(_message_text(message) for message in messages)
    scene_match = re.search(r"场景：(EP\d+-S\d+)", text)
    ep_match = re.search(r"集号：(\d+)", text)
    return (
        scene_match.group(1) if scene_match else "EP1-S1",
        int(ep_match.group(1)) if ep_match else 1,
    )


def _make_fake_client_cls(state: _State):
    class FakeLLMClient:
        def __init__(self, cfg, **kwargs) -> None:
            self.layer = getattr(cfg, "layer", "")

        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            if model is AnchorLibrary:
                return []
            if model is SceneCard:
                scene_id, ep = _scene_from(messages)
                state.calls.append(scene_id)
                if state.crash_scene == scene_id:
                    # BaseException 穿透 _run_scene_task 的 Exception 隔离，模拟进程级中断
                    raise BaseException("模拟崩溃")  # noqa: TRY002 - 刻意用 BaseException 穿透 Exception 隔离
                return _scene_card(scene_id, ep)
            if model is EpisodeCard:
                match = re.search(r'"ep":\s*(\d+)', messages[1]["content"])
                return _episode_card(int(match.group(1)) if match else 1)
            raise AssertionError(f"未知卡片类型：{model}")

    return FakeLLMClient


def _install_fake_llm(monkeypatch: pytest.MonkeyPatch, state: _State) -> None:
    monkeypatch.setattr(
        analyze_mod, "resolve_layer", lambda _db, layer: SimpleNamespace(layer=layer)
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", _make_fake_client_cls(state))


def _client(state: _State):
    return _make_fake_client_cls(state)(SimpleNamespace(layer="L1"))


# ---------- 数据与路径 ----------


def _prepare_episode(video_id: int, scene_count: int = 2) -> dict:
    work_dir = settings.data_dir / "work" / str(video_id)
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    scenes = []
    for index in range(1, scene_count + 1):
        name = f"ep1_s{index}_0.jpg"
        (frames_dir / name).write_bytes(b"fake-jpeg")
        scenes.append(
            {
                "id": f"EP1-S{index}",
                "start": float(index * 4),
                "end": float(index * 4 + 4),
                "subtitle": [],
                "asr_text": "",
                "frames": [name],
            }
        )
    payload = {
        "ep": 1,
        "duration": float(scene_count * 4),
        "coverage": 0.3,
        "coverage_level": "low",
        "subtitle_sources": [],
        "asr_pending_review": False,
        "low_subtitle": True,
        "scenes": scenes,
    }
    (work_dir / "episodes.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return payload


def _cards_dir(video_id: int) -> Path:
    return settings.data_dir / "work" / str(video_id) / "cards"


def _checkpoint_path(video_id: int) -> Path:
    return _cards_dir(video_id) / "l1.checkpoint.json"


# ---------- 用例 ----------


def test_crash_mid_l1_resumes_from_checkpoint() -> None:
    video_id = 1
    episode = _prepare_episode(video_id, scene_count=3)
    state = _State()
    state.crash_scene = "EP1-S2"

    with pytest.raises(BaseException, match="模拟崩溃"):
        run_l1(episode, client=_client(state), video_id=video_id)

    checkpoint = _checkpoint_path(video_id)
    assert checkpoint.is_file()
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    # 串行执行下崩溃前只有场景 1 完成
    assert list(saved["cards"]) == ["EP1-S1"]

    retry_state = _State()
    outcome = run_l1(episode, client=_client(retry_state), video_id=video_id)

    assert set(retry_state.calls) == {"EP1-S2", "EP1-S3"}
    assert [card.scene_id for card in outcome.cards] == [
        "EP1-S1",
        "EP1-S2",
        "EP1-S3",
    ]
    # 清理职责在 analyze_episode_layers，run_l1 结束后 checkpoint 仍保留
    assert checkpoint.is_file()


def test_analyze_episode_layers_clears_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video_id = 2
    _prepare_episode(video_id, scene_count=2)
    state = _State()
    _install_fake_llm(monkeypatch, state)
    video = SimpleNamespace(id=video_id, duration_s=8.0, title="", meta_json=None)

    result = analyze_mod.analyze_episode_layers(video, None)

    cards_dir = _cards_dir(video_id)
    assert (cards_dir / "l1.json").is_file()
    assert not _checkpoint_path(video_id).is_file()
    assert [card.scene_id for card in result["l1_outcome"].cards] == [
        "EP1-S1",
        "EP1-S2",
    ]


def test_checkpoint_fingerprint_mismatch_discarded() -> None:
    video_id = 3
    episode = _prepare_episode(video_id, scene_count=2)
    first_state = _State()
    run_l1(episode, client=_client(first_state), video_id=video_id)

    assert first_state.calls == ["EP1-S1", "EP1-S2"]
    assert _checkpoint_path(video_id).is_file()

    # 场景划分变化后旧 checkpoint 不能复用
    episodes_path = settings.data_dir / "work" / str(video_id) / "episodes.json"
    rewritten = json.loads(episodes_path.read_text(encoding="utf-8"))
    rewritten["scenes"][0]["id"] = "EP1-S9"
    episodes_path.write_text(
        json.dumps(rewritten, ensure_ascii=False), encoding="utf-8"
    )

    second_state = _State()
    outcome = run_l1(rewritten, client=_client(second_state), video_id=video_id)

    # 场景 id 已变，旧集合与当前集合本就不同；关键是当前所有场景都被重新调用
    assert set(second_state.calls) == {"EP1-S9", "EP1-S2"}
    assert [card.scene_id for card in outcome.cards] == ["EP1-S9", "EP1-S2"]


def test_review_notes_force_rerun_checkpointed_scene() -> None:
    video_id = 4
    episode = _prepare_episode(video_id, scene_count=2)
    first_state = _State()
    run_l1(episode, client=_client(first_state), video_id=video_id)
    assert first_state.calls == ["EP1-S1", "EP1-S2"]

    retry_state = _State()
    outcome = run_l1(
        episode,
        client=_client(retry_state),
        video_id=video_id,
        review_notes=[{"scene_id": "EP1-S1", "note": "重看"}],
    )

    assert retry_state.calls == ["EP1-S1"]
    assert [card.scene_id for card in outcome.cards] == ["EP1-S1", "EP1-S2"]


def test_corrupt_checkpoint_discarded() -> None:
    video_id = 5
    episode = _prepare_episode(video_id, scene_count=2)
    _cards_dir(video_id).mkdir(parents=True, exist_ok=True)
    _checkpoint_path(video_id).write_text('{"video_id": 123}', encoding="utf-8")

    state = _State()
    outcome = run_l1(episode, client=_client(state), video_id=video_id)

    assert state.calls == ["EP1-S1", "EP1-S2"]
    assert [card.scene_id for card in outcome.cards] == ["EP1-S1", "EP1-S2"]

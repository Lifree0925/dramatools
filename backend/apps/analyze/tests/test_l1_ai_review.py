"""L1 AI 审核复核：复核轮消息、成功清标记、失败与缺帧保留标记。"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze import l1_scene
from apps.analyze.pipeline.p2_analyze.provider import ConfigurationError
from apps.analyze.pipeline.p2_analyze.schemas import EvidenceRef, SceneCard
from core.config import settings
from core.tasks.review_gate import ReviewAborted


def _frame_name(index: int) -> str:
    return f"ep1_s{index}_0.jpg"


def _scene(index: int) -> dict:
    return {
        "id": f"EP1-S{index}",
        "start": float(index * 4),
        "end": float(index * 4 + 4),
        "subtitle": [],
        "asr_text": "",
        "frames": [_frame_name(index)],
    }


def _episode(count: int) -> dict:
    return {
        "ep": 1,
        "coverage_level": "low",
        "subtitle_sources": [],
        "asr_pending_review": False,
        "scenes": [_scene(index) for index in range(1, count + 1)],
    }


def _card(
    scene_id: str,
    *,
    review: bool,
    location: str = "客厅/白天",
) -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        who=["未知角色"] if review else ["角色A"],
        location=location,
        shot_type="中景",
        review=review,
        evidence=EvidenceRef(ep=1, t=(0.0, 4.0), frames=[_frame_name(1)]),
    )


def _write_frames(frames_dir: Path, indexes: list[int]) -> None:
    for index in indexes:
        (frames_dir / _frame_name(index)).write_bytes(b"fake-jpeg")


def test_ai_review_l1_reruns_only_flagged_cards_and_clears_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_frames(tmp_path, [1, 2])
    calls: list[tuple[int, str, list[dict]]] = []

    def fake_task(index, client, scene_id, messages, on_done=None):
        calls.append((index, scene_id, messages))
        # 复核轮仍返回 review=True，验证函数会强制清除标记
        return index, _card(scene_id, review=True, location="复核后客厅"), None

    monkeypatch.setattr(l1_scene, "_run_scene_task", fake_task)

    cards = [
        _card("EP1-S1", review=True, location="首轮误判"),
        _card("EP1-S2", review=False, location="首轮正常"),
    ]
    result, resolved, warnings = l1_scene.ai_review_l1(
        _episode(2),
        client=object(),
        video_id=7,
        frames_dir=tmp_path,
        cards=cards,
    )

    assert resolved == 1
    assert warnings == []
    assert [scene_id for _index, scene_id, _messages in calls] == ["EP1-S1"]
    assert calls[0][0] == 0
    instruction = calls[0][2][-1]
    assert instruction["role"] == "user"
    assert "AI 审核专员复核" in instruction["content"]
    assert "不要再次标红" in instruction["content"]
    assert [card.scene_id for card in result] == ["EP1-S1", "EP1-S2"]
    assert result[0].review is False
    assert result[0].location == "复核后客厅"
    assert result[1].location == "首轮正常"


def test_ai_review_l1_skips_when_no_flagged_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_task(*_args, **_kwargs):
        raise AssertionError("没有 review 卡时不应发起复核调用")

    monkeypatch.setattr(l1_scene, "_run_scene_task", unexpected_task)

    cards = [_card("EP1-S1", review=False)]
    result, resolved, warnings = l1_scene.ai_review_l1(
        _episode(1),
        client=object(),
        video_id=7,
        frames_dir=tmp_path,
        cards=cards,
    )

    assert result is cards
    assert resolved == 0
    assert warnings == []


def test_ai_review_l1_keeps_flag_and_warns_when_review_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_frames(tmp_path, [1])

    def failed_task(index, *_args, **_kwargs):
        return index, None, "模型超时"

    monkeypatch.setattr(l1_scene, "_run_scene_task", failed_task)

    original = _card("EP1-S1", review=True, location="首轮误判")
    result, resolved, warnings = l1_scene.ai_review_l1(
        _episode(1),
        client=object(),
        video_id=7,
        frames_dir=tmp_path,
        cards=[original],
    )

    assert resolved == 0
    assert result[0] is original
    assert result[0].review is True
    assert any(
        "EP1-S1 AI 复核失败，保留人工复核标记" in warning for warning in warnings
    )
    assert any("模型超时" in warning for warning in warnings)


def test_ai_review_l1_keeps_flag_when_review_frames_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_task(*_args, **_kwargs):
        raise AssertionError("缺帧时不应发起复核调用")

    monkeypatch.setattr(l1_scene, "_run_scene_task", unexpected_task)

    original = _card("EP1-S1", review=True)
    result, resolved, warnings = l1_scene.ai_review_l1(
        _episode(1),
        client=object(),
        video_id=7,
        frames_dir=tmp_path,
        cards=[original],
    )

    assert resolved == 0
    assert result[0] is original
    assert result[0].review is True
    assert warnings == ["EP1-S1 复核帧缺失，保留人工复核标记"]


class _ReviewLLMClient:
    """首轮 SceneCard 返回 review=True，复核轮返回已确认人物；其它模型不支持。"""

    def __init__(self, cfg=None) -> None:
        self.scene_calls = 0
        self.review_messages: list[list[dict]] = []

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        if model is SceneCard:
            self.scene_calls += 1
            if self.scene_calls == 1:
                return _card("EP1-S1", review=True, location="首轮误判")
            self.review_messages.append(messages)
            return _card("EP1-S1", review=False, location="复核后客厅")
        raise RuntimeError(f"测试未实现该图层：{model}")


def test_analyze_episode_layers_ai_reviews_flagged_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    work_dir = tmp_path / "work" / "7"
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True)
    episode = _episode(1)
    episode.update(
        {
            "duration": 4.0,
            "video_id": 7,
            "coverage": 0.3,
            "low_subtitle": True,
        }
    )
    (work_dir / "episodes.json").write_text(
        json.dumps(episode, ensure_ascii=False), encoding="utf-8"
    )
    _write_frames(frames_dir, [1])
    client = _ReviewLLMClient()
    # L2 不是本用例关注点，避免伪造整套文本层卡片。
    monkeypatch.setattr(analyze_mod, "run_l2", lambda *_args, **_kwargs: None)

    video = SimpleNamespace(id=7, title="复核样本", meta_json={})
    result = analyze_mod.analyze_episode_layers(
        video,
        None,
        client_l1=client,
        client_l2=object(),
    )

    assert client.scene_calls == 2
    assert client.review_messages
    assert "AI 审核专员复核" in client.review_messages[0][-1]["content"]
    cards = result["l1_outcome"].cards
    assert cards[0].review is False
    assert cards[0].location == "复核后客厅"

    payload = json.loads(
        (work_dir / "cards" / "l1.json").read_text(encoding="utf-8")
    )
    assert payload["cards"][0]["review"] is False
    assert payload["cards"][0]["location"] == "复核后客厅"


def test_ai_review_l1_propagates_abort(tmp_path: Path) -> None:
    abort_event = threading.Event()
    abort_event.set()
    with pytest.raises(ReviewAborted):
        l1_scene.ai_review_l1(
            _episode(1),
            client=object(),
            video_id=7,
            frames_dir=tmp_path,
            cards=[_card("EP1-S1", review=True)],
            abort_event=abort_event,
        )


def test_ai_review_l1_propagates_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_frames(tmp_path, [1])

    def config_failure(index, *_args, **_kwargs):
        raise ConfigurationError("未配置模型服务")

    monkeypatch.setattr(l1_scene, "_run_scene_task", config_failure)
    with pytest.raises(ConfigurationError):
        l1_scene.ai_review_l1(
            _episode(1),
            client=object(),
            video_id=7,
            frames_dir=tmp_path,
            cards=[_card("EP1-S1", review=True)],
        )

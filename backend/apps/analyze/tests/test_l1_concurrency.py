"""L1 场景级并发：固定 3 路、保序、失败隔离、取消中断与帧采样。"""

from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import l1_scene
from apps.analyze.pipeline.p2_analyze._llm import CardValidationError
from apps.analyze.pipeline.p2_analyze.provider import ProviderError
from apps.analyze.pipeline.p2_analyze.schemas import EvidenceRef, SceneCard
from core.tasks.review_gate import ReviewAborted

_SCENE_RE = re.compile(r"场景：(EP\d+-S\d+)")
_SCENE_SLEEP_SECONDS = 0.3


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
        "duration": float(count * 4),
        "coverage": 0.3,
        "coverage_level": "low",
        "subtitle_sources": [],
        "asr_pending_review": False,
        "low_subtitle": True,
        "scenes": [_scene(index) for index in range(1, count + 1)],
    }


def _write_frames(frames_dir: Path, indices: list[int]) -> None:
    for index in indices:
        (frames_dir / _frame_name(index)).write_bytes(b"fake-jpeg")


def _scene_card(scene_id: str, frames: list[str] | None = None) -> SceneCard:
    index = int(scene_id.rsplit("S", 1)[1])
    return SceneCard(
        scene_id=scene_id,
        shot_type="中景",
        evidence=EvidenceRef(
            ep=1,
            t=(float(index * 4), float(index * 4 + 4)),
            frames=frames or [_frame_name(index)],
        ),
    )


def _scene_id_from(messages: list[dict]) -> str:
    for part in messages[-1]["content"]:
        if part.get("type") == "text":
            match = _SCENE_RE.search(part["text"])
            if match:
                return match.group(1)
    raise AssertionError("L1 消息中未找到场景 ID")


class _MockSceneClient:
    """按场景 ID 返回卡片或抛错，并记录同时在跑的调用数。"""

    def __init__(
        self,
        *,
        delays: dict[str, float] | None = None,
        failures: dict[str, Exception] | None = None,
    ) -> None:
        self.delays = delays or {}
        self.failures = failures or {}
        self.finished: list[str] = []
        self.peak = 0
        self._active = 0
        self._lock = threading.Lock()

    def chat_json(self, messages, model, temperature=0.0, **kwargs):
        scene_id = _scene_id_from(messages)
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
        try:
            time.sleep(self.delays.get(scene_id, 0.0))
            failure = self.failures.get(scene_id)
            if failure is not None:
                raise failure
            return _scene_card(scene_id)
        finally:
            with self._lock:
                self._active -= 1
                self.finished.append(scene_id)


def _run(tmp_path: Path, episode: dict, client, **kwargs):
    return l1_scene.run_l1(
        episode,
        client=client,
        video_id=7,
        frames_dir=tmp_path,
        **kwargs,
    )


def test_run_l1_preserves_order_when_calls_finish_out_of_order(
    tmp_path: Path,
) -> None:
    _write_frames(tmp_path, [1, 2, 3])
    # 越靠前的场景越慢，保证完成顺序与输入顺序相反
    client = _MockSceneClient(
        delays={"EP1-S1": 0.24, "EP1-S2": 0.16, "EP1-S3": 0.08}
    )

    outcome = _run(tmp_path, _episode(3), client)

    assert outcome.skipped is False
    assert [card.scene_id for card in outcome.cards] == [
        "EP1-S1",
        "EP1-S2",
        "EP1-S3",
    ]
    # 先证明完成顺序确实被打乱，否则这条测试没有覆盖到保序逻辑
    assert client.finished[0] == "EP1-S3"
    assert client.finished[-1] == "EP1-S1"


@pytest.mark.parametrize(
    "failure",
    [
        ProviderError("模型服务返回 HTTP 400：image unsupported"),
        CardValidationError("EP1-S2 场景卡 输出校验失败（已重试 1 次）"),
        # 非模型层的未知异常同样只影响单场景，不能拖垮整集
        RuntimeError("意外的响应解析错误"),
    ],
)
def test_run_l1_skips_failed_scene_and_keeps_others(
    tmp_path: Path, failure: Exception
) -> None:
    _write_frames(tmp_path, [1, 2, 3, 4])
    client = _MockSceneClient(failures={"EP1-S2": failure})

    outcome = _run(tmp_path, _episode(4), client)

    assert outcome.skipped is False
    assert [card.scene_id for card in outcome.cards] == ["EP1-S1", "EP1-S3", "EP1-S4"]
    assert any("EP1-S2 L1 失败已跳过" in warning for warning in outcome.warnings)


def test_run_l1_first_scene_failure_skips_whole_episode(tmp_path: Path) -> None:
    _write_frames(tmp_path, [1, 2, 3])
    # 首场景失败、后续场景成功：串行版在首卡失败时整体跳过，并发版必须等价
    client = _MockSceneClient(
        failures={"EP1-S1": ProviderError("model does not support image_url")}
    )

    outcome = _run(tmp_path, _episode(3), client)

    assert outcome.skipped is True
    assert outcome.cards == []
    assert "视觉模型不可用" in outcome.reason


def test_run_l1_all_scenes_failure_skips_whole_episode(tmp_path: Path) -> None:
    _write_frames(tmp_path, [1, 2, 3])
    client = _MockSceneClient(
        failures={f"EP1-S{index}": ProviderError("boom") for index in range(1, 4)}
    )

    outcome = _run(tmp_path, _episode(3), client)

    assert outcome.skipped is True
    assert outcome.cards == []
    assert "视觉模型不可用" in outcome.reason


def test_run_l1_caps_scene_concurrency_at_three(tmp_path: Path) -> None:
    scene_count = 8
    _write_frames(tmp_path, list(range(1, scene_count + 1)))
    client = _MockSceneClient(
        delays={
            f"EP1-S{index}": _SCENE_SLEEP_SECONDS
            for index in range(1, scene_count + 1)
        }
    )

    started = time.monotonic()
    outcome = _run(tmp_path, _episode(scene_count), client)
    elapsed = time.monotonic() - started

    serial_estimate = scene_count * _SCENE_SLEEP_SECONDS
    assert len(outcome.cards) == scene_count
    # 固定 3 路上限：第 4 个场景必须等前面的调用结束才能开始
    assert client.peak == 3
    assert elapsed < serial_estimate / 2


def test_run_l1_single_scene_does_not_start_thread_pool(tmp_path: Path) -> None:
    _write_frames(tmp_path, [1])
    client = _MockSceneClient()

    outcome = _run(tmp_path, _episode(1), client)

    assert client.peak == 1
    assert [card.scene_id for card in outcome.cards] == ["EP1-S1"]


def test_run_l1_missing_frames_warning_keeps_other_scenes(tmp_path: Path) -> None:
    _write_frames(tmp_path, [1, 3])
    episode = _episode(3)
    episode["scenes"][1]["frames"] = ["missing.jpg"]
    client = _MockSceneClient()

    outcome = _run(tmp_path, episode, client)

    assert outcome.skipped is False
    assert [card.scene_id for card in outcome.cards] == ["EP1-S1", "EP1-S3"]
    assert any("EP1-S2 缺少帧文件" in warning for warning in outcome.warnings)
    assert any("EP1-S2 无可用帧" in warning for warning in outcome.warnings)


def test_on_scene_done_counts_every_scene_under_concurrency(tmp_path: Path) -> None:
    scene_count = 6
    _write_frames(tmp_path, list(range(1, scene_count + 1)))
    client = _MockSceneClient(
        delays={
            f"EP1-S{index}": 0.02 * (scene_count - index)
            for index in range(1, scene_count + 1)
        }
    )
    events: list[tuple[int, int]] = []
    events_lock = threading.Lock()

    def _on_done(done: int, total: int) -> None:
        with events_lock:
            events.append((done, total))

    outcome = _run(
        tmp_path, _episode(scene_count), client, on_scene_done=_on_done
    )

    assert len(outcome.cards) == scene_count
    # 完成顺序可以乱，但计数必须从 1 连续到 total，且回调被串行化
    assert [done for done, _total in events] == list(range(1, scene_count + 1))
    assert {total for _done, total in events} == {scene_count}


def test_run_l1_aborts_promptly_on_review_aborted(tmp_path: Path) -> None:
    scene_count = 6
    _write_frames(tmp_path, list(range(1, scene_count + 1)))
    release = threading.Event()
    started: list[str] = []
    started_lock = threading.Lock()

    class AbortClient:
        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            scene_id = _scene_id_from(messages)
            if scene_id == "EP1-S1":
                raise ReviewAborted()
            with started_lock:
                started.append(scene_id)
            # 其余场景模拟长耗时模型调用；若取消没有及时中断，
            # run_l1 会一直等到这里的超时。
            release.wait(1.5)
            return _scene_card(scene_id)

    aborted_at = time.monotonic()
    try:
        with pytest.raises(ReviewAborted):
            l1_scene.run_l1(
                _episode(scene_count),
                client=AbortClient(),
                video_id=7,
                frames_dir=tmp_path,
            )
    finally:
        release.set()
    elapsed = time.monotonic() - aborted_at

    # 必须立即抛回而不是等正在跑的场景结束（旧实现会等满 1.5s）
    assert elapsed < 0.8
    with started_lock:
        assert "EP1-S1" not in started


@pytest.mark.parametrize(
    ("frame_count", "expected_indexes"),
    [
        (5, (0, 2, 4)),
        (4, (0, 2, 3)),
        (3, (0, 1, 2)),
    ],
)
def test_run_l1_sends_only_first_middle_last_frames(
    tmp_path: Path, frame_count: int, expected_indexes: tuple[int, ...]
) -> None:
    names = [f"ep1_s1_{index}.jpg" for index in range(frame_count)]
    for name in names:
        (tmp_path / name).write_bytes(b"fake-jpeg")
    episode = _episode(1)
    episode["scenes"][0]["frames"] = names
    captured: dict[str, list[dict]] = {}

    class RecordingClient:
        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            captured["messages"] = messages
            return _scene_card("EP1-S1", [names[0]])

    outcome = _run(tmp_path, episode, RecordingClient())

    assert outcome.skipped is False
    scene_content = captured["messages"][-1]["content"]
    image_count = sum(1 for part in scene_content if part.get("type") == "image_url")
    assert image_count == l1_scene.MAX_L1_FRAMES_PER_SCENE
    text = "\n".join(
        part["text"] for part in scene_content if part.get("type") == "text"
    )
    for index in expected_indexes:
        assert names[index] in text
    for index in range(frame_count):
        if index not in expected_indexes:
            assert names[index] not in text


def test_load_scene_frames_without_selection_keeps_all_planned_frames(
    tmp_path: Path,
) -> None:
    """锚点采样仍读取 P1 的全部计划帧，精简只作用于 L1 送模型。"""

    names = [f"anchor_{index}.jpg" for index in range(5)]
    for name in names:
        (tmp_path / name).write_bytes(b"fake-jpeg")

    frames, missing = l1_scene.load_scene_frames({"frames": names}, tmp_path)

    assert [name for name, _data_url in frames] == names
    assert missing == []

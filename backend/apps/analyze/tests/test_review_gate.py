"""锚点确认闸门单测：放行、取消中止与负载清理。"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from core.config import settings
from core.tasks.review_gate import ReviewAborted, ReviewGate


def _wait_for_payload(gate: ReviewGate, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = gate.snapshot()
        if payload is not None:
            return payload
        time.sleep(0.01)
    raise AssertionError("等待闸门负载超时")


def _start_request(gate: ReviewGate, payload: dict, errors: list[BaseException]) -> threading.Thread:
    def _target() -> None:
        try:
            gate.request(payload)
        except BaseException as exc:  # noqa: BLE001 测试需要捕获线程内异常
            errors.append(exc)

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread


def test_review_gate_resume_releases_waiter() -> None:
    gate = ReviewGate()
    errors: list[BaseException] = []
    payload = {"kind": "anchors", "ep": 2, "anchors": [{"char_key": "角色A"}]}

    thread = _start_request(gate, payload, errors)
    assert _wait_for_payload(gate) == payload

    gate.resume()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert errors == []
    # 放行后负载必须清空，避免 Worker 把旧锚点当成新的待确认请求
    assert gate.snapshot() is None


def test_review_gate_abort_raises_review_aborted() -> None:
    gate = ReviewGate()
    errors: list[BaseException] = []

    thread = _start_request(gate, {"kind": "anchors", "ep": 1}, errors)
    _wait_for_payload(gate)

    # 取消时先 abort 再 resume，等待方也必须抛异常而不是继续拆解
    gate.abort()
    gate.resume()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], ReviewAborted)
    assert gate.snapshot() is None


def test_review_aborted_breaks_out_of_l1_fallback(monkeypatch, tmp_path: Path) -> None:
    """取消必须中断整集拆解，不能被 L1 的通用异常兜底降级后继续跑 L2。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    work = tmp_path / "work" / "1"
    work.mkdir(parents=True)
    (work / "episodes.json").write_text(
        json.dumps({"ep": 1, "scenes": [], "coverage_level": "high"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(analyze_mod, "resolve_layer", lambda db, layer: object())
    monkeypatch.setattr(analyze_mod, "LLMClient", lambda cfg: object())
    monkeypatch.setattr(
        analyze_mod,
        "_build_l1_anchors",
        lambda *args, **kwargs: (
            [],
            [{"char_key": "角色A", "desc": "卷发", "ref_frame": "f.jpg"}],
        ),
    )

    def _should_not_run(*args, **kwargs):
        raise AssertionError("确认中止后不应继续调用 L1")

    monkeypatch.setattr(analyze_mod, "run_l1", _should_not_run)
    monkeypatch.setattr(analyze_mod, "run_l2", _should_not_run)

    class _SettingsDb:
        def get(self, entity, ident=None, **kwargs):
            return SimpleNamespace(anchor_review=True)

    gate = ReviewGate()
    gate.abort()
    progress: list[dict] = []

    with pytest.raises(ReviewAborted):
        analyze_mod.analyze_episode_layers(
            SimpleNamespace(id=1, title="测试", meta_json={}),
            _SettingsDb(),
            progress=lambda **fields: progress.append(fields),
            review_gate=gate,
        )

    # 暂停前已上报锚点提取阶段，说明确实走到确认点才被取消
    assert progress[0]["phase"] == "anchors"


def test_review_gate_snapshot_is_copy() -> None:
    gate = ReviewGate()
    errors: list[BaseException] = []

    thread = _start_request(gate, {"kind": "anchors", "anchors": [{"char_key": "角色A"}]}, errors)
    payload = _wait_for_payload(gate)
    payload["anchors"].append({"char_key": "角色B"})
    # 调用方修改快照不能污染闸门内部状态
    assert gate.snapshot()["anchors"] == [{"char_key": "角色A"}]

    gate.resume()
    thread.join(timeout=2.0)
    assert errors == []

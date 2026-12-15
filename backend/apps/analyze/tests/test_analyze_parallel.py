"""多集并行编排：Phase A 锚点归一、Phase B/C 全局并发、取消与降级。"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze.analyze_project import (
    GLOBAL_L1_WORKERS,
    analyze_project,
    project_cards_dir,
)
from apps.analyze.pipeline.p2_analyze.char_anchors import (
    AnchorLibrary,
    ReconcileResult,
    _reconcile_renames,
    load_registry,
    registry_path,
)
from apps.analyze.pipeline.p2_analyze.provider import ProviderError
from apps.analyze.pipeline.p2_analyze.schemas import (
    ArcCard,
    Beat,
    BorrowItem,
    DebtItem,
    DebtSugarNet,
    EndingHook,
    EpisodeCard,
    EpisodeEmotion,
    EstablishedAt,
    EvidenceRef,
    HookAnalysis,
    HookSample,
    OnScreenText,
    SceneCard,
    ShowCard,
)
from core.config import settings
from core.database import Base, make_engine
from core.tasks.review_gate import ReviewAborted
from core.tasks.snapshot import SnapshotSettingsSession

# ---------- fixture ----------


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'parallel.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.delenv("DT_L1_WORKERS", raising=False)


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


def _arc_card() -> ArcCard:
    return ArcCard(
        debts=[
            DebtItem(
                content="角色A欠角色B一个解释",
                established_at=EstablishedAt(ep=1, t=2.0),
                witnesses=["角色B"],
                escalations=[],
                expected_payoff_episode=2,
            )
        ],
        info_gaps=[],
        villain_escalations=[],
        victory_rhythm=[],
        partial=False,
    )


def _show_card() -> ShowCard:
    return ShowCard(
        engines=[{"engine": "虐恋", "evidence_eps": [1, 2]}],
        hook_analysis=HookAnalysis(
            per_episode=[
                HookSample(ep=1, category="危机", strength=4),
                HookSample(ep=2, category="危机", strength=5),
            ],
            intensity_curve_note="两集悬念强度从 4 升到 5。",
        ),
        hook_distribution={"危机": 2},
        hook_distribution_note="",
        borrow_checklist=[
            BorrowItem(
                q_no=9,
                question="集末钩子怎么留",
                answer="在两集误会最深时切断。",
                evidence=_evidence(1),
            )
        ],
        partial=False,
    )


# ---------- 假模型 ----------


class _State:
    def __init__(self) -> None:
        self.anchors_by_ep: dict[int, list[dict]] = {}
        self.reconcile_result: dict = {"merges": []}
        self.reconcile_error: Exception | None = None
        self.scene_delay = 0.0
        self.abort_ep: int | None = None
        self.fail_scene_ep: int | None = None
        self.calls: list[str] = []
        self.lock = threading.Lock()
        self.active_scenes = 0
        self.peak_scenes = 0
        self.l1_prompts: list[tuple[int, list[dict]]] = []
        self.arc_prompts: list[list[dict]] = []
        self.review_requests: list[dict] = []


def _anchor_ep(messages: list[dict]) -> int:
    content = messages[1]["content"]
    text = content[0]["text"] if isinstance(content, list) else str(content)
    match = re.search(r"集号：(\d+)", text)
    return int(match.group(1)) if match else 1


def _scene_from(messages: list[dict]) -> tuple[str, int]:
    content = messages[-1]["content"]
    text = (
        content
        if isinstance(content, str)
        else "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    )
    scene_match = re.search(r"场景：(EP\d+-S\d+)", text)
    ep_match = re.search(r"集号：(\d+)", text)
    return (
        scene_match.group(1) if scene_match else "EP1-S1",
        int(ep_match.group(1)) if ep_match else 1,
    )


def _install_fake_llm(monkeypatch: pytest.MonkeyPatch, state: _State) -> None:
    class FakeLLMClient:
        def __init__(self, cfg, **kwargs) -> None:
            self.layer = getattr(cfg, "layer", "")

        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            state.calls.append(model.__name__)
            if model is AnchorLibrary:
                return state.anchors_by_ep.get(_anchor_ep(messages), [])
            if model is ReconcileResult:
                if state.reconcile_error is not None:
                    raise state.reconcile_error
                return state.reconcile_result
            if model is SceneCard:
                scene_id, ep = _scene_from(messages)
                state.l1_prompts.append((ep, messages))
                with state.lock:
                    state.active_scenes += 1
                    state.peak_scenes = max(state.peak_scenes, state.active_scenes)
                try:
                    if state.abort_ep == ep:
                        raise ReviewAborted()
                    if state.fail_scene_ep == ep:
                        raise ProviderError(f"模拟 EP{ep} 视觉调用失败")
                    if state.scene_delay:
                        time.sleep(state.scene_delay)
                    return _scene_card(scene_id, ep)
                finally:
                    with state.lock:
                        state.active_scenes -= 1
            if model is EpisodeCard:
                match = re.search(r'"ep":\s*(\d+)', messages[1]["content"])
                return _episode_card(int(match.group(1)) if match else 1)
            if model is ArcCard:
                state.arc_prompts.append(messages)
                return _arc_card()
            if model is ShowCard:
                return _show_card()
            raise AssertionError(f"未知卡片类型：{model}")

    monkeypatch.setattr(
        analyze_mod, "resolve_layer", lambda _db, layer: SimpleNamespace(layer=layer)
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", FakeLLMClient)


# ---------- 项目数据 ----------


def _create_project(engine, ep_count: int) -> tuple[int, list[int]]:
    with Session(engine) as db:
        project = Project(title="并行测试剧")
        db.add(project)
        db.flush()
        for ep in range(1, ep_count + 1):
            db.add(
                Video(
                    title=f"第 {ep} 集",
                    status="preprocessed",
                    duration_s=20.0,
                    project_id=project.id,
                    ep_no=ep,
                )
            )
        db.commit()
        video_ids = list(
            db.execute(
                select(Video.id)
                .where(Video.project_id == project.id)
                .order_by(Video.ep_no)
            ).scalars()
        )
        return project.id, video_ids


def _prepare_episode(video_id: int, scene_count: int = 1) -> None:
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


def _project(engine, project_id: int) -> Project:
    with Session(engine) as db:
        project = db.get(Project, project_id)
        assert project is not None
        return project


def _run(engine, project_id: int, snapshot: dict | None = None, **kwargs):
    with Session(engine) as db:
        return analyze_project(
            db.get(Project, project_id),
            db,
            SnapshotSettingsSession(snapshot or {}),
            **kwargs,
        )


def _anchor(ep: int, char_key: str = "角色A", desc: str = "短发女生，深色外套") -> dict:
    return {
        "char_key": char_key,
        "desc": desc,
        "ref_frame": "ep1_s1_0.jpg",
    }


# ---------- 并行结构 ----------


def test_parallel_project_output_matches_serial_structure(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 3)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=2)
    state = _State()
    state.anchors_by_ep = {ep: [_anchor(ep)] for ep in (1, 2, 3)}
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    assert summary == {
        "project_id": project_id,
        "ep_count": 3,
        "l1_count": 6,
        "l2_count": 3,
        "l3": True,
        "l4": True,
        "errors": [],
        "warnings": [],
        "partial": False,
    }
    for ep, video_id in enumerate(video_ids, start=1):
        cards_dir = settings.data_dir / "work" / str(video_id) / "cards"
        assert json.loads((cards_dir / "l2.json").read_text(encoding="utf-8"))["ep"] == ep
        l1 = json.loads((cards_dir / "l1.json").read_text(encoding="utf-8"))
        assert [card["scene_id"] for card in l1["cards"]] == [
            f"EP{ep}-S1",
            f"EP{ep}-S2",
        ]
    # L3/L4 在全部集完成后照旧执行，且输入按集号顺序
    assert (project_cards_dir(project_id) / "l3.json").is_file()
    assert (project_cards_dir(project_id) / "l4.json").is_file()
    assert len(state.arc_prompts) == 1
    prompt = state.arc_prompts[0][1]["content"]
    assert prompt.index('"ep": 1') < prompt.index('"ep": 2') < prompt.index('"ep": 3')
    assert "EP1：角色A" in prompt
    assert "EP3：角色A" in prompt


def test_resumed_episode_skips_anchor_and_l1(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 2)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=1)
    # 第一集已是完整续跑产物：集卡 + 锚点缓存 + L1 卡
    first_work = settings.data_dir / "work" / str(video_ids[0])
    (first_work / "char_anchors.json").write_text(
        json.dumps(
            {"video_id": video_ids[0], "ep": 1, "anchors": [_anchor(1)]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cards_dir = first_work / "cards"
    cards_dir.mkdir(parents=True)
    (cards_dir / "l2.json").write_text(
        json.dumps(_episode_card(1).model_dump(mode="json"), ensure_ascii=False),
        encoding="utf-8",
    )
    (cards_dir / "l1.json").write_text(
        json.dumps(
            {"video_id": video_ids[0], "ep": 1, "cards": [], "skipped": True},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = _State()
    state.anchors_by_ep = {2: [_anchor(2)]}
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    assert summary["l2_count"] == 2
    assert state.calls.count("AnchorLibrary") == 1
    assert state.calls.count("SceneCard") == 1
    assert state.calls.count("EpisodeCard") == 1
    # 续跑集的身份来自缓存锚点，待拆解集仍能复用
    registry = load_registry(registry_path(project_id))
    assert [item["char_key"] for item in registry["characters"]] == ["角色A"]
    assert [
        (item["video_id"], item["ep_no"])
        for item in registry["characters"][0]["appearances"]
    ] == [(video_ids[0], 1), (video_ids[1], 2)]


# ---------- 跨集归一 ----------


def test_reconcile_renames_anchors_and_registry(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 2)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=1)
    state = _State()
    state.anchors_by_ep = {
        1: [_anchor(1, "角色A", "红裙女生")],
        2: [_anchor(2, "角色B", "红裙长发女生")],
    }
    state.reconcile_result = {
        "merges": [
            {
                "keep_key": "角色B",
                "keep_desc": "红裙长发女生",
                "drop_keys": ["角色A"],
            }
        ]
    }
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    assert summary["errors"] == []
    registry = load_registry(registry_path(project_id))
    assert [item["char_key"] for item in registry["characters"]] == ["角色B"]
    assert [
        (item["video_id"], item["ep_no"])
        for item in registry["characters"][0]["appearances"]
    ] == [(video_ids[0], 1), (video_ids[1], 2)]
    # L1 提示词必须使用归一直后的角色键，不能残留被合并掉的旧键
    for _ep, messages in state.l1_prompts:
        text = json.dumps(messages, ensure_ascii=False)
        assert "角色B" in text
        assert "- 角色A =" not in text and "角色A = " not in text


def test_reconcile_rejects_merge_when_key_is_inconsistent() -> None:
    # 同一个键在不同集已指向不同人物；全局改名会把错误扩散到所有集。
    renames = _reconcile_renames(
        [{"keep_key": "角色C", "keep_desc": "长发男", "drop_keys": ["角色A"]}],
        {"角色A": "新娘", "角色C": "长发男"},
        {
            "角色A": ["穿白色婚纱的新娘", "留络腮胡的长发男人"],
            "角色C": ["留络腮胡的长发男人"],
        },
    )
    assert renames == {}


def test_reconcile_failure_falls_back_to_original_keys(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 2)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=1)
    state = _State()
    state.anchors_by_ep = {
        1: [_anchor(1, "角色A")],
        2: [_anchor(2, "角色B")],
    }
    state.reconcile_error = ProviderError("模拟归一失败")
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    # 归一失败只降级为原键合并，不进入用户可见 warnings
    assert summary["errors"] == []
    assert summary["warnings"] == []
    registry = load_registry(registry_path(project_id))
    assert sorted(item["char_key"] for item in registry["characters"]) == [
        "角色A",
        "角色B",
    ]
    assert state.calls.count("ReconcileResult") == 1


def test_single_episode_failure_does_not_block_others(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 3)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=1)
    state = _State()
    state.anchors_by_ep = {ep: [_anchor(ep)] for ep in (1, 2, 3)}
    state.fail_scene_ep = 2
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    # EP2 的 L1 视觉失败只降级本集；无台词导致 L2 也失败，其它集照常产出
    assert summary["l2_count"] == 2
    assert any(
        item["layer"] == "L2" and item["kind"] == "input"
        for item in summary["errors"]
    )
    assert any(warning.startswith("EP2 未产出集卡") for warning in summary["warnings"])
    for ep, video_id in ((1, video_ids[0]), (3, video_ids[2])):
        cards_dir = settings.data_dir / "work" / str(video_id) / "cards"
        assert json.loads((cards_dir / "l2.json").read_text(encoding="utf-8"))["ep"] == ep
    assert not (
        settings.data_dir / "work" / str(video_ids[1]) / "cards" / "l2.json"
    ).is_file()


# ---------- 取消与并发 ----------


def test_review_aborted_propagates_from_scene_worker(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 2)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=2)
    state = _State()
    state.anchors_by_ep = {1: [_anchor(1)], 2: [_anchor(2)]}
    state.abort_ep = 1
    state.scene_delay = 0.01
    _install_fake_llm(monkeypatch, state)

    with pytest.raises(ReviewAborted):
        _run(engine, project_id)


def test_global_scene_pool_caps_concurrency(engine, monkeypatch) -> None:
    monkeypatch.setenv("DT_L1_WORKERS", "3")
    project_id, video_ids = _create_project(engine, 3)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=4)
    state = _State()
    state.anchors_by_ep = {ep: [_anchor(ep)] for ep in (1, 2, 3)}
    state.scene_delay = 0.05
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    assert GLOBAL_L1_WORKERS == 8
    assert summary["l2_count"] == 3
    # 12 个场景共享 3 路执行器：并发调用数不能超过配置上限
    assert state.peak_scenes == 3


def test_more_episodes_than_workers_complete_without_deadlock(engine, monkeypatch) -> None:
    """集任务与场景任务分池：集数超过池大小时，排队集不能占死场景执行器。"""

    monkeypatch.setenv("DT_L1_WORKERS", "2")
    project_id, video_ids = _create_project(engine, 6)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=2)
    state = _State()
    state.anchors_by_ep = {ep: [_anchor(ep)] for ep in range(1, 7)}
    state.scene_delay = 0.01
    _install_fake_llm(monkeypatch, state)

    summary = _run(engine, project_id)

    assert summary["l2_count"] == 6
    assert state.peak_scenes <= 2


def test_anchor_review_drains_in_episode_order(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine, 3)
    for video_id in video_ids:
        _prepare_episode(video_id, scene_count=1)
    state = _State()
    state.anchors_by_ep = {ep: [_anchor(ep)] for ep in (1, 2, 3)}
    _install_fake_llm(monkeypatch, state)

    class RecordingGate:
        def request(self, payload: dict) -> None:
            state.review_requests.append(payload)

    summary = _run(
        engine,
        project_id,
        snapshot={"anchor_review": True},
        review_gate=RecordingGate(),
    )

    assert summary["l2_count"] == 3
    # 并行提取完成顺序不保证，确认点仍必须按集号串行推进
    assert [payload["ep"] for payload in state.review_requests] == [1, 2, 3]
    assert all(payload["kind"] == "anchors" for payload in state.review_requests)

"""批 2 多集编排单测：项目级 L3/L4 聚合、断点续跑、渲染与入库。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import projects as projects_api
from apps.analyze.api import reports as reports_api
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze.analyze_project import (
    analyze_project,
    project_cards_dir,
)
from apps.analyze.pipeline.p2_analyze.char_anchors import AnchorLibrary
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
from apps.analyze.pipeline.p3_render.render import render_project_report
from apps.analyze.pipeline.p4_library.library import build_show
from core.api import tasks as tasks_api
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.settings import ModelSettings
from core.models.task import Task
from core.services import secret_store
from core.tasks.snapshot import SnapshotSettingsSession, capture_model_snapshot
from core.tasks.worker import TaskWorker

# ---------- 固定 fixture ----------


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'project_analyze.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # 报告渲染单测不依赖内网榜单，简介走元数据/「未公开」兜底。
    monkeypatch.setattr(settings, "ranking_api_base", "")


def _evidence(ep: int = 1) -> EvidenceRef:
    return EvidenceRef(ep=ep, t=(0.0, 4.0), frames=[f"ep{ep}_s1_0.jpg"])


def _scene_card(scene_id: str = "EP1-S1", ep: int = 1) -> SceneCard:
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


def _install_fake_llm(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[str],
    *,
    fail_model: type | None = None,
    anchor_prompts: list[str] | None = None,
    l34_prompts: list[tuple[str, str]] | None = None,
    ai_issues: list[dict] | None = None,
    repaired_show_note: str = "",
    scene_who: list[str] | None = None,
) -> None:
    class FakeLLMClient:
        def __init__(self, cfg, **kwargs) -> None:
            self.layer = getattr(cfg, "layer", "")

        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            calls.append(model.__name__)
            if model is AnchorLibrary and anchor_prompts is not None:
                anchor_prompts.append(
                    json.dumps(messages[1]["content"], ensure_ascii=False)
                )
            if model in (ArcCard, ShowCard) and l34_prompts is not None:
                l34_prompts.append(
                    (model.__name__, json.dumps(messages, ensure_ascii=False))
                )
            if fail_model is not None and model is fail_model:
                raise ProviderError(f"模拟 {model.__name__} 调用失败")
            if model.__name__ == "AiReviewResult":
                return {"issues": ai_issues or []}
            if model is AnchorLibrary:
                return [
                    {
                        "char_key": "角色A",
                        "desc": "短发男生，深色外套",
                        "ref_frame": "ep1_s1_0.jpg",
                    }
                ]
            if model is SceneCard:
                # L1 消息末尾才是本场景帧与提示；参照图消息可能排在其前
                user_content = messages[-1]["content"]
                text = (
                    user_content
                    if isinstance(user_content, str)
                    else "".join(
                        part.get("text", "")
                        for part in user_content
                        if isinstance(part, dict)
                    )
                )
                scene_match = re.search(r"场景：(EP\d+-S\d+)", text)
                ep_match = re.search(r"集号：(\d+)", text)
                card = _scene_card(
                    scene_match.group(1) if scene_match else "EP1-S1",
                    int(ep_match.group(1)) if ep_match else 1,
                )
                if scene_who is not None:
                    card = card.model_copy(update={"who": scene_who})
                return card
            if model is EpisodeCard:
                match = re.search(r'"ep":\s*(\d+)', messages[1]["content"])
                return _episode_card(int(match.group(1)) if match else 1)
            if model is ArcCard:
                return _arc_card()
            if model is ShowCard:
                card = _show_card()
                if repaired_show_note and any(
                    "AI 预审发现以下问题" in str(message.get("content"))
                    for message in messages
                ):
                    card = card.model_copy(
                        update={"hook_distribution_note": repaired_show_note}
                    )
                return card
            raise AssertionError(f"未知卡片类型：{model}")

    monkeypatch.setattr(
        analyze_mod, "resolve_layer", lambda _db, layer: SimpleNamespace(layer=layer)
    )
    monkeypatch.setattr(analyze_mod, "LLMClient", FakeLLMClient)


# ---------- 项目/集数据构造 ----------


def _create_project(engine, ep_count: int = 2) -> tuple[int, list[int]]:
    with Session(engine) as db:
        project = Project(title="双集测试剧")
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


def _prepare_episode(video_id: int, ep: int) -> None:
    """模拟 P1 实际产物：单集视角固定 EP1，集号由项目编排层覆写。"""

    work_dir = settings.data_dir / "work" / str(video_id)
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    (frames_dir / "ep1_s1_0.jpg").write_bytes(b"fake-jpeg")
    payload = {
        "ep": 1,
        "duration": 20.0,
        "coverage": 0.9,
        "coverage_level": "high",
        "subtitle_sources": ["cc"],
        "asr_pending_review": False,
        "low_subtitle": False,
        "scenes": [
            {
                "id": "EP1-S1",
                "start": 0.0,
                "end": 10.0,
                "subtitle": ["台词一"],
                "asr_text": "",
                "frames": ["ep1_s1_0.jpg"],
            }
        ],
    }
    (work_dir / "episodes.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _project(engine, project_id: int) -> Project:
    with Session(engine) as db:
        project = db.get(Project, project_id)
        assert project is not None
        return project


# ---------- analyze_project ----------


def test_analyze_project_runs_episodes_and_aggregates(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)

    with Session(engine) as db:
        summary = analyze_project(
            db.get(Project, project_id), db, SnapshotSettingsSession({})
        )

    assert summary == {
        "project_id": project_id,
        "ep_count": 2,
        "l1_count": 2,
        "l2_count": 2,
        "l3": True,
        "l4": True,
        "errors": [],
        "warnings": [],
        "partial": False,
    }
    # 逐集 L1/L2 仍落在单集工作目录，与单集链路一致
    for ep, video_id in enumerate(video_ids, start=1):
        cards_dir = settings.data_dir / "work" / str(video_id) / "cards"
        l2 = json.loads((cards_dir / "l2.json").read_text(encoding="utf-8"))
        assert l2["ep"] == ep
        assert (cards_dir / "l1.json").is_file()

    cards_dir = project_cards_dir(project_id)
    l3 = json.loads((cards_dir / "l3.json").read_text(encoding="utf-8"))
    l4 = json.loads((cards_dir / "l4.json").read_text(encoding="utf-8"))
    # 两集样本不再走单集降级，聚合卡必须是 partial=false
    assert l3["partial"] is False
    assert l4["partial"] is False
    assert l4["hook_distribution"]["危机"] == 2
    assert calls.count("EpisodeCard") == 2
    assert calls.count("ArcCard") == 1
    assert calls.count("ShowCard") == 1


def test_project_episode_numbering_stays_consistent_with_episodes_json(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    # P1 对每集都写本集视角的 EP1，项目集号只能由编排层覆写
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    _install_fake_llm(monkeypatch, [])

    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    for ep, video_id in enumerate(video_ids, start=1):
        work = settings.data_dir / "work" / str(video_id)
        episodes = json.loads((work / "episodes.json").read_text(encoding="utf-8"))
        l1 = json.loads((work / "cards" / "l1.json").read_text(encoding="utf-8"))
        assert episodes["ep"] == ep
        assert [scene["id"] for scene in episodes["scenes"]] == [f"EP{ep}-S1"]
        # 前端按 scene_id 关联 episodes 的帧列表，两侧 ID 必须逐项一致
        assert [card["scene_id"] for card in l1["cards"]] == [
            scene["id"] for scene in episodes["scenes"]
        ]


def test_analyze_project_realigns_legacy_episodes_json_on_resume(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    # 模拟修复前的现网产物：集卡已是项目集号，episodes.json 仍是 EP1
    for video_id in video_ids:
        path = settings.data_dir / "work" / str(video_id) / "episodes.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["ep"] = 1
        for index, scene in enumerate(payload["scenes"], start=1):
            scene["id"] = f"EP1-S{index}"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    calls.clear()
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    # 续跑复用集卡不再调模型，但 episodes.json 必须按项目集号补正
    assert "EpisodeCard" not in calls
    for ep, video_id in enumerate(video_ids, start=1):
        path = settings.data_dir / "work" / str(video_id) / "episodes.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["ep"] == ep
        assert [scene["id"] for scene in payload["scenes"]] == [f"EP{ep}-S1"]


def test_project_l34_prompts_carry_l1_character_names(engine, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    l34_prompts: list[tuple[str, str]] = []
    _install_fake_llm(monkeypatch, [], l34_prompts=l34_prompts)

    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    by_model = dict(l34_prompts)
    # L3/L4 输入只有 L2 集卡，角色键必须由编排层从 L1 卡带过去
    assert "角色键集合" in by_model["ArcCard"]
    assert "EP1：角色A" in by_model["ArcCard"]
    assert "EP2：角色A" in by_model["ArcCard"]
    assert "角色键集合" in by_model["ShowCard"]
    assert "禁止「男生」「女生」「男主」「女主」" in by_model["ShowCard"]


def test_analyze_project_resumes_and_skips_completed_episodes(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)

    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))
    first_calls = list(calls)

    # L3/L4 与两集集卡都在盘上：重跑不应再调用任何模型
    with Session(engine) as db:
        summary = analyze_project(
            db.get(Project, project_id), db, SnapshotSettingsSession({})
        )
    assert summary["l2_count"] == 2
    assert summary["l3"] is True
    assert summary["l4"] is True
    assert calls == first_calls

    # 集卡集号与项目集号不一致（如先做过单集拆解）时必须重跑该集
    first_cards = settings.data_dir / "work" / str(video_ids[0]) / "cards"
    stale = json.loads((first_cards / "l2.json").read_text(encoding="utf-8"))
    stale["ep"] = 99
    (first_cards / "l2.json").write_text(
        json.dumps(stale, ensure_ascii=False), encoding="utf-8"
    )
    calls.clear()
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))
    assert calls.count("EpisodeCard") == 1
    restored = json.loads((first_cards / "l2.json").read_text(encoding="utf-8"))
    assert restored["ep"] == 1

    # 只删除第二集集卡：续跑只补这一集，第一集不重复计费
    second_cards = settings.data_dir / "work" / str(video_ids[1]) / "cards"
    (second_cards / "l2.json").unlink()
    calls.clear()
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))
    assert calls.count("EpisodeCard") == 1
    assert calls.count("ArcCard") == 0
    assert calls.count("ShowCard") == 0


def test_analyze_project_reuses_and_accumulates_character_registry(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    anchor_prompts: list[str] = []
    _install_fake_llm(monkeypatch, calls, anchor_prompts=anchor_prompts)

    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    # 第一集没有已知角色；第二集必须拿到第一集建立的项目角色键
    assert len(anchor_prompts) == 2
    assert "项目已知角色" not in anchor_prompts[0]
    assert "已知角色 角色A = 短发男生，深色外套（参照图见下）" in anchor_prompts[1]

    registry_path = (
        settings.data_dir / "work" / f"project_{project_id}" / "char_anchors.json"
    )
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    assert registry["project_id"] == project_id
    assert len(registry["characters"]) == 1
    entry = registry["characters"][0]
    assert entry["char_key"] == "角色A"
    assert entry["desc"] == "短发男生，深色外套"
    assert [(item["video_id"], item["ep_no"]) for item in entry["appearances"]] == [
        (video_ids[0], 1),
        (video_ids[1], 2),
    ]

    # 全部续跑：从集级锚点缓存回填注册表也不能重复累积
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    assert [(item["video_id"], item["ep_no"]) for item in registry["characters"][0]["appearances"]] == [
        (video_ids[0], 1),
        (video_ids[1], 2),
    ]


def test_analyze_project_reports_anchor_completion_progress(
    engine, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)
    events: list[dict] = []

    with Session(engine) as db:
        analyze_project(
            db.get(Project, project_id),
            db,
            SnapshotSettingsSession({}),
            progress=lambda **fields: events.append(fields),
        )

    messages = [
        event.get("message", "")
        for event in events
        if event.get("phase") == "anchors"
    ]
    # 并发启动消息会互相覆盖，完成消息必须逐集追加，界面才不会停在某一集。
    assert any("锚点完成（1/2" in message for message in messages)
    assert any("锚点完成（2/2" in message for message in messages)
    assert any("跨集角色锚点归一" in message for message in messages)
    assert "角色锚点提取完成，开始逐集拆解" in messages


# ---------- Worker 质量门 ----------


def _add_project_task(
    engine, project_id: int, *, snapshot: dict | None = None
) -> int:
    with Session(engine) as db:
        task = Task(
            video_id=None,
            project_id=project_id,
            status="pending",
            stage="preprocessing",
            progress=0,
            config_snapshot_json=snapshot or {},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _read_task(session_factory, task_id: int) -> Task:
    with session_factory() as db:
        task = db.get(Task, task_id)
        assert task is not None
        return task


def test_worker_project_fails_when_l3_fails(engine, session_factory, monkeypatch) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    task_id = _add_project_task(engine, project_id)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls, fail_model=ArcCard)

    TaskWorker(session_factory=session_factory).run_once()

    task = _read_task(session_factory, task_id)
    assert task.status == "failed"
    assert task.stage == "failed"
    assert "L3 层调用失败" in task.error
    assert "模拟 ArcCard 调用失败" in task.error


def test_capture_snapshot_records_auto_review(engine) -> None:
    with Session(engine) as db:
        # 默认人工终审；只有显式选择才写 true
        assert capture_model_snapshot(db)["auto_review"] is False
        assert capture_model_snapshot(db, auto_review=True)["auto_review"] is True


def test_worker_auto_review_publishes_without_manual_review(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    task_id = _add_project_task(
        engine, project_id, snapshot={"auto_review": True}
    )
    # 双角色场景初始为 pending：自动审核必须全部放行，否则发布会被拒绝
    _install_fake_llm(
        monkeypatch, [], scene_who=["角色A", "角色B"]
    )

    assert TaskWorker(session_factory=session_factory).run_once() is True

    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage, task.progress) == ("done", "done", 100)
    assert task.review_json is None
    assert task.progress_detail_json["phase"] == "ai_review"
    assert task.progress_detail_json["message"] == "AI 审核完成，已自动入库"
    with session_factory() as db:
        show = db.scalar(select(Show).where(Show.project_id == project_id))
        assert show is not None
        assert show.review_status == "approved"
        assert show.review_task_id == task_id
        # 两集的 L1 场景初始 pending，放行后才会有完整审核证据
        assert set(show.report_json["review_evidence"]["items"]) >= {"L1-1", "L1-3"}
        assert db.get(Project, project_id).status == "done"


def test_worker_auto_review_fails_without_review_materials(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine, ep_count=1)
    _prepare_episode(video_ids[0], 1)
    _install_fake_llm(monkeypatch, [])
    task_id = _add_project_task(
        engine, project_id, snapshot={"auto_review": True}
    )

    from apps.analyze.services import task_review as task_review_service

    def _no_materials(_task, _db):
        raise ValueError("历史报告缺少可审核的卡片")

    monkeypatch.setattr(task_review_service, "prepare_review", _no_materials)

    assert TaskWorker(session_factory=session_factory).run_once() is True

    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage) == ("failed", "failed")
    assert task.error == "AI 审核失败：缺少审核材料"
    with session_factory() as db:
        assert db.scalar(select(Show).where(Show.project_id == project_id)) is None
        assert db.get(Project, project_id).status == "ready"


def test_worker_project_waits_for_report_review(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    task_id = _add_project_task(engine, project_id)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)

    assert TaskWorker(session_factory=session_factory).run_once() is True

    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage, task.progress, task.error) == (
        "waiting",
        "awaiting_report_review",
        85,
        None,
    )
    assert task.review_json
    with session_factory() as db:
        assert db.scalar(select(Show).where(Show.project_id == project_id)) is None

    client = _client(engine)
    rows = client.get("/api/tasks").json()
    item = next(row for row in rows if row["id"] == task_id)
    assert item["video_id"] is None
    assert item["project_id"] == project_id
    assert item["video_title"] == "双集测试剧"
    assert item["show_id"] is None


def test_worker_applies_ai_pre_review_fix(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
        # fixture 的帧名固定为 EP1 视角；补齐本集证据帧，避免预审规则误报
        frames = settings.data_dir / "work" / str(video_id) / "frames"
        (frames / f"ep{ep}_s1_0.jpg").write_bytes(b"fake-jpeg")
    task_id = _add_project_task(engine, project_id)
    calls: list[str] = []
    _install_fake_llm(
        monkeypatch,
        calls,
        ai_issues=[
            {
                "layer": "L4",
                "field": "hook_distribution_note",
                "detail": "缺少口径说明",
                "fix_suggestion": "补充说明",
            }
        ],
        repaired_show_note="AI 预审修复标记",
    )

    assert TaskWorker(session_factory=session_factory).run_once() is True

    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage) == ("waiting", "awaiting_report_review")
    assert task.progress_detail_json["message"] == (
        "AI 预审完成：1 项已修复，0 项待人工复核"
    )
    assert task.progress_detail_json["ai_review"]["remaining_issues"] == []

    cards_dir = project_cards_dir(project_id)
    l4 = json.loads((cards_dir / "l4.json").read_text(encoding="utf-8"))
    assert l4["hook_distribution_note"] == "AI 预审修复标记"
    review = json.loads(
        (cards_dir / "ai_review.json").read_text(encoding="utf-8")
    )
    assert review["repaired"] is True
    assert review["fixed_count"] == 1


def test_worker_project_records_analyzed_models(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    secret_store.set_secret("settings/default", "text-key")
    secret_store.set_secret("layer/L1", "vision-key")
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://text.example/v1",
                default_model_name="text-model",
                layer_overrides={
                    "L1": {
                        "base_url": "https://vision.example/v1",
                        "has_api_key": True,
                        "model_name": "vision-model",
                    },
                    # 只填模型名时其余字段回落默认槽
                    "L3": {"model_name": "arc-model"},
                },
            )
        )
        db.commit()
        snapshot = capture_model_snapshot(db)
    _add_project_task(engine, project_id, snapshot=snapshot)
    _install_fake_llm(monkeypatch, [])

    assert TaskWorker(session_factory=session_factory).run_once() is True

    with session_factory() as db:
        project = db.get(Project, project_id)
        assert project.analyzed_models == {
            "L1": "vision-model",
            "L2": "text-model",
            "L3": "arc-model",
            "L4": "text-model",
        }


def test_worker_realigns_legacy_episodes_before_skipping_analysis(
    engine, session_factory, monkeypatch
) -> None:
    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        _prepare_episode(video_id, ep)
    calls: list[str] = []
    _install_fake_llm(monkeypatch, calls)
    with Session(engine) as db:
        analyze_project(db.get(Project, project_id), db, SnapshotSettingsSession({}))

    # 回退成修复前的现网状态：卡片齐全，episodes.json 仍是 EP1
    for video_id in video_ids:
        path = settings.data_dir / "work" / str(video_id) / "episodes.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["ep"] = 1
        for index, scene in enumerate(payload["scenes"], start=1):
            scene["id"] = f"EP1-S{index}"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    calls.clear()
    task_id = _add_project_task(engine, project_id)
    assert TaskWorker(session_factory=session_factory).run_once() is True

    # 旧产物不能算「已就绪」而被跳过；重跑只补集号对齐，不调模型
    assert calls == []
    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage) == ("waiting", "awaiting_report_review")
    for ep, video_id in enumerate(video_ids, start=1):
        path = settings.data_dir / "work" / str(video_id) / "episodes.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["ep"] == ep
        assert [scene["id"] for scene in payload["scenes"]] == [f"EP{ep}-S1"]


# ---------- 渲染结构 ----------


def test_render_project_report_contains_every_episode_and_ledgers() -> None:
    l2_cards = [
        _episode_card(1).model_dump(mode="json"),
        _episode_card(2).model_dump(mode="json"),
    ]
    episodes = [
        {
            "video_id": 1,
            "ep": 1,
            "title": "第 1 集",
            "subtitle_sources": ["cc"],
            "asr_pending_review": False,
            "l1_observed": True,
        },
        {
            "video_id": 2,
            "ep": 2,
            "title": "第 2 集",
            "subtitle_sources": ["cc"],
            "asr_pending_review": False,
            "l1_observed": True,
        },
    ]
    report = render_project_report(
        SimpleNamespace(id=1, title="双集测试剧"),
        episodes,
        l2_cards,
        _arc_card().model_dump(mode="json"),
        _show_card().model_dump(mode="json"),
        {"title": "双集测试剧", "total_episodes": 2, "frame_observed": True},
    )

    assert report.startswith("# 《双集测试剧》拆解报告")
    for section in (
        "爆款定位",
        "全剧结构骨架",
        "反转清单",
        "人物与关系",
        "冲突升级节奏",
        "悬念与信息差",
        "情绪推进",
        "钩子设计",
        "可借鉴的创作手法",
    ):
        assert f"## {section}" in report
    for removed in ("数据卡", "逐集节拍表", "一页结论", "钩子统计", "质量声明"):
        assert f"## {removed}" not in report

    # 情绪曲线数据块按集号升序收录全部集
    assert "```dt-chart" in report
    assert '"ep":1,"valence":-2,"intensity":4' in report
    assert '"ep":2,"valence":-2,"intensity":4' in report
    # 无反转时反转清单如实降级
    assert "前 2 集未出现显式反转。" in report
    # 内部口径与样本声明不再进入编剧报告
    assert "partial" not in report
    assert "口径" not in report
    # L3 债务与 L4 钩子设计均进入报告
    assert "角色A欠角色B一个解释" in report
    assert "两集悬念强度从 4 升到 5。" in report
    # 编剧报告不出现帧文件名
    assert ".jpg" not in report


# ---------- 入库与接口 ----------


def test_build_show_keeps_project_reports_by_task(engine) -> None:
    project_id, _ = _create_project(engine)
    cards = {
        "l2": [
            _episode_card(1).model_dump(mode="json"),
            _episode_card(2).model_dump(mode="json"),
        ],
        "l3": _arc_card().model_dump(mode="json"),
        "l4": _show_card().model_dump(mode="json"),
    }
    with Session(engine) as db:
        project = db.get(Project, project_id)
        first_task = Task(project_id=project_id, status="done", stage="done")
        second_task = Task(project_id=project_id, status="done", stage="done")
        db.add_all([first_task, second_task])
        db.flush()
        show = build_show(project, cards, "revision-1", db, project_id=project_id, task_id=first_task.id)
        rebuilt = build_show(project, cards, "revision-2", db, project_id=project_id, task_id=second_task.id)
        assert show.id != rebuilt.id
        assert show.video_id is None
        assert show.project_id == project_id
        assert show.title == "双集测试剧"
        assert show.report_md == "revision-1"
        assert rebuilt.report_md == "revision-2"
        assert show.review_status == rebuilt.review_status == "approved"
        show_id = show.id

    client = _client(engine)
    detail = client.get(f"/api/shows/{show_id}").json()
    assert detail["project_id"] == project_id


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(projects_api.router)
    app.include_router(tasks_api.router)
    app.include_router(reports_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_project_analyze_task_accepts_auto_review_flag(engine) -> None:
    client = _client(engine)
    project_id, _ = _create_project(engine)

    created = client.post(
        f"/api/projects/{project_id}/analyze-task", json={"auto_review": True}
    )
    assert created.status_code == 201
    with Session(engine) as db:
        snapshot = db.get(Task, created.json()["task_id"]).config_snapshot_json
    assert snapshot["auto_review"] is True

    # 旧前端不传 body：保持进入人工终审
    manual_project_id, _ = _create_project(engine)
    manual = client.post(f"/api/projects/{manual_project_id}/analyze-task")
    assert manual.status_code == 201
    with Session(engine) as db:
        snapshot = db.get(Task, manual.json()["task_id"]).config_snapshot_json
    assert snapshot["auto_review"] is False


def test_project_analyze_task_contract_and_conflicts(engine) -> None:
    client = _client(engine)
    assert client.post("/api/projects/999/analyze-task").status_code == 404

    # 空项目必须中文 422，而不是建一个注定失败的任务
    project = client.post("/api/projects", json={"title": "空项目"}).json()
    empty = client.post(f"/api/projects/{project['id']}/analyze-task")
    assert empty.status_code == 422
    assert empty.json()["detail"] == "项目还没有集，请先添加视频"

    project_id, video_ids = _create_project(engine)
    for ep, video_id in enumerate(video_ids, start=1):
        with Session(engine) as db:
            db.get(Video, video_id).status = "preprocessed"
            db.commit()
        _prepare_episode(video_id, ep)

    created = client.post(f"/api/projects/{project_id}/analyze-task")
    assert created.status_code == 201
    assert set(created.json()) == {"task_id"}

    duplicate = client.post(f"/api/projects/{project_id}/analyze-task")
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "该项目已有进行中的拆解任务"


def test_project_analyze_task_reset_clears_outputs(engine, tmp_path, monkeypatch) -> None:
    """项目重拆 reset=True：清空集产物目录与项目卡片目录。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _client(engine)
    project_id, video_ids = _create_project(engine)

    work = tmp_path / "work"
    cards = work / str(video_ids[0]) / "cards"
    cards.mkdir(parents=True)
    (cards / "l2.json").write_text("{}", encoding="utf-8")
    project_cards = work / f"project_{project_id}" / "cards"
    project_cards.mkdir(parents=True)
    (project_cards / "l4.json").write_text("{}", encoding="utf-8")

    created = client.post(
        f"/api/projects/{project_id}/analyze-task", json={"reset": True}
    )
    assert created.status_code == 201
    for video_id in video_ids:
        assert not (work / str(video_id)).exists()
    assert not (work / f"project_{project_id}").exists()

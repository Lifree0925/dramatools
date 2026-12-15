"""打回意见留存与定点修复：审核意见写入任务、按集透传到 L1 提示词。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import apps.analyze.pipeline.p2_analyze.analyze_project as analyze_project_mod
from apps.analyze.api import review as review_api
from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p2_analyze import l1_scene
from apps.analyze.pipeline.p2_analyze.l1_scene import L1Outcome
from apps.analyze.pipeline.p2_analyze.prompts import build_l1_messages
from apps.analyze.pipeline.p2_analyze.schemas import EvidenceRef, SceneCard
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task
from core.tasks.snapshot import SnapshotSettingsSession
from core.tasks.worker import TaskWorker


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'repair_notes.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(review_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _add_task(engine, **overrides) -> int:
    with Session(engine) as db:
        task = Task(
            status=overrides.pop("status", "running"),
            stage=overrides.pop("stage", "preprocessing"),
            progress=overrides.pop("progress", 0),
            **overrides,
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _rejected_item(reason: str | None = "门口的人是角色B，不是角色A") -> dict:
    value = {
        "scene_id": "EP1-S1",
        "who": ["角色A"],
        "location": "客厅/白天",
        "physical_action": "角色A站在门边",
        "emotion": ["紧张"],
        "wardrobe_props": [],
        "shot_type": "中景",
        "on_screen_text": {
            "burned_subtitle": "",
            "ui_overlay": "",
            "conflict_with_dialog": False,
        },
        "review": False,
        "evidence": {"ep": 1, "t": [0.0, 4.0], "frames": []},
    }
    return {
        "id": "L1-1",
        "layer": "L1",
        "label": "EP1-S1",
        "video_id": 1,
        "ep": 1,
        "original": value,
        "value": value,
        "status": "rejected",
        "reason": reason,
        "t": [],
        "frames": [],
    }


# ---------- 提交审核：意见落库 ----------


def test_submit_rejected_writes_repair_notes(engine) -> None:
    task_id = _add_task(
        engine,
        status="waiting",
        stage="awaiting_report_review",
        review_json={
            "revision": 2,
            "items": [_rejected_item()],
            "media": {},
            "anchor_names": {},
        },
    )
    response = _client(engine).post(
        f"/api/tasks/{task_id}/review/submit", json={"revision": 2}
    )
    assert response.status_code == 200
    assert response.json() == {"mode": "repair", "task_id": task_id}

    with Session(engine) as db:
        task = db.get(Task, task_id)
        assert task.repair_json == {
            "notes": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "ep": 1,
                    "scene_id": "EP1-S1",
                    "label": "EP1-S1",
                    "reason": "门口的人是角色B，不是角色A",
                }
            ]
        }
        # 兼容既有审核材料结构：rejected 清单保持原字段。
        assert task.review_json["rejected"] == [
            {
                "id": "L1-1",
                "layer": "L1",
                "video_id": 1,
                "ep": 1,
                "scene_id": "EP1-S1",
                "label": "EP1-S1",
            }
        ]


# ---------- Worker：提取意见并清空 ----------


def test_worker_extracts_notes_and_keeps_repair_json(engine, session_factory) -> None:
    with Session(engine) as db:
        db.add(Video(id=1, title="第 1 集"))
        db.commit()
    task_id = _add_task(
        engine,
        video_id=1,
        review_json={
            "revision": 1,
            "items": [],
            "rejected": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "ep": 1,
                    "scene_id": "EP1-S1",
                    "label": "EP1-S1",
                }
            ],
        },
        repair_json={
            "notes": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "scene_id": "EP1-S1",
                    "reason": "门口的人是角色B，不是角色A",
                },
                {
                    "id": "L1-2",
                    "layer": "L1",
                    "video_id": 1,
                    "scene_id": "EP1-S2",
                    "reason": "  ",
                },
                {
                    "id": "L1-3",
                    "layer": "L1",
                    "video_id": 2,
                    "scene_id": "EP1-S1",
                    "reason": "身份认错",
                },
                {
                    "id": "L3-1",
                    "layer": "L3",
                    "video_id": None,
                    "scene_id": None,
                    "reason": "聚合层遗漏",
                },
            ]
        },
    )
    worker = TaskWorker(session_factory=session_factory)

    with session_factory() as db:
        notes = worker._apply_review_rejections(db, db.get(Task, task_id))

    assert notes == {
        1: [{"scene_id": "EP1-S1", "note": "门口的人是角色B，不是角色A"}],
        2: [{"scene_id": "EP1-S1", "note": "身份认错"}],
    }
    with session_factory() as db:
        task = db.get(Task, task_id)
        # 意见保留到重新送审成功：进程重启后仍能注入 L1
        assert task.repair_json == {
            "notes": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "scene_id": "EP1-S1",
                    "reason": "门口的人是角色B，不是角色A",
                },
                {
                    "id": "L1-2",
                    "layer": "L1",
                    "video_id": 1,
                    "scene_id": "EP1-S2",
                    "reason": "  ",
                },
                {
                    "id": "L1-3",
                    "layer": "L1",
                    "video_id": 2,
                    "scene_id": "EP1-S1",
                    "reason": "身份认错",
                },
                {
                    "id": "L3-1",
                    "layer": "L3",
                    "video_id": None,
                    "scene_id": None,
                    "reason": "聚合层遗漏",
                },
            ]
        }
        assert task.review_json is None

    # 模拟进程重启后重新领取：review_json 已清空，意见仍能再次取出
    with session_factory() as db:
        notes_again = worker._apply_review_rejections(db, db.get(Task, task_id))
    assert notes_again == notes


def test_execute_video_passes_notes_to_analyze_video(
    engine, session_factory, monkeypatch
) -> None:
    calls: list[tuple[int, list[dict] | None]] = []

    def fake_analyze(video, db, *, progress=None, review_gate=None, review_notes=None):
        calls.append((video.id, review_notes))
        cards_dir = settings.data_dir / "work" / str(video.id) / "cards"
        cards_dir.mkdir(parents=True, exist_ok=True)
        (cards_dir / "l2.json").write_text("{}", encoding="utf-8")
        return {"l2_count": 1}

    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze.analyze_video", fake_analyze)
    monkeypatch.setattr(TaskWorker, "_await_report_review", lambda *args, **kwargs: None)

    work = settings.data_dir / "work" / "1"
    work.mkdir(parents=True)
    (work / "episodes.json").write_text("{}", encoding="utf-8")
    with Session(engine) as db:
        db.add(Video(id=1, title="第 1 集", status="preprocessed"))
        db.commit()
    task_id = _add_task(
        engine,
        video_id=1,
        review_json={
            "revision": 1,
            "items": [],
            "rejected": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "ep": 1,
                    "scene_id": "EP1-S1",
                    "label": "EP1-S1",
                }
            ],
        },
        repair_json={
            "notes": [
                {
                    "id": "L1-1",
                    "layer": "L1",
                    "video_id": 1,
                    "scene_id": "EP1-S1",
                    "reason": "门口的人是角色B，不是角色A",
                }
            ]
        },
    )

    with session_factory() as db:
        TaskWorker(session_factory=session_factory)._execute_video(
            db, task_id, db.get(Task, task_id)
        )

    assert calls == [
        (1, [{"scene_id": "EP1-S1", "note": "门口的人是角色B，不是角色A"}])
    ]
    with session_factory() as db:
        # _await_report_review 被 mock 成 no-op，意见应保留
        assert db.get(Task, task_id).repair_json != {}


def test_run_project_analysis_passes_notes(engine, session_factory, monkeypatch) -> None:
    captured: dict = {}

    def fake_analyze_project(
        project, db, snapshot_session, *, progress=None, review_gate=None, review_notes=None
    ):
        captured["project_id"] = project.id
        captured["review_notes"] = review_notes
        return {"l2_count": 1, "errors": []}

    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze_project.analyze_project", fake_analyze_project)
    with Session(engine) as db:
        db.add(Project(id=2, title="多集项目"))
        db.add(Video(id=1, title="第 1 集", project_id=2))
        db.commit()
    task_id = _add_task(engine, project_id=2)
    notes = {1: [{"scene_id": "EP1-S1", "note": "身份认错"}]}

    with session_factory() as db:
        project = db.get(Project, 2)
        outcome = TaskWorker(session_factory=session_factory)._run_project_analysis(
            db, task_id, project, [db.get(Video, 1)], {}, review_notes=notes
        )

    assert outcome == "done"
    assert captured == {"project_id": 2, "review_notes": notes}


def test_analyze_project_routes_notes_to_matching_video(
    engine, monkeypatch
) -> None:
    with Session(engine) as db:
        db.add(Project(id=2, title="多集项目"))
        db.add(Video(id=11, title="第 1 集", project_id=2, ep_no=1))
        db.add(Video(id=22, title="第 2 集", project_id=2, ep_no=2))
        db.commit()
    for video_id in (11, 22):
        path = settings.data_dir / "work" / str(video_id) / "episodes.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"ep": 1, "scenes": []}), encoding="utf-8")

    calls: dict[int, list[dict] | None] = {}

    def fake_layers(
        video,
        db,
        *,
        ep_no=None,
        known_characters=None,
        progress=None,
        review_gate=None,
        review_notes=None,
        **kwargs,
    ):
        calls[video.id] = review_notes
        return {
            "episode": {},
            "ep": ep_no or 1,
            "l1_outcome": L1Outcome(),
            "episode_card": None,
            "anchors": None,
            "l1_anchors": None,
            "errors": [],
            "warnings": [],
        }

    monkeypatch.setattr(
        analyze_project_mod.analyze_mod, "analyze_episode_layers", fake_layers
    )
    notes = {11: [{"scene_id": "EP1-S1", "note": "身份认错"}]}

    with Session(engine) as db:
        analyze_project_mod.analyze_project(
            db.get(Project, 2), db, SnapshotSettingsSession({}), review_notes=notes
        )

    assert calls == {11: [{"scene_id": "EP1-S1", "note": "身份认错"}], 22: None}


# ---------- L1：意见只追加到命中场景 ----------

_SCENE_RE = re.compile(r"场景：(EP\d+-S\d+)")
_NOTE = "门口的人是角色B，不是角色A"


def _scene_id_from(messages: list[dict]) -> str:
    for message in messages:
        content = message["content"]
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        for part in parts:
            if part.get("type") == "text":
                match = _SCENE_RE.search(part["text"])
                if match:
                    return match.group(1)
    raise AssertionError("L1 消息中未找到场景 ID")


def _scene_card(scene_id: str) -> SceneCard:
    return SceneCard(
        scene_id=scene_id,
        shot_type="中景",
        evidence=EvidenceRef(ep=1, t=(0.0, 4.0), frames=["ep1_s1_0.jpg"]),
    )


def test_run_l1_appends_review_note_to_matching_scene(tmp_path: Path) -> None:
    episode = {
        "ep": 1,
        "coverage_level": "low",
        "subtitle_sources": [],
        "asr_pending_review": False,
        "scenes": [
            {
                "id": "EP1-S1",
                "start": 0.0,
                "end": 4.0,
                "subtitle": [],
                "asr_text": "",
                "frames": ["ep1_s1_0.jpg"],
            },
            {
                "id": "EP1-S2",
                "start": 4.0,
                "end": 8.0,
                "subtitle": [],
                "asr_text": "",
                "frames": ["ep1_s1_0.jpg"],
            },
        ],
    }
    (tmp_path / "ep1_s1_0.jpg").write_bytes(b"fake-jpeg")
    captured: dict[str, list[dict]] = {}

    class RecordingClient:
        def chat_json(self, messages, model, temperature=0.0, **kwargs):
            captured[_scene_id_from(messages)] = messages
            return _scene_card(_scene_id_from(messages))

    outcome = l1_scene.run_l1(
        episode,
        client=RecordingClient(),
        video_id=1,
        frames_dir=tmp_path,
        review_notes=[{"scene_id": "EP1-S1", "note": _NOTE}],
    )

    assert len(outcome.cards) == 2
    expected_note = {
        "role": "user",
        "content": (
            f"人工审核意见：{_NOTE}。请重新观察本场景，"
            "按该意见修正画面描述与人物识别。"
        ),
    }
    assert captured["EP1-S1"][-1] == expected_note
    # 意见之前的消息保持原有参照帧/场景帧结构。
    frames, _missing = l1_scene.load_scene_frames(episode["scenes"][0], tmp_path)
    assert captured["EP1-S1"][:-1] == build_l1_messages(
        episode["scenes"][0],
        frames,
        ep=1,
        subtitle_source=None,
        asr_pending_review=False,
    )
    # 未命中场景不追加任何消息。
    frames, _missing = l1_scene.load_scene_frames(episode["scenes"][1], tmp_path)
    assert captured["EP1-S2"] == build_l1_messages(
        episode["scenes"][1],
        frames,
        ep=1,
        subtitle_source=None,
        asr_pending_review=False,
    )
    assert all(
        "人工审核意见" not in json.dumps(messages, ensure_ascii=False)
        for messages in captured["EP1-S2"]
    )

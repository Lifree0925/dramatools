"""任务细粒度进度与锚点确认状态机测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.models.video import Video
from core.api import tasks as tasks_api
from core.database import Base, get_db, make_engine
from core.models.task import Task
from core.tasks.progress_reporter import ProgressReporter


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'progress.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _add_task(
    engine,
    *,
    status: str = "waiting",
    stage: str = "awaiting_review",
    detail: dict | None = None,
) -> int:
    with Session(engine) as db:
        video = Video(
            title="测试剧集",
            status="preprocessed",
            file_path="/tmp/sample.mp4",  # noqa: S108 - 测试固定值，不产生真实临时文件
            meta_json={},
        )
        db.add(video)
        db.flush()
        task = Task(
            video_id=video.id,
            status=status,
            stage=stage,
            progress=40,
            progress_detail_json=detail or {},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(tasks_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


# ---------- ProgressReporter ----------


def test_progress_reporter_merges_and_filters_none() -> None:
    reporter = ProgressReporter()
    assert reporter.snapshot() is None

    reporter.report(phase="l1", ep=2, done=1, total=8, message="Ep2 · L1 场景 1/8")
    # None 字段不能覆盖已有值，但新字段可以继续合并
    reporter.report(done=2, message="Ep2 · L1 场景 2/8", video_title=None)
    assert reporter.snapshot() == {
        "phase": "l1",
        "ep": 2,
        "done": 2,
        "total": 8,
        "message": "Ep2 · L1 场景 2/8",
    }

    # 只传 None 视为无更新，快照保持原样
    reporter.report(done=None)
    assert reporter.snapshot()["done"] == 2


def test_progress_reporter_snapshot_is_copy() -> None:
    reporter = ProgressReporter()
    reporter.report(phase="anchors", ep=1)
    snapshot = reporter.snapshot()
    snapshot["phase"] = "l2"
    assert reporter.snapshot()["phase"] == "anchors"


# ---------- continue 状态机 ----------


def test_continue_waiting_task_switches_to_running(engine) -> None:
    task_id = _add_task(engine)
    client = _client(engine)

    response = client.post(f"/api/tasks/{task_id}/continue")
    assert response.status_code == 200
    assert response.json() == {
        "task_id": task_id,
        "status": "running",
        "stage": "analyzing",
    }

    with Session(engine) as db:
        task = db.get(Task, task_id)
        assert (task.status, task.stage) == ("running", "analyzing")


def test_continue_running_task_returns_409(engine) -> None:
    task_id = _add_task(engine, status="running", stage="analyzing")
    client = _client(engine)

    response = client.post(f"/api/tasks/{task_id}/continue")
    assert response.status_code == 409
    assert response.json()["detail"] == "任务不在等待确认状态"


def test_continue_missing_task_returns_404(engine) -> None:
    client = _client(engine)
    assert client.post("/api/tasks/999/continue").status_code == 404


# ---------- 任务列表明细 ----------


def test_task_item_contains_progress_detail_and_status() -> None:
    detail = {
        "phase": "l1",
        "ep": 2,
        "ep_total": 4,
        "done": 5,
        "total": 8,
        "message": "Ep2 · L1 场景 5/8",
    }
    task = Task(
        id=3,
        status="running",
        stage="analyzing",
        progress=62,
        progress_detail_json=detail,
    )

    item = tasks_api._task_item(task, "冰球队长与书呆子女孩")
    assert item["status"] == "running"
    assert item["progress_detail"] == detail
    assert item["stage_label"] == "AI 拆解"


def test_task_item_defaults_empty_progress_detail() -> None:
    task = Task(
        id=4,
        status="pending",
        stage="preprocessing",
        progress=0,
        progress_detail_json=None,
    )
    assert tasks_api._task_item(task, "")["progress_detail"] == {}

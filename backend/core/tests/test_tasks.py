"""S6a 任务编排单测：状态机、配置快照、API 409 条件与断点恢复。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from core.api import tasks as tasks_api
from core.config import settings
from core.database import Base, get_db, make_engine
from core.llm import ConfigurationError, EndpointConfig, resolve_layer
from core.models.settings import ModelSettings
from core.models.task import Task
from core.services import secret_store
from core.tasks.snapshot import (
    SnapshotSettingsSession,
    capture_model_snapshot,
    endpoint_from_snapshot,
)
from core.tasks.worker import TaskWorker


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'tasks.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)


def _add_video(engine, video_id: int = 1, *, status: str = "downloaded") -> None:
    with Session(engine) as db:
        db.add(
            Video(
                id=video_id,
                title="冰球队长与书呆子女孩",
                status=status,
                file_path=str(settings.data_dir / "videos" / "sample.mp4"),
                meta_json={"author": "@afterdarkdramas"},
                duration_s=54.753,
            )
        )
        db.commit()


def _add_task(
    engine,
    *,
    video_id: int = 1,
    status: str = "pending",
    stage: str = "preprocessing",
    progress: int = 0,
) -> int:
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            status=status,
            stage=stage,
            progress=progress,
            config_snapshot_json=capture_model_snapshot(db),
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _prepare_episodes(video_id: int = 1) -> None:
    work_dir = settings.data_dir / "work" / str(video_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "episodes.json").write_text(
        json.dumps(
            {
                "ep": 1,
                "coverage_level": "high",
                "subtitle_sources": ["asr"],
                "asr_pending_review": True,
                "scenes": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_cards(video_id: int = 1) -> None:
    cards_dir = settings.data_dir / "work" / str(video_id) / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    for layer in ("l1", "l2", "l3", "l4"):
        (cards_dir / f"{layer}.json").write_text(
            json.dumps({"partial": True}), encoding="utf-8"
        )


def _fake_pipeline(monkeypatch, *, calls: list[str], analyze_error: Exception | None = None):
    def fake_preprocess(video, *, force: bool = False, db=None):
        calls.append("preprocess")
        _prepare_episodes(video.id)
        return {"ep": 1, "scenes": []}

    def fake_analyze(video, db, *, progress=None, review_gate=None, review_notes=None):
        calls.append("analyze")
        if analyze_error is not None:
            raise analyze_error
        _write_cards(video.id)
        return {"l2_count": 1}

    monkeypatch.setattr("apps.analyze.pipeline.p1_preprocess.preprocess.preprocess_video", fake_preprocess)
    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze.analyze_video", fake_analyze)


def _read_task(session_factory, task_id: int) -> Task:
    with session_factory() as db:
        task = db.get(Task, task_id)
        assert task is not None
        # expire_on_commit=False 的 session 关闭后属性仍可读
        return task


# ---------- 状态机流转 ----------


def test_worker_runs_pipeline_to_report_review(engine, session_factory, monkeypatch) -> None:
    _add_video(engine, status="downloaded")
    task_id = _add_task(engine)
    calls: list[str] = []
    _fake_pipeline(monkeypatch, calls=calls)

    assert TaskWorker(session_factory=session_factory).run_once() is True

    task = _read_task(session_factory, task_id)
    assert (task.status, task.stage, task.progress, task.error) == ("waiting", "awaiting_report_review", 85, None)
    with session_factory() as db:
        assert db.get(Video, 1).status == "preprocessed"
    assert calls == ["preprocess", "analyze"]


def test_worker_never_writes_a_report_before_approval(engine, session_factory, monkeypatch) -> None:
    _add_video(engine, status="downloaded")
    task_id = _add_task(engine)

    def fake_preprocess(video, *, force: bool = False, db=None):
        _prepare_episodes(video.id)
        return {"ep": 1, "scenes": []}

    def fake_analyze(video, db, *, progress=None, review_gate=None, review_notes=None):
        _write_cards(video.id)
        return {"l2_count": 1}

    monkeypatch.setattr("apps.analyze.pipeline.p1_preprocess.preprocess.preprocess_video", fake_preprocess)
    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze.analyze_video", fake_analyze)

    worker = TaskWorker(session_factory=session_factory)
    assert worker.run_once() is True
    worker._requeue_waiting()

    task = _read_task(session_factory, task_id)
    assert task.status == "waiting"
    assert task.stage == "awaiting_report_review"
    assert task.review_json
    assert worker.run_once() is False
    with session_factory() as db:
        assert db.scalar(select(Show)) is None


def test_configuration_error_marks_task_failed_with_chinese_hint(
    engine, session_factory, monkeypatch
) -> None:
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    task_id = _add_task(engine)
    calls: list[str] = []
    _fake_pipeline(
        monkeypatch,
        calls=calls,
        analyze_error=ConfigurationError("模型配置不完整"),
    )

    TaskWorker(session_factory=session_factory).run_once()

    task = _read_task(session_factory, task_id)
    assert task.status == "failed"
    assert task.stage == "failed"
    assert task.error == "请先在设置页配置模型服务"
    # 预处理产物已存在时不应重复跑预处理
    assert calls == ["analyze"]


def test_generic_error_message_is_prefixed_with_stage(
    engine, session_factory, monkeypatch
) -> None:
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    task_id = _add_task(engine)
    _fake_pipeline(
        monkeypatch, calls=[], analyze_error=RuntimeError("上游连接中断")
    )

    TaskWorker(session_factory=session_factory).run_once()

    task = _read_task(session_factory, task_id)
    assert task.status == "failed"
    assert task.error == "AI 拆解失败：上游连接中断"


# ---------- 快照读取与 EndpointConfig 构造 ----------


def test_snapshot_captures_default_and_layer_override(engine) -> None:
    secret_store.set_secret("settings/default", "default-key")
    secret_store.set_secret("layer/L1", "vision-key")
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://default.example/v1",
                default_model_name="default-model",
                layer_overrides={
                    "L1": {
                        "base_url": "https://vision.example/v1",
                        "has_api_key": True,
                        "model_name": "vision-model",
                    },
                    "L2": {"base_url": "https://l2.example/v1", "model_name": ""},
                },
            )
        )
        db.commit()

        snapshot = capture_model_snapshot(db)
        assert snapshot["base_url"] == "https://default.example/v1"
        assert snapshot["model_name"] == "default-model"

        assert endpoint_from_snapshot(snapshot, "L1") == EndpointConfig(
            base_url="https://vision.example/v1",
            api_key="vision-key",
            model_name="vision-model",
        )
        # 覆盖项缺字段时保持为空，不把默认服务商的 Key 拼进来
        assert endpoint_from_snapshot(snapshot, "L2") == EndpointConfig(
            base_url="https://l2.example/v1", api_key="", model_name=""
        )
        assert endpoint_from_snapshot(snapshot, "L4") == EndpointConfig(
            base_url="https://default.example/v1",
            api_key="default-key",
            model_name="default-model",
        )

        # P2 的 resolve_layer 通过伪 Session 读到的也是快照值
        session = SnapshotSettingsSession(snapshot)
        assert resolve_layer(session, "L1") == endpoint_from_snapshot(snapshot, "L1")
        assert resolve_layer(session, "L3") == endpoint_from_snapshot(snapshot, "L3")

        # 快照生成后再改设置，不得影响已持有的快照
        db.execute(
            update(ModelSettings).values(
                default_base_url="https://changed.example/v1",
            )
        )
        db.commit()
        secret_store.set_secret("settings/default", "changed-key")
        assert endpoint_from_snapshot(snapshot, "L4").api_key == "default-key"
        # 快照条目只存加密 token，明文不能落库
        assert snapshot["layer_overrides"]["L1"]["api_key"] != "vision-key"
        assert (
            secret_store.decrypt_token(
                snapshot["layer_overrides"]["L1"]["api_key"]
            )
            == "vision-key"
        )


def test_worker_uses_snapshot_after_settings_changed(
    engine, session_factory, monkeypatch
) -> None:
    secret_store.set_secret("settings/default", "old-key")
    secret_store.set_secret("layer/L1", "old-vision-key")
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://old.example/v1",
                default_model_name="old-model",
                layer_overrides={
                    "L1": {
                        "base_url": "https://old-vision.example/v1",
                        "has_api_key": True,
                        "model_name": "old-vision-model",
                    }
                },
            )
        )
        db.commit()
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    task_id = _add_task(engine)

    with Session(engine) as db:
        db.execute(
            update(ModelSettings).values(
                default_base_url="https://new.example/v1",
                default_model_name="new-model",
            )
        )
        db.commit()
    secret_store.set_secret("settings/default", "new-key")

    seen: list[tuple[str, str]] = []

    def fake_analyze(video, db, *, progress=None, review_gate=None, review_notes=None):
        # db 是快照伪 Session：读到的必须是任务创建时的配置
        seen.append((resolve_layer(db, "L2").base_url, resolve_layer(db, "L1").api_key))
        _write_cards(video.id)
        return {"l2_count": 1}

    monkeypatch.setattr("apps.analyze.pipeline.p2_analyze.analyze.analyze_video", fake_analyze)
    TaskWorker(session_factory=session_factory).run_once()

    assert seen == [("https://old.example/v1", "old-vision-key")]
    assert _read_task(session_factory, task_id).status == "waiting"


# ---------- 断点恢复 ----------


def test_worker_resumes_running_task_from_artifacts(
    engine, session_factory, monkeypatch
) -> None:
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    task_id = _add_task(engine, status="running", stage="analyzing", progress=45)

    calls: list[str] = []
    _fake_pipeline(monkeypatch, calls=calls)

    worker = TaskWorker(session_factory=session_factory, poll_interval=0.01)
    worker.start()
    try:
        deadline = time.time() + 3.0
        status = None
        while time.time() < deadline:
            status = _read_task(session_factory, task_id).status
            if status == "waiting":
                break
            time.sleep(0.02)
        assert status == "waiting"
    finally:
        worker.stop()

    # 预处理产物已在盘上，续跑时直接进入分析
    assert calls == ["analyze"]
    task = _read_task(session_factory, task_id)
    assert (task.stage, task.progress) == ("awaiting_report_review", 85)


def test_worker_skips_canceled_task(engine, session_factory, monkeypatch) -> None:
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    _add_task(engine, status="canceled", stage="canceled", progress=50)
    calls: list[str] = []
    _fake_pipeline(monkeypatch, calls=calls)

    assert TaskWorker(session_factory=session_factory).run_once() is False
    assert calls == []


# ---------- API 契约与 409 条件 ----------


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(tasks_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_create_task_contract_and_duplicate_409(engine) -> None:
    _add_video(engine)
    client = _client(engine)

    assert client.post("/api/videos/999/analyze-task").status_code == 404

    created = client.post("/api/videos/1/analyze-task")
    assert created.status_code == 201
    assert set(created.json()) == {"task_id"}

    duplicate = client.post("/api/videos/1/analyze-task")
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "该视频已有进行中的拆解任务"

    rows = client.get("/api/tasks").json()
    assert len(rows) == 1
    item = rows[0]
    assert set(item) == {
        "id",
        "video_id",
        "video_title",
        "project_id",
        "archived",
        "show_id",
        "status",
        "stage",
        "stage_label",
        "progress",
        "progress_detail",
        "error",
        "created_at",
        "updated_at",
    }
    assert item["video_title"] == "冰球队长与书呆子女孩"
    assert (item["stage"], item["stage_label"], item["progress"]) == (
        "preprocessing",
        "预处理",
        0,
    )
    assert item["error"] is None


def test_retry_and_cancel_409_conditions(engine) -> None:
    _add_video(engine)
    client = _client(engine)
    task_id = client.post("/api/videos/1/analyze-task").json()["task_id"]

    # 未终态任务不可重试
    retry_pending = client.post(f"/api/tasks/{task_id}/retry")
    assert retry_pending.status_code == 409
    assert retry_pending.json()["detail"] == "仅失败或已取消的任务可以重试"

    canceled = client.post(f"/api/tasks/{task_id}/cancel")
    assert canceled.status_code == 200
    assert canceled.json()["stage"] == "canceled"
    assert client.get("/api/tasks").json()[0]["stage_label"] == "已取消"

    again = client.post(f"/api/tasks/{task_id}/cancel")
    assert again.status_code == 409
    assert again.json()["detail"] == "仅排队中或运行中的任务可以取消"

    retried = client.post(f"/api/tasks/{task_id}/retry")
    assert retried.status_code == 201
    item = client.get("/api/tasks").json()[0]
    assert (item["stage"], item["progress"], item["error"]) == ("preprocessing", 0, None)

    # 已完成任务不可重试
    with Session(engine) as db:
        db.execute(
            update(Task).where(Task.id == task_id).values(status="done", stage="done")
        )
        db.commit()
    done_retry = client.post(f"/api/tasks/{task_id}/retry")
    assert done_retry.status_code == 409
    assert client.post("/api/tasks/9999/retry").status_code == 404
    assert client.post("/api/tasks/9999/cancel").status_code == 404


def test_retry_refreshes_snapshot_for_new_attempt(engine) -> None:
    _add_video(engine)
    client = _client(engine)
    task_id = client.post("/api/videos/1/analyze-task").json()["task_id"]

    secret_store.set_secret("settings/default", "fixed-key")
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://fixed.example/v1",
                default_model_name="fixed-model",
            )
        )
        db.execute(
            update(Task).where(Task.id == task_id).values(status="failed", stage="failed")
        )
        db.commit()

    assert client.post(f"/api/tasks/{task_id}/retry").status_code == 201
    with Session(engine) as db:
        snapshot = db.get(Task, task_id).config_snapshot_json
    assert snapshot["base_url"] == "https://fixed.example/v1"
    assert snapshot["api_key"] != "fixed-key"
    assert secret_store.decrypt_token(snapshot["api_key"]) == "fixed-key"


def test_cancel_releases_project_lock(engine) -> None:
    """取消项目任务时兜底释放项目锁：Worker 已不在执行分支也不悬挂 analyzing。"""
    with Session(engine) as db:
        project = Project(title="测试项目", status="analyzing")
        db.add(project)
        db.commit()
        db.refresh(project)
        db.add(
            Task(
                project_id=project.id,
                status="running",
                stage="analyzing",
                progress=40,
                config_snapshot_json=capture_model_snapshot(db),
            )
        )
        db.commit()
        project_id = project.id
        task_id = db.query(Task.id).order_by(Task.id.desc()).first()[0]

    client = _client(engine)
    assert client.post(f"/api/tasks/{task_id}/cancel").status_code == 200

    with Session(engine) as db:
        assert db.get(Project, project_id).status == "ready"


def test_create_task_conflicts_with_project_task(engine) -> None:
    """项目任务与集任务互斥：项目有进行中任务时，集级入口同样 409。"""
    _add_video(engine)
    with Session(engine) as db:
        project = Project(title="测试项目")
        db.add(project)
        db.commit()
        db.refresh(project)
        video = db.get(Video, 1)
        video.project_id = project.id
        db.add(
            Task(
                project_id=project.id,
                status="running",
                stage="analyzing",
                progress=40,
                config_snapshot_json=capture_model_snapshot(db),
            )
        )
        db.commit()

    conflict = _client(engine).post("/api/videos/1/analyze-task")
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "该视频已有进行中的拆解任务"


def test_retry_clears_repair_json(engine) -> None:
    """全新重跑不带历史打回意见，避免旧修复指令干扰新一轮拆解。"""
    _add_video(engine)
    client = _client(engine)
    task_id = client.post("/api/videos/1/analyze-task").json()["task_id"]
    with Session(engine) as db:
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status="failed",
                stage="failed",
                repair_json={"notes": {"1": [{"scene_id": "S1", "note": "重做"}]}},
            )
        )
        db.commit()

    assert client.post(f"/api/tasks/{task_id}/retry").status_code == 201
    with Session(engine) as db:
        assert db.get(Task, task_id).repair_json is None


def test_analyze_task_reset_clears_outputs(engine, tmp_path, monkeypatch) -> None:
    """「重新拆解」reset=True 时清空既有产物，任务真正从零开始。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _add_video(engine)
    client = _client(engine)
    cards = tmp_path / "work" / "1" / "cards"
    cards.mkdir(parents=True)
    (cards / "l2.json").write_text("{}", encoding="utf-8")

    # 默认创建：产物保留（补缺续跑语义不变）
    first = client.post("/api/videos/1/analyze-task")
    assert first.status_code == 201
    assert (cards / "l2.json").exists()

    # 结束后带 reset 重建：预处理与卡片产物全部清空
    with Session(engine) as db:
        task = db.get(Task, 1)
        task.status = "done"
        task.stage = "done"
        db.commit()
    second = client.post("/api/videos/1/analyze-task", json={"reset": True})
    assert second.status_code == 201
    assert not cards.exists()
    assert not (tmp_path / "work" / "1").exists()

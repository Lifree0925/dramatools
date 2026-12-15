"""视频硬删除端点 DELETE /api/videos/{id} 的行为测试。"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import videos as videos_api
from apps.analyze.models.card import Card
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'video_delete.db'}")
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
    app.include_router(videos_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _add_video(
    engine,
    *,
    video_id: int = 1,
    project_id: int | None = None,
    file_path: str = "",
) -> None:
    with Session(engine) as db:
        db.add(
            Video(
                id=video_id,
                title=f"视频 {video_id}",
                status="preprocessed",
                project_id=project_id,
                file_path=file_path,
            )
        )
        db.commit()


def _add_project(engine) -> int:
    with Session(engine) as db:
        project = Project(title="多集短剧")
        db.add(project)
        db.commit()
        db.refresh(project)
        return project.id


def _add_task(engine, *, video_id: int = 1, status: str = "done") -> int:
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            status=status,
            stage="done" if status == "done" else "preprocessing",
            progress=0,
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _add_show(engine, *, video_id: int) -> tuple[int, int]:
    """建一条带卡片资产的单集报告，返回 show_id 与 card_id。"""
    with Session(engine) as db:
        show = Show(video_id=video_id, title="单集报告")
        db.add(show)
        db.commit()
        db.refresh(show)
        card = Card(show_id=show.id, layer="L1", card_index=0, data_json={"scene": 1})
        db.add(card)
        db.commit()
        db.refresh(card)
        return show.id, card.id


def _make_video_file(data_dir: Path, video_id: int = 1) -> Path:
    path = data_dir / "videos" / f"clip_{video_id}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-video")
    return path


def _make_work_dir(data_dir: Path, video_id: int = 1) -> Path:
    path = data_dir / "work" / str(video_id)
    (path / "cards").mkdir(parents=True, exist_ok=True)
    (path / "cards" / "l1.json").write_text("{}", encoding="utf-8")
    (path / "episodes.json").write_text("[]", encoding="utf-8")
    return path


def test_delete_video_removes_row_tasks_files_and_work_dir(
    engine, session_factory, tmp_path: Path
) -> None:
    video_file = _make_video_file(tmp_path)
    work_dir = _make_work_dir(tmp_path)
    _add_video(engine, video_id=1, file_path=str(video_file))
    _add_video(engine, video_id=2)
    task_id = _add_task(engine, video_id=1, status="done")
    other_task_id = _add_task(engine, video_id=2, status="done")
    _add_show(engine, video_id=1)

    client = _client(engine)
    response = client.delete("/api/videos/1")

    assert response.status_code == 204
    assert response.content == b""
    with session_factory() as db:
        assert db.get(Video, 1) is None
        assert db.get(Task, task_id) is None
        assert db.get(Task, other_task_id) is not None
        assert db.get(Video, 2) is not None
    assert not video_file.exists()
    assert not work_dir.exists()


def test_delete_video_does_not_delete_file_outside_managed_video_directory(
    engine, tmp_path: Path
) -> None:
    private_file = tmp_path.parent / f"outside-{tmp_path.name}.mp4"
    private_file.write_bytes(b"preserve")
    _add_video(engine, file_path=str(private_file))

    assert _client(engine).delete("/api/videos/1").status_code == 204
    assert private_file.read_bytes() == b"preserve"
    private_file.unlink()


def test_delete_video_nulls_show_video_id_and_keeps_report_assets(
    engine, session_factory
) -> None:
    _add_video(engine, video_id=1)
    show_id, card_id = _add_show(engine, video_id=1)

    client = _client(engine)
    response = client.delete("/api/videos/1")

    assert response.status_code == 204
    with session_factory() as db:
        show = db.get(Show, show_id)
        assert show is not None
        assert show.video_id is None
        assert db.get(Card, card_id) is not None


def test_delete_video_in_project_returns_409(engine, session_factory, tmp_path: Path) -> None:
    project_id = _add_project(engine)
    video_file = _make_video_file(tmp_path)
    _add_video(engine, video_id=1, project_id=project_id, file_path=str(video_file))

    client = _client(engine)
    response = client.delete("/api/videos/1")

    assert response.status_code == 409
    assert response.json()["detail"] == "视频在项目中，请先从项目移出"
    with session_factory() as db:
        assert db.get(Video, 1) is not None
    assert video_file.exists()


@pytest.mark.parametrize("status", ["pending", "running", "retrying"])
def test_delete_video_with_active_task_returns_409(
    engine, session_factory, status: str
) -> None:
    _add_video(engine, video_id=1)
    task_id = _add_task(engine, video_id=1, status=status)

    client = _client(engine)
    response = client.delete("/api/videos/1")

    assert response.status_code == 409
    assert response.json()["detail"] == "视频有进行中的任务，请先取消"
    with session_factory() as db:
        assert db.get(Video, 1) is not None
        assert db.get(Task, task_id) is not None


def test_delete_missing_video_returns_404(engine) -> None:
    client = _client(engine)
    response = client.delete("/api/videos/999")

    assert response.status_code == 404
    assert response.json()["detail"] == "视频不存在。"


def test_delete_video_with_missing_file_still_returns_204(
    engine, session_factory, tmp_path: Path
) -> None:
    missing = tmp_path / "videos" / "not-there.mp4"
    _add_video(engine, video_id=1, file_path=str(missing))

    client = _client(engine)
    response = client.delete("/api/videos/1")

    assert response.status_code == 204
    with session_factory() as db:
        assert db.get(Video, 1) is None


def test_file_delete_failure_does_not_block_record_delete(
    engine,
    session_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    video_file = _make_video_file(tmp_path)
    work_dir = _make_work_dir(tmp_path)
    _add_video(engine, video_id=1, file_path=str(video_file))

    def _fail_unlink(self, missing_ok: bool = False):
        raise PermissionError("file is locked")

    monkeypatch.setattr(Path, "unlink", _fail_unlink)

    client = _client(engine)
    with caplog.at_level(logging.WARNING, logger="apps.analyze.api.videos"):
        response = client.delete("/api/videos/1")

    assert response.status_code == 204
    with session_factory() as db:
        assert db.get(Video, 1) is None
    assert "视频文件删除失败" in caplog.text
    # 文件删除失败不影响预处理目录清理
    assert not work_dir.exists()

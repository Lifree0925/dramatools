"""本批次新 API 单测：项目与集号、任务归档/删除、报告审核流。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import projects as projects_api
from apps.analyze.api import reports as reports_api
from apps.analyze.api import videos as videos_api
from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from core.api import tasks as tasks_api
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'batch1.db'}")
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
    app.include_router(projects_api.router)
    app.include_router(tasks_api.router)
    app.include_router(reports_api.router)
    app.include_router(videos_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _add_video(engine, video_id: int = 1, title: str | None = None) -> None:
    with Session(engine) as db:
        db.add(
            Video(
                id=video_id,
                title=title or f"第 {video_id} 集",
                status="preprocessed",
                duration_s=60.0,
            )
        )
        db.commit()


def _add_task(
    engine,
    *,
    video_id: int = 1,
    status: str = "done",
    archived: bool = False,
    project_id: int | None = None,
) -> int:
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            status=status,
            stage=status if status in ("done", "failed", "canceled") else "preprocessing",
            progress=0,
            archived=archived,
            project_id=project_id,
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _create_project(client: TestClient, title: str = "多集短剧") -> dict:
    response = client.post("/api/projects", json={"title": title})
    assert response.status_code == 201
    return response.json()


# ---------- 项目 CRUD 与集号 ----------


def test_project_crud_contract_and_empty_title(engine) -> None:
    client = _client(engine)

    created = client.post("/api/projects", json={"title": "  多集短剧  "})
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "title", "status", "created_at"}
    assert body["title"] == "多集短剧"
    assert body["status"] == "draft"

    for payload in ({"title": "   "}, {}):
        invalid = client.post("/api/projects", json=payload)
        assert invalid.status_code == 422
        assert invalid.json()["detail"] == "项目名称不能为空"

    rows = client.get("/api/projects").json()
    assert len(rows) == 1
    assert set(rows[0]) == {
        "id",
        "title",
        "status",
        "archived",
        "from_trending",
        "video_count",
        "created_at",
    }
    assert rows[0]["archived"] is False
    assert rows[0]["from_trending"] is False
    assert rows[0]["video_count"] == 0

    detail = client.get(f"/api/projects/{body['id']}").json()
    assert set(detail) == {
        "id",
        "title",
        "status",
        "analyzed_models",
        "archived",
        "from_trending",
        "videos",
        "created_at",
    }
    assert detail["analyzed_models"] is None
    assert detail["archived"] is False
    assert detail["from_trending"] is False
    assert detail["videos"] == []

    with Session(engine) as db:
        db.get(Project, body["id"]).analyzed_models = {
            "L1": "vision-model",
            "L2": "text-model",
            "L3": "text-model",
            "L4": "text-model",
        }
        db.commit()
    detail = client.get(f"/api/projects/{body['id']}").json()
    assert detail["analyzed_models"] == {
        "L1": "vision-model",
        "L2": "text-model",
        "L3": "text-model",
        "L4": "text-model",
    }

    missing = client.get("/api/projects/9999")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "项目不存在"


def test_project_detail_orders_videos_by_ep_no_nulls_last(engine) -> None:
    _add_video(engine, 1)
    _add_video(engine, 2)
    _add_video(engine, 3)
    client = _client(engine)
    project = _create_project(client)

    assert client.post(
        f"/api/projects/{project['id']}/videos", json={"video_id": 1}
    ).status_code == 200
    assert client.post(
        f"/api/projects/{project['id']}/videos", json={"video_id": 2}
    ).status_code == 200
    # 调整第一集集号，验证详情按 ep_no 升序而非加入顺序
    patched = client.patch("/api/videos/1", json={"ep_no": 5})
    assert patched.status_code == 200
    assert patched.json() == {"id": 1, "project_id": project["id"], "ep_no": 5}

    # 没有集号的视频排在最后
    with Session(engine) as db:
        video = db.get(Video, 3)
        video.project_id = project["id"]
        video.ep_no = None
        db.commit()

    detail = client.get(f"/api/projects/{project['id']}").json()
    assert [video["id"] for video in detail["videos"]] == [2, 1, 3]
    assert [video["ep_no"] for video in detail["videos"]] == [2, 5, None]
    assert set(detail["videos"][0]) == {
        "id",
        "title",
        "ep_no",
        "status",
        "duration_s",
        "created_at",
    }

    updated = client.patch(
        f"/api/projects/{project['id']}", json={"title": "新剧名"}
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "新剧名"
    empty = client.patch(f"/api/projects/{project['id']}", json={"title": ""})
    assert empty.status_code == 422
    assert empty.json()["detail"] == "项目名称不能为空"


def test_add_video_assigns_min_free_ep_and_enforces_limit(engine) -> None:
    for video_id in range(1, 12):
        _add_video(engine, video_id)
    client = _client(engine)
    project = _create_project(client)

    for video_id in (1, 2, 3):
        response = client.post(
            f"/api/projects/{project['id']}/videos", json={"video_id": video_id}
        )
        assert response.status_code == 200
        assert response.json()["videos"][-1]["ep_no"] == video_id

    # 清空集号后，新视频补最小可用集号（项目视频数未满 10）
    assert client.patch("/api/videos/2", json={"ep_no": None}).status_code == 200
    with Session(engine) as db:
        video_2 = db.get(Video, 2)
        assert video_2.project_id == project["id"]
        assert video_2.ep_no is None
    refill = client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 4})
    assert refill.status_code == 200
    ep_by_id = {item["id"]: item["ep_no"] for item in refill.json()["videos"]}
    assert ep_by_id[4] == 2

    for video_id in range(5, 11):
        assert client.post(
            f"/api/projects/{project['id']}/videos", json={"video_id": video_id}
        ).status_code == 200

    # 10 集封顶；重复加入已有视频仍幂等返回，不受上限影响
    full = client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 11})
    assert full.status_code == 422
    assert full.json()["detail"] == "一个项目最多 10 集"
    again = client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 3})
    assert again.status_code == 200
    assert len(again.json()["videos"]) == 10


def test_patch_ep_no_conflict_range_and_detach(engine) -> None:
    _add_video(engine, 1)
    _add_video(engine, 2)
    _add_video(engine, 3)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 2})

    conflict = client.patch("/api/videos/2", json={"ep_no": 1})
    assert conflict.status_code == 422
    assert conflict.json()["detail"] == "集号已占用"

    out_of_range = client.patch("/api/videos/2", json={"ep_no": 11})
    assert out_of_range.status_code == 422
    assert out_of_range.json()["detail"] == "集号必须在 1-10 之间"

    outsider = client.patch("/api/videos/3", json={"ep_no": 1})
    assert outsider.status_code == 422
    assert outsider.json()["detail"] == "视频未加入项目，无法设置集号"

    assert client.patch("/api/videos/999", json={"ep_no": 1}).status_code == 404

    # 清空集号但保留项目归属；空 body 不改变现状
    cleared = client.patch("/api/videos/2", json={"ep_no": None})
    assert cleared.json() == {"id": 2, "project_id": project["id"], "ep_no": None}
    noop = client.patch("/api/videos/2", json={})
    assert noop.json() == {"id": 2, "project_id": project["id"], "ep_no": None}


def test_delete_project_clears_video_and_task_links(engine) -> None:
    _add_video(engine, 1)
    _add_video(engine, 2)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 2})
    task_id = _add_task(engine, video_id=1, project_id=project["id"])
    work_dir = settings.data_dir / "work" / f"project_{project['id']}"
    (work_dir / "cards").mkdir(parents=True)
    (work_dir / "cards" / "l3.json").write_text("{}", encoding="utf-8")

    deleted = client.delete(f"/api/projects/{project['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/projects/{project['id']}").status_code == 404
    # 项目级注册表/卡片必须随项目删除，否则复用 ID 的新项目会继承旧角色库。
    assert not work_dir.exists()

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Project)) == 0
        videos = db.execute(select(Video).order_by(Video.id)).scalars().all()
        assert [(video.project_id, video.ep_no) for video in videos] == [
            (None, None),
            (None, None),
        ]
        assert db.get(Task, task_id).project_id is None


def test_delete_project_rejects_active_task(engine) -> None:
    _add_video(engine, 1)
    client = _client(engine)
    project = _create_project(client)
    _add_task(engine, project_id=project["id"], status="running")

    response = client.delete(f"/api/projects/{project['id']}")
    assert response.status_code == 409
    assert response.json()["detail"] == "项目有进行中的任务，请先取消"


def test_project_archive_hides_from_default_list_and_archives_tasks(engine) -> None:
    _add_video(engine, 1)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})
    task_id = _add_task(engine, video_id=1, status="done", project_id=project["id"])

    assert client.post("/api/projects/9999/archive").status_code == 404

    archived = client.post(f"/api/projects/{project['id']}/archive")
    assert archived.status_code == 200
    assert archived.json() == {"id": project["id"], "archived": True}

    # 归档项目从默认列表消失，只能通过 archived=true 查询
    assert client.get("/api/projects").json() == []
    rows = client.get("/api/projects", params={"archived": "true"}).json()
    assert [row["id"] for row in rows] == [project["id"]]
    assert rows[0]["archived"] is True
    assert rows[0]["video_count"] == 1

    detail = client.get(f"/api/projects/{project['id']}").json()
    assert detail["archived"] is True

    # 项目下全部任务同步归档，不再出现在默认任务列表
    with Session(engine) as db:
        assert db.get(Project, project["id"]).archived is True
        assert db.get(Task, task_id).archived is True
    assert client.get("/api/tasks").json() == []
    task_rows = client.get("/api/tasks", params={"archived": "true"}).json()
    assert [row["id"] for row in task_rows] == [task_id]


def test_delete_archived_project_removes_tasks_videos_reports_and_files(engine) -> None:
    _add_video(engine, 1)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})
    task_id = _add_task(engine, video_id=1, status="done", project_id=project["id"])

    video_file = settings.data_dir / "videos" / "ep1.mp4"
    video_file.parent.mkdir(parents=True)
    video_file.write_bytes(b"video")
    work_dir = settings.data_dir / "work" / f"project_{project['id']}"
    (work_dir / "cards").mkdir(parents=True)
    (work_dir / "cards" / "l3.json").write_text("{}", encoding="utf-8")
    with Session(engine) as db:
        db.get(Video, 1).file_path = str(video_file)
        db.add(
            Show(
                video_id=1,
                project_id=project["id"],
                title="归档报告",
                report_md="",
                report_json={},
            )
        )
        db.commit()

    assert client.post(f"/api/projects/{project['id']}/archive").status_code == 200
    deleted = client.delete(f"/api/projects/{project['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/api/projects/{project['id']}").status_code == 404
    assert not video_file.exists()
    assert not work_dir.exists()

    with Session(engine) as db:
        assert db.get(Project, project["id"]) is None
        assert db.get(Video, 1) is None
        assert db.get(Task, task_id) is None
        assert db.scalar(select(func.count()).select_from(Show)) == 0


def test_create_project_drops_stale_work_dir_from_reused_id(engine) -> None:
    client = _client(engine)
    first = _create_project(client)
    assert client.delete(f"/api/projects/{first['id']}").status_code == 204

    # 模拟删除清理失败留下的同名目录；SQLite 复用 ID 后创建项目必须兜底清掉。
    stale = settings.data_dir / "work" / f"project_{first['id']}" / "char_anchors.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"project_id": 1, "characters": []}', encoding="utf-8")

    second = _create_project(client)
    assert second["id"] == first["id"]
    assert not stale.exists()


def test_create_project_reuse_existing_returns_same_project(engine) -> None:
    client = _client(engine)
    first = _create_project(client, title="榜单剧")

    reused = client.post(
        "/api/projects", json={"title": "榜单剧", "reuse_existing": True}
    )
    assert reused.status_code == 201
    assert reused.json()["id"] == first["id"]

    # 不启用复用时仍允许同名新建
    fresh = client.post("/api/projects", json={"title": "榜单剧"})
    assert fresh.status_code == 201
    assert fresh.json()["id"] != first["id"]

    # 归档项目不可被榜单幂等逻辑复用，否则新内容会落到隐藏项目里
    for project_id in (first["id"], fresh.json()["id"]):
        assert client.post(f"/api/projects/{project_id}/archive").status_code == 200
    recreated = client.post(
        "/api/projects", json={"title": "榜单剧", "reuse_existing": True}
    )
    assert recreated.status_code == 201
    assert recreated.json()["id"] not in {first["id"], fresh.json()["id"]}


def test_create_project_from_trending_flag(engine) -> None:
    client = _client(engine)

    flagged = client.post(
        "/api/projects", json={"title": "榜单剧", "from_trending": True}
    )
    assert flagged.status_code == 201
    plain = _create_project(client, title="普通剧")

    by_id = {item["id"]: item for item in client.get("/api/projects").json()}
    assert by_id[flagged.json()["id"]]["from_trending"] is True
    assert by_id[plain["id"]]["from_trending"] is False

    assert (
        client.get(f"/api/projects/{flagged.json()['id']}").json()["from_trending"]
        is True
    )
    assert (
        client.get(f"/api/projects/{plain['id']}").json()["from_trending"] is False
    )


def test_reuse_existing_marks_from_trending(engine) -> None:
    client = _client(engine)
    first = _create_project(client, title="榜单剧")
    assert client.get(f"/api/projects/{first['id']}").json()["from_trending"] is False

    # 下载失败重试走同名复用，复用的项目也要补上榜单标记
    reused = client.post(
        "/api/projects",
        json={"title": "榜单剧", "reuse_existing": True, "from_trending": True},
    )
    assert reused.status_code == 201
    assert reused.json()["id"] == first["id"]
    assert client.get(f"/api/projects/{first['id']}").json()["from_trending"] is True


def test_cleanup_projects_hard_deletes_related_rows_and_files(engine) -> None:
    _add_video(engine, 1)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})

    video_file = settings.data_dir / "videos" / "ep1.mp4"
    video_file.parent.mkdir(parents=True)
    video_file.write_bytes(b"video")
    work_dir = settings.data_dir / "work" / "1" / "frames"
    work_dir.mkdir(parents=True)
    (work_dir / "f.jpg").write_bytes(b"jpg")
    project_work = settings.data_dir / "work" / f"project_{project['id']}" / "cards"
    project_work.mkdir(parents=True)
    (project_work / "l3.json").write_text("{}", encoding="utf-8")
    download_dir = (
        settings.data_dir / "videos" / f"{project['id']}-Clean Name"
    )
    download_dir.mkdir(parents=True)

    with Session(engine) as db:
        video = db.get(Video, 1)
        video.file_path = str(video_file)
        db.add(
            Show(
                video_id=1,
                project_id=project["id"],
                title="旧报告",
                report_md="",
                report_json={},
            )
        )
        db.commit()
    _add_task(engine, video_id=1, project_id=project["id"])

    response = client.post(
        "/api/projects/cleanup", json={"project_ids": [project["id"]]}
    )
    assert response.status_code == 200
    assert response.json() == {"deleted_projects": 1, "deleted_videos": 1}
    assert not video_file.exists()
    assert not work_dir.exists()
    assert not project_work.exists()
    assert not download_dir.exists()

    with Session(engine) as db:
        assert db.get(Project, project["id"]) is None
        assert db.get(Video, 1) is None
        assert db.scalar(select(func.count()).select_from(Show)) == 0
        assert db.scalar(select(func.count()).select_from(Task)) == 0


def test_cleanup_sources_hard_deletes_unassigned_videos(engine) -> None:
    _add_video(engine, 1)
    _add_video(engine, 2)
    client = _client(engine)
    video_file = settings.data_dir / "videos" / "local1.mp4"
    video_file.parent.mkdir(parents=True)
    video_file.write_bytes(b"video")
    work_dir = settings.data_dir / "work" / "1" / "frames"
    work_dir.mkdir(parents=True)
    (work_dir / "f.jpg").write_bytes(b"jpg")

    with Session(engine) as db:
        video = db.get(Video, 1)
        video.source_type = "local"
        video.file_path = str(video_file)
        db.add(Show(video_id=1, title="本地报告", report_md="", report_json={}))
        db.commit()
    _add_task(engine, video_id=1, status="done")

    response = client.post(
        "/api/projects/cleanup", json={"source_types": ["local"]}
    )
    assert response.status_code == 200
    assert response.json() == {"deleted_projects": 0, "deleted_videos": 1}
    assert not video_file.exists()
    assert not work_dir.exists()
    with Session(engine) as db:
        assert db.get(Video, 1) is None
        assert db.get(Video, 2) is not None
        assert db.scalar(select(func.count()).select_from(Show)) == 0
        assert db.scalar(select(func.count()).select_from(Task)) == 0


def test_cleanup_projects_rejects_active_task(engine) -> None:
    _add_video(engine, 1)
    client = _client(engine)
    project = _create_project(client)
    client.post(f"/api/projects/{project['id']}/videos", json={"video_id": 1})
    _add_task(engine, video_id=1, project_id=project["id"], status="running")

    response = client.post(
        "/api/projects/cleanup", json={"project_ids": [project["id"]]}
    )
    assert response.status_code == 409
    assert "进行中的任务" in response.json()["detail"]
    with Session(engine) as db:
        assert db.get(Project, project["id"]) is not None
        assert db.get(Video, 1) is not None

    assert (
        client.post("/api/projects/cleanup", json={"project_ids": []}).status_code
        == 422
    )


# ---------- 任务归档与删除 ----------


def test_task_archive_and_list_filter(engine) -> None:
    _add_video(engine)
    client = _client(engine)
    done_id = _add_task(engine, status="done")
    failed_id = _add_task(engine, status="failed")
    pending_id = _add_task(engine, status="pending")

    rejected = client.post(f"/api/tasks/{failed_id}/archive")
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "仅完成的任务可以归档"

    archived = client.post(f"/api/tasks/{done_id}/archive")
    assert archived.status_code == 200
    assert archived.json() == {"id": done_id, "archived": True}

    # 默认列表只含未归档任务
    active = client.get("/api/tasks").json()
    assert {item["id"] for item in active} == {failed_id, pending_id}
    assert all(item["archived"] is False for item in active)
    assert set(active[0]) >= {"id", "project_id", "archived"}

    archived_rows = client.get("/api/tasks", params={"archived": "true"}).json()
    assert [item["id"] for item in archived_rows] == [done_id]
    assert archived_rows[0]["archived"] is True
    assert archived_rows[0]["project_id"] is None


def test_task_delete_conditions(engine) -> None:
    _add_video(engine)
    client = _client(engine)
    pending_id = _add_task(engine, status="pending")
    running_id = _add_task(engine, status="running")
    retrying_id = _add_task(engine, status="retrying")
    done_id = _add_task(engine, status="done")
    failed_id = _add_task(engine, status="failed")
    canceled_id = _add_task(engine, status="canceled")
    archived_id = _add_task(engine, status="done", archived=True)

    for task_id in (pending_id, running_id, retrying_id):
        response = client.delete(f"/api/tasks/{task_id}")
        assert response.status_code == 409
        assert response.json()["detail"] == "进行中的任务不能删除"

    blocked = client.delete(f"/api/tasks/{done_id}")
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "完成的任务请先归档"

    for task_id in (failed_id, canceled_id, archived_id):
        assert client.delete(f"/api/tasks/{task_id}").status_code == 204

    with Session(engine) as db:
        remaining = set(db.execute(select(Task.id)).scalars())
    assert remaining == {pending_id, running_id, retrying_id, done_id}

    missing = client.delete("/api/tasks/9999")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "任务不存在"


# ---------- 报告审核流 ----------


def _add_show(engine, video_id: int = 1, review_status: str = "pending") -> int:
    with Session(engine) as db:
        show = Show(video_id=video_id, title="待审报告", review_status=review_status)
        db.add(show)
        db.commit()
        db.refresh(show)
        return show.id


def test_legacy_pending_report_requires_task_review(engine) -> None:
    _add_video(engine)
    with Session(engine) as db:
        task = Task(video_id=1, status="waiting", stage="awaiting_report_review")
        db.add(task)
        db.flush()
        show = Show(video_id=1, task_id=task.id, title="待审报告")
        db.add(show)
        db.commit()
        task_id, show_id = task.id, show.id

    client = _client(engine)
    for status in ("pending", "approved", "all"):
        assert client.get("/api/shows", params={"status": status}).json() == []
    invalid = client.get("/api/shows", params={"status": "draft"})
    assert invalid.status_code == 422

    for method, suffix in (("GET", ""), ("POST", "/approve"), ("POST", "/reject")):
        response = client.request(method, f"/api/shows/{show_id}{suffix}")
        assert response.status_code == 409
        assert response.json()["detail"]["task_id"] == task_id
    with Session(engine) as db:
        assert db.get(Show, show_id).review_status == "pending"


def test_approve_show_is_idempotent_and_enters_library(engine) -> None:
    _add_video(engine)
    show_id = _add_show(engine, review_status="approved")
    client = _client(engine)

    approved = client.post(f"/api/shows/{show_id}/approve")
    assert approved.status_code == 200
    assert approved.json() == {"id": show_id, "review_status": "approved"}

    again = client.post(f"/api/shows/{show_id}/approve")
    assert again.status_code == 200
    assert again.json() == {"id": show_id, "review_status": "approved"}

    rows = client.get("/api/shows").json()
    assert [row["id"] for row in rows] == [show_id]
    assert rows[0]["review_status"] == "approved"
    assert client.get("/api/shows", params={"status": "pending"}).json() == []

    assert client.post("/api/shows/9999/approve").status_code == 404


def test_reject_show_deletes_children_and_keeps_work_files(engine, tmp_path) -> None:
    _add_video(engine)
    show_id = _add_show(engine, review_status="approved")
    with Session(engine) as db:
        db.add(Card(show_id=show_id, layer="L2", card_index=0, data_json={"a": 1}))
        db.add(Hook(show_id=show_id, ep=1, category="反转", strength=4))
        db.add(
            Debt(
                show_id=show_id,
                content="一笔债",
                established_at="EP1 @ 1s",
                witnesses_json=[],
            )
        )
        db.commit()

    work_file = tmp_path / "work" / "1" / "report.md"
    work_file.parent.mkdir(parents=True)
    work_file.write_text("报告产物", encoding="utf-8")

    client = _client(engine)
    rejected = client.post(f"/api/shows/{show_id}/reject")
    assert rejected.status_code == 204

    with Session(engine) as db:
        assert db.get(Show, show_id) is None
        assert db.scalar(select(func.count()).select_from(Card)) == 0
        assert db.scalar(select(func.count()).select_from(Hook)) == 0
        assert db.scalar(select(func.count()).select_from(Debt)) == 0
    # 产物目录保留，允许用户重新拆解
    assert work_file.is_file()

    assert client.get(f"/api/shows/{show_id}").status_code == 404
    assert client.post("/api/shows/9999/reject").status_code == 404

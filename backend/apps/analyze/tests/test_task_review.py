"""人工审定至报告入库的回归测试。"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_p3p4 import _cards
from test_tasks import (
    _add_task,
    _add_video,
    _prepare_episodes,
    # pytest 跨文件共享 fixture：本文件未直接引用，导入即向 pytest 注册
    engine,  # noqa: F401
    isolated_data_dir,  # noqa: F401
    session_factory,  # noqa: F401
)

from apps.analyze.api import reports, review
from apps.analyze.models.show import Show
from core.api import tasks
from core.config import settings
from core.database import get_db
from core.models.task import Task
from core.tasks.worker import TaskWorker


@pytest.fixture(autouse=True)
def _offline_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    # 发布报告会触发渲染，单测不访问内网榜单服务。
    monkeypatch.setattr(settings, "ranking_api_base", "")


def _save(client, url, revision, item, *, value=None):
    return client.patch(
        url,
        json={
            "revision": revision,
            "item_id": item["id"],
            "value": item["value"] if value is None else value,
            "status": "confirmed" if value is None else "corrected",
        },
    )


def test_review_and_publish_each_task_independently(engine, session_factory):  # noqa: F811 - fixture 参数
    app = FastAPI()
    for router in (review.router, reports.router, tasks.router):
        app.include_router(router)

    def override_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    _add_video(engine, status="preprocessed")
    _prepare_episodes()
    cards_dir = settings.data_dir / "work" / "1" / "cards"
    cards_dir.mkdir()
    frame = cards_dir.parent / "frames" / "ep1_s1_0.jpg"
    frame.parent.mkdir()
    frame.write_bytes(b"\xff\xd8test-frame")
    cards = _cards()
    # 自动预审会直接确认无风险的 L1；这里清空 who 模拟需要人工核对的场景。
    cards["l1"]["cards"][0]["who"] = []
    for layer, payload in cards.items():
        (cards_dir / f"{layer}.json").write_text(json.dumps(payload), encoding="utf-8")
    task_id = _add_task(engine)
    worker = TaskWorker(session_factory=session_factory)
    url = f"/api/tasks/{task_id}/review"

    with TestClient(app) as client:
        assert client.post(f"{url}/approve", json={"revision": 1}).status_code == 409
        assert worker.run_once()
        with session_factory() as db:
            assert db.get(Task, task_id).stage == "awaiting_report_review"
            assert db.scalar(select(Show)) is None

        response = client.get(url)
        assert response.status_code == 200, response.text
        data = response.json()
        assert {item["layer"] for item in data["items"]} == {"L1", "L2", "L3", "L4"}
        initial_revision = data["revision"]
        assert client.post(f"{url}/approve", json={"revision": initial_revision}).status_code == 409
        scene = next(item for item in data["items"] if item["layer"] == "L1")
        group = {"revision": initial_revision, "item_ids": [scene["id"]]}
        batch = client.post(f"{url}/confirm-batch", json=group)
        assert batch.status_code == 200, batch.text
        data = batch.json()
        assert client.post(f"{url}/confirm-batch", json=group).status_code == 409
        for item in data["items"]:
            if item["status"] != "pending":
                continue
            response = _save(client, url, data["revision"], item)
            assert response.status_code == 200, response.text
            data = response.json()
        assert client.post(f"{url}/approve", json={"revision": initial_revision}).status_code == 409

        scene = next(item for item in data["items"] if item["layer"] == "L1")
        correction = {**scene["value"], "physical_action": "角色A走到窗边"}
        assert _save(client, url, initial_revision, scene, value=correction).status_code == 409
        response = _save(client, url, data["revision"], scene, value=correction)
        assert response.status_code == 200, response.text
        data = response.json()
        assert {item["layer"] for item in data["items"] if item["status"] == "pending"} == {"L2", "L3", "L4"}
        assert client.post(f"{url}/approve", json={"revision": data["revision"]}).status_code == 409
        for item in data["items"]:
            if item["status"] == "pending":
                response = _save(client, url, data["revision"], item)
                assert response.status_code == 200, response.text
                data = response.json()

        body = {"revision": data["revision"]}
        response = client.post(f"{url}/approve", json=body)
        assert response.status_code == 200, response.text
        show_id = response.json()["show_id"]
        assert client.post(f"{url}/approve", json=body).json() == {"show_id": show_id}
        detail = client.get(f"/api/shows/{show_id}").json()
        assert detail["has_review"] is False
        assert detail["task_id"] == task_id
        assert "角色A走到窗边" in detail["report"]
        evidence = client.get(f"{url}/items/{scene['id']}/frames/{frame.name}")
        assert evidence.status_code == 200
        assert evidence.content == frame.read_bytes()

        for gone in (client.get(url), _save(client, url, body["revision"], scene)):
            assert gone.status_code == 409
            assert gone.json()["detail"]["show_id"] == show_id

        next_id = _add_task(engine)
        assert next_id > task_id
        assert worker.run_once()
        next_review = client.get(f"/api/tasks/{next_id}/review").json()
        task_rows = {row["id"]: row for row in client.get("/api/tasks").json()}
        assert next_review["show_id"] is None
        assert task_rows[next_id]["show_id"] is None
        # 审核完成的任务保留在列表里，并带上正式报告入口。
        assert task_rows[task_id]["show_id"] == show_id
        assert task_rows[task_id]["status"] == "done"
        with session_factory() as db:
            task = db.get(Task, task_id)
            assert task is not None
            assert (task.status, task.stage, task.progress) == ("done", "done", 100)
            assert task.review_json is None
            formal = db.get(Show, show_id)
            assert formal.task_id is None
            assert formal.review_task_id == task_id
            assert formal.report_json["cards"]["l1"]["cards"][0]["physical_action"] == "角色A走到窗边"


def test_anchor_confirmation_is_shared_only_within_video(engine, session_factory):  # noqa: F811 - fixture 参数
    app = FastAPI()
    app.include_router(review.router)

    def override_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    _add_video(engine, video_id=1)
    _add_video(engine, video_id=2)
    task_id = _add_task(engine, status="waiting", stage="awaiting_report_review")
    with session_factory() as db:
        task = db.get(Task, task_id)
        task.review_json = {
            "title": "双集审核",
            "revision": 1,
            "items": [
                {"id": item, "video_id": video, "frames": [], "status": "pending"}
                for item, video in (("L1-1", 1), ("L1-2", 1), ("L1-3", 2))
            ],
            "media": {
                "1": {
                    "anchors": [{"char_key": "角色A", "frame": "one.jpg"}],
                    "frames": {"one.jpg": "first.jpg"},
                },
                "2": {
                    "anchors": [{"char_key": "角色A", "frame": "two.jpg"}],
                    "frames": {"two.jpg": "second.jpg"},
                },
            },
        }
        db.commit()

    url = f"/api/tasks/{task_id}/review"
    confirm_url = f"{url}/anchors/confirm"
    request = {"revision": 1, "item_id": "L1-1", "char_key": "角色A", "frame": "one.jpg"}
    with TestClient(app) as client:
        before = client.get(url).json()
        assert [item["anchors"][0]["confirmed"] for item in before["items"]] == [False] * 3
        assert client.post(confirm_url, json={**request, "frame": "two.jpg"}).status_code == 404

        response = client.post(confirm_url, json=request)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["revision"] == 2
        first, second, other = [item["anchors"][0] for item in result["items"]]
        assert first == second
        assert first["confirmed"] is True
        assert first["confirmed_at"]
        assert other == {"char_key": "角色A", "frame": "two.jpg", "desc": "", "confirmed": False}
        assert [item["status"] for item in result["items"]] == ["pending"] * 3
        assert client.post(confirm_url, json=request).status_code == 409
        assert client.get(url).json() == result

        with session_factory() as db:
            task = db.get(Task, task_id)
            assert task.review_json["media"]["1"]["anchors"][0] == first
            task.status = task.stage = "done"
            db.commit()

        response = client.post(
            confirm_url,
            json={**request, "revision": 2, "item_id": "L1-3", "frame": "two.jpg"},
        )
        assert response.status_code == 409
        assert client.get(url).json()["items"] == result["items"]

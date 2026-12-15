"""审核预审规则与角色锚点编辑/新增回归。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import review as review_api
from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from apps.analyze.services.task_review import prepare_review
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'anchors_edit.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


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


def _add_video(engine, video_id: int = 1, project_id: int | None = None) -> None:
    with Session(engine) as db:
        if project_id is not None and db.get(Project, project_id) is None:
            db.add(Project(id=project_id, title="测试项目"))
        db.add(Video(id=video_id, title="测试剧", status="preprocessed",
                     project_id=project_id, duration_s=60.0))
        db.commit()


def _scene(scene_id: str, *, who: tuple[str, ...] = ("角色A",), conflict: bool = False) -> dict:
    return {
        "scene_id": scene_id,
        "who": list(who),
        "location": "客厅/白天",
        "physical_action": "角色A站在门边",
        "emotion": ["紧张"],
        "wardrobe_props": [],
        "shot_type": "中景",
        "on_screen_text": {
            "burned_subtitle": "",
            "ui_overlay": "",
            "conflict_with_dialog": conflict,
        },
        "review": False,
        "evidence": {"ep": 1, "t": [0.0, 2.0], "frames": []},
    }


def _write_cards(scenes: list[dict]) -> None:
    cards_dir = settings.data_dir / "work" / "1" / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    payloads = {
        "l1": {"cards": scenes},
        "l2": {"ep": 1, "beats": [], "ep_function": "定调",
               "ending_hook": {"evidence": {"ep": 1, "t": [], "frames": []}},
               "debt_sugar_net": {}, "reversal_count": 0, "reversal_positions": [],
               "conflict": False},
        "l3": {"debts": [], "info_gaps": [], "villain_escalations": [],
               "victory_rhythm": [], "partial": True},
        "l4": {"engines": [], "hook_analysis": {}, "hook_distribution": {},
               "borrow_checklist": [], "partial": True},
    }
    for name, payload in payloads.items():
        (cards_dir / f"{name}.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


def _prepare(engine) -> dict:
    with Session(engine) as db:
        task = Task(video_id=1, status="waiting", stage="awaiting_report_review")
        db.add(task)
        db.commit()
        db.refresh(task)
        prepare_review(task, db)
        return task.review_json


# ---------- 自动预审 ----------


def test_prepare_review_only_risky_l1_needs_review(engine) -> None:
    _add_video(engine)
    _write_cards([
        _scene("EP1-S1"),
        _scene("EP1-S2", who=("角色A", "角色B")),
        _scene("EP1-S3", who=("角色A", "未知角色")),
        _scene("EP1-S4", who=()),
        _scene("EP1-S5", conflict=True),
    ])

    data = _prepare(engine)
    l1 = {item["label"]: item["status"] for item in data["items"] if item["layer"] == "L1"}
    assert l1 == {
        "EP1-S1": "confirmed",
        "EP1-S2": "pending",
        "EP1-S3": "pending",
        "EP1-S4": "pending",
        "EP1-S5": "pending",
    }
    # 集卡与全剧摘要继续由 AI 预审通过。
    assert all(item["status"] == "confirmed" for item in data["items"] if item["layer"] != "L1")


def test_prepare_review_anchor_desc_prefers_local_then_registry(engine) -> None:
    _add_video(engine, project_id=1)
    _write_cards([_scene("EP1-S1")])
    work = settings.data_dir / "work" / "1"
    (work / "frames").mkdir(parents=True)
    for name in ("ep1_s1_0.jpg", "ep1_s2_0.jpg"):
        (work / "frames" / name).write_bytes(b"\xff\xd8frame")
    (work / "char_anchors.json").write_text(json.dumps({
        "anchors": [{"char_key": "角色A", "ref_frame": "ep1_s1_0.jpg", "desc": "本集描述"}],
    }, ensure_ascii=False), encoding="utf-8")
    registry_dir = settings.data_dir / "work" / "project_1"
    registry_dir.mkdir(parents=True)
    (registry_dir / "char_anchors.json").write_text(json.dumps({
        "characters": [
            {"char_key": "角色A", "desc": "注册表描述",
             "appearances": [{"video_id": 1, "ref_frame": "ep1_s1_0.jpg"}]},
            {"char_key": "角色B", "desc": "注册表B",
             "appearances": [{"video_id": 1, "ref_frame": "ep1_s2_0.jpg"}]},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    data = _prepare(engine)
    anchors = {a["char_key"]: a for a in data["media"]["1"]["anchors"]}
    assert anchors["角色A"] == {
        "char_key": "角色A", "frame": "ep1_s1_0.jpg",
        "desc": "本集描述", "confirmed": False,
    }
    assert anchors["角色B"]["desc"] == "注册表B"
    assert anchors["角色B"]["confirmed"] is False


# ---------- 锚点编辑 ----------


def _payload(media: dict) -> dict:
    return {
        "revision": 1,
        "legacy_show_id": None,
        "project": False,
        "title": "测试剧",
        "meta": {"title": "测试剧", "ep_count": 1, "total_episodes": 1},
        "items": [
            {"id": "L1-1", "layer": "L1", "label": "EP1-S1", "video_id": 1, "ep": 1,
             "original": {}, "value": {}, "status": "confirmed", "t": [], "frames": []},
        ],
        "media": media,
        "anchor_names": {},
    }


def _media() -> dict:
    return {
        "1": {
            "frames": {"ep1_s1_0.jpg": "blob-a", "ep1_s2_0.jpg": "blob-b"},
            "anchors": [{
                "char_key": "角色A", "frame": "ep1_s1_0.jpg",
                "desc": "短发女主", "confirmed": False,
            }],
        }
    }


def _add_review_task(engine, payload: dict) -> int:
    with Session(engine) as db:
        task = Task(video_id=1, status="waiting", stage="awaiting_report_review",
                    progress=85, review_json=payload)
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def test_anchor_edit_updates_name_desc_and_frame(engine) -> None:
    _add_video(engine)
    task_id = _add_review_task(engine, _payload(_media()))
    client = _client(engine)
    url = f"/api/tasks/{task_id}/review/anchors/角色A"

    response = client.patch(url, json={
        "revision": 1, "name": "  顾言  ", "desc": "长发女主", "frame": "ep1_s2_0.jpg",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revision"] == 2
    assert body["anchor_names"] == {"角色A": "顾言"}
    assert body["items"][0]["anchors"][0] == {
        "char_key": "角色A", "frame": "ep1_s2_0.jpg",
        "desc": "长发女主", "name": "顾言", "confirmed": False,
    }

    assert client.patch(url, json={"revision": 2, "frame": "missing.jpg"}).status_code == 422
    assert client.patch(url, json={"revision": 2, "frame": "missing.jpg"}).json()["detail"] == (
        "参照帧不属于该角色所在的视频"
    )
    assert client.patch(url, json={"revision": 2, "name": "角" * 21}).status_code == 422
    assert client.patch(url, json={"revision": 2, "desc": "字" * 201}).status_code == 422
    assert client.patch(url, json={"revision": 2}).status_code == 422
    assert client.patch(
        f"/api/tasks/{task_id}/review/anchors/角色Z", json={"revision": 2, "name": "顾言"}
    ).status_code == 404
    assert client.patch(url, json={"revision": 1, "name": "顾言"}).status_code == 409


def test_anchor_edit_only_touches_matching_video_for_frame(engine) -> None:
    _add_video(engine, video_id=1)
    _add_video(engine, video_id=2)
    media = {
        "1": {"frames": {"a.jpg": "blob-a"},
              "anchors": [{"char_key": "角色A", "frame": "a.jpg", "desc": "", "confirmed": False}]},
        "2": {"frames": {"b.jpg": "blob-b"},
              "anchors": [{"char_key": "角色A", "frame": "b.jpg", "desc": "", "confirmed": False}]},
    }
    payload = _payload(media)
    payload["items"].append({
        "id": "L1-2", "layer": "L1", "label": "EP2-S1", "video_id": 2, "ep": 2,
        "original": {}, "value": {}, "status": "confirmed", "t": [], "frames": [],
    })
    task_id = _add_review_task(engine, payload)
    client = _client(engine)
    url = f"/api/tasks/{task_id}/review/anchors/角色A"

    body = client.patch(url, json={"revision": 1, "desc": "统一描述", "frame": "a.jpg"}).json()
    first, second = [item["anchors"][0] for item in body["items"]]
    assert first["desc"] == second["desc"] == "统一描述"
    assert first["frame"] == "a.jpg"
    # 帧只属于第 1 集，不能把第 2 集锚点指到不存在的帧上。
    assert second["frame"] == "b.jpg"


# ---------- 项目角色库 ----------


def test_anchor_library_reads_project_registry(engine) -> None:
    _add_video(engine, project_id=1)
    registry_dir = settings.data_dir / "work" / "project_1"
    registry_dir.mkdir(parents=True)
    (registry_dir / "char_anchors.json").write_text(json.dumps({
        "project_id": 1,
        "characters": [
            {"char_key": "角色A", "desc": "女主描述", "appearances": [
                {"video_id": 1, "ep_no": 1, "ref_frame": "ep1_s1_0.jpg"},
                {"video_id": 2, "ep_no": 2, "ref_frame": "ep2_s1_0.jpg"},
            ], "states": [
                {"ep_no": 1, "video_id": 1, "desc": "女主旧造型", "ref_frame": "ep1_s1_0.jpg"},
                {"ep_no": 2, "video_id": 2, "desc": "女主描述", "ref_frame": "ep2_s1_0.jpg"},
            ]},
            {"char_key": "角色B", "desc": "男主描述", "appearances": []},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    with Session(engine) as db:
        task = Task(video_id=1, status="waiting", stage="awaiting_report_review")
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id

    response = _client(engine).get(f"/api/tasks/{task_id}/review/anchor-library")
    assert response.status_code == 200, response.text
    characters = {item["char_key"]: item for item in response.json()["characters"]}
    assert set(characters) == {"角色A", "角色B"}
    assert characters["角色A"]["desc"] == "女主描述"
    assert characters["角色A"]["latest"] == {"video_id": 2, "ref_frame": "ep2_s1_0.jpg"}
    assert [item["video_id"] for item in characters["角色A"]["appearances"]] == [1, 2]
    assert [state["ep_no"] for state in characters["角色A"]["states"]] == [1, 2]
    assert characters["角色A"]["states"][0]["desc"] == "女主旧造型"
    assert characters["角色B"]["latest"] is None
    assert characters["角色B"]["states"] == []


# ---------- 新增锚点 ----------


def test_anchor_create_success_and_validation(engine) -> None:
    _add_video(engine)
    task_id = _add_review_task(engine, _payload(_media()))
    client = _client(engine)
    url = f"/api/tasks/{task_id}/review/anchors"

    created = client.post(url, json={
        "revision": 1, "video_id": 1, "name": "顾言",
        "frame": "ep1_s2_0.jpg", "desc": "补充女主",
    })
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["revision"] == 2
    assert body["anchor_names"] == {"顾言": "顾言"}
    anchors = body["items"][0]["anchors"]
    assert {"char_key": "顾言", "frame": "ep1_s2_0.jpg",
            "desc": "补充女主", "confirmed": True} in anchors

    # 同名角色在该视频内只能有一个。
    duplicate = client.post(url, json={
        "revision": 2, "video_id": 1, "name": "顾言", "frame": "ep1_s2_0.jpg",
    })
    assert duplicate.status_code == 409
    duplicate_existing = client.post(url, json={
        "revision": 2, "video_id": 1, "name": "角色A", "frame": "ep1_s2_0.jpg",
    })
    assert duplicate_existing.status_code == 409

    assert client.post(url, json={
        "revision": 2, "video_id": 1, "name": "角色C", "frame": "missing.jpg",
    }).status_code == 422
    assert client.post(url, json={
        "revision": 2, "video_id": 1, "name": "", "frame": "ep1_s2_0.jpg",
    }).status_code == 422
    assert client.post(url, json={
        "revision": 2, "video_id": 1, "name": "角" * 21, "frame": "ep1_s2_0.jpg",
    }).status_code == 422
    assert client.post(url, json={
        "revision": 2, "video_id": 1, "name": "角色C", "frame": "ep1_s2_0.jpg", "desc": "字" * 201,
    }).status_code == 422
    assert client.post(url, json={
        "revision": 2, "video_id": 9, "name": "角色C", "frame": "ep1_s2_0.jpg",
    }).status_code == 404


def test_anchor_create_rejects_renamed_display_name(engine) -> None:
    _add_video(engine)
    task_id = _add_review_task(engine, _payload(_media()))
    client = _client(engine)
    base = f"/api/tasks/{task_id}/review"
    assert client.patch(f"{base}/anchors/角色A", json={"revision": 1, "name": "顾言"}).status_code == 200

    response = client.post(f"{base}/anchors", json={
        "revision": 2, "video_id": 1, "name": "顾言", "frame": "ep1_s2_0.jpg",
    })
    assert response.status_code == 409

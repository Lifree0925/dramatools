"""审核流改造：自动预审、打回修复、锚点改名。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import review as review_api
from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.services.task_review import prepare_review
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task
from core.tasks.worker import TaskWorker


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'review_flow.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # 发布报告会触发渲染，单测不访问内网榜单服务。
    monkeypatch.setattr(settings, "ranking_api_base", "")


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(review_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _add_video(engine, video_id: int = 1) -> None:
    with Session(engine) as db:
        db.add(Video(id=video_id, title="测试剧", status="preprocessed", duration_s=60.0))
        db.commit()


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")


# ---------- 卡片构造 ----------


def _scene(
    scene_id: str = "EP1-S1",
    *,
    review: bool = False,
    conflict: bool = False,
    who: tuple[str, ...] = ("角色A",),
) -> dict:
    return {
        "scene_id": scene_id,
        "who": list(who),
        "location": "客厅/白天",
        "physical_action": "角色A站在门边",
        "emotion": ["紧张"],
        "wardrobe_props": ["红色外套"],
        "shot_type": "中景",
        "on_screen_text": {
            "burned_subtitle": "",
            "ui_overlay": "",
            "conflict_with_dialog": conflict,
        },
        "review": review,
        "evidence": {"ep": 1, "t": [0.0, 4.0], "frames": []},
    }


def _episode_value(*, conflict: bool = False) -> dict:
    return {
        "ep": 1,
        "beats": [
            {
                "seq": 1,
                "summary": "角色A把真相说了一半。",
                "scene_refs": ["EP1-S1"],
                "t": [0.0, 4.0],
            }
        ],
        "ep_function": "定调",
        "emotion": {
            "valence": -2,
            "intensity": 4,
            "reason": "角色B误会角色A，愤怒离场。",
        },
        "ending_hook": {
            "category": "危机",
            "strength": 4,
            "evidence": {"ep": 1, "t": [3.0, 4.0], "frames": []},
        },
        "debt_sugar_net": {
            "type": "debt",
            "content": "角色B误会角色A，愤怒离场",
            "public_witness": False,
            "evidence": {"ep": 1, "t": [2.0, 3.0], "frames": []},
        },
        "reversal_count": 0,
        "reversal_positions": [],
        "conflict": conflict,
    }


def _arc_value() -> dict:
    return {
        "debts": [
            {
                "content": "角色B误以为角色A背叛",
                "established_at": {"ep": 1, "t": 6.0},
                "witnesses": ["角色C"],
                "escalations": [],
                "expected_payoff_episode": None,
            }
        ],
        "info_gaps": [],
        "villain_escalations": [],
        "victory_rhythm": [],
        "partial": True,
    }


def _show_value() -> dict:
    return {
        "engines": [{"engine": "逆袭", "evidence_eps": [1]}],
        "hook_analysis": {
            "per_episode": [{"ep": 1, "category": "危机", "strength": 4}],
            "intensity_curve_note": "单集以危机收尾",
        },
        "hook_distribution": {
            "危机": 1,
            "反转": 0,
            "揭秘": 0,
            "误会": 0,
            "新角色新威胁": 0,
            "情感未决": 0,
        },
        "hook_distribution_note": "单集样本，分布统计需多集",
        "borrow_checklist": [
            {
                "q_no": 9,
                "question": "集末钩子怎么留",
                "answer": "角色A在误会最深处切断。",
                "evidence": {"ep": 1, "t": [3.0, 4.0], "frames": []},
            }
        ],
        "partial": True,
    }


def _item(item_id, layer, label, value, *, video_id=None, ep=None, status="confirmed"):
    return {
        "id": item_id,
        "layer": layer,
        "label": label,
        "video_id": video_id,
        "ep": ep,
        "original": value,
        "value": value,
        "status": status,
        "t": [],
        "frames": [],
    }


def _payload(*, statuses: dict | None = None) -> dict:
    statuses = statuses or {}

    def status(item_id: str) -> str:
        return statuses.get(item_id, "confirmed")

    return {
        "revision": 1,
        "legacy_show_id": None,
        "project": False,
        "title": "测试剧",
        "meta": {
            "title": "测试剧",
            "ep_count": 1,
            "total_episodes": 1,
            "subtitle_sources": ["asr"],
            "frame_observed": True,
            "duration_s": 60.0,
            "ep": 1,
        },
        "items": [
            _item("L1-1", "L1", "EP1-S1", _scene(), video_id=1, ep=1, status=status("L1-1")),
            _item("L2-2", "L2", "EP1 集卡", _episode_value(), video_id=1, ep=1, status=status("L2-2")),
            _item("L3-3", "L3", "情绪债与信息差", _arc_value(), status=status("L3-3")),
            _item("L4-4", "L4", "全剧引擎与借鉴清单", _show_value(), status=status("L4-4")),
        ],
        "media": {},
        "anchor_names": {},
    }


def _add_review_task(
    engine, payload, *, video_id: int | None = 1, project_id: int | None = None
) -> int:
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            project_id=project_id,
            status="waiting",
            stage="awaiting_report_review",
            progress=85,
            review_json=payload,
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


# ---------- 自动预审 ----------


def test_prepare_review_auto_confirms_safe_items(engine) -> None:
    _add_video(engine)
    cards_dir = settings.data_dir / "work" / "1" / "cards"
    cards_dir.mkdir(parents=True)
    scenes = [
        _scene("EP1-S1", review=True),
        _scene("EP1-S2", conflict=True),
        _scene("EP1-S3", who=()),
        _scene("EP1-S4"),
    ]
    (cards_dir / "l1.json").write_text(
        json.dumps({"cards": scenes}, ensure_ascii=False), encoding="utf-8"
    )
    (cards_dir / "l2.json").write_text(
        json.dumps(_episode_value(conflict=True), ensure_ascii=False), encoding="utf-8"
    )
    (cards_dir / "l3.json").write_text(
        json.dumps(_arc_value(), ensure_ascii=False), encoding="utf-8"
    )
    (cards_dir / "l4.json").write_text(
        json.dumps(_show_value(), ensure_ascii=False), encoding="utf-8"
    )

    with Session(engine) as db:
        task = Task(video_id=1, status="waiting", stage="awaiting_report_review")
        db.add(task)
        db.commit()
        db.refresh(task)
        prepare_review(task, db)
        items = task.review_json["items"]

    l1_items = sorted(
        (item for item in items if item["layer"] == "L1"), key=lambda item: item["id"]
    )
    # review 自评不再单独触发人工：单角色已知场景直接通过，多角色/未知/空人物才待审。
    assert [item["status"] for item in l1_items] == [
        "confirmed",
        "pending",
        "pending",
        "confirmed",
    ]
    # L2 即使标记 conflict 也由 AI 预审通过，只把风险留给 L1。
    assert all(item["status"] == "confirmed" for item in items if item["layer"] != "L1")
    assert task.review_json["anchor_names"] == {}


# ---------- 打回 ----------


def test_patch_rejected_keeps_value_and_saves_reason(engine) -> None:
    _add_video(engine)
    payload = _payload(statuses={"L1-1": "pending"})
    task_id = _add_review_task(engine, payload)
    client = _client(engine)
    original = payload["items"][0]["original"]
    url = f"/api/tasks/{task_id}/review"

    rejected = client.patch(
        url,
        json={
            "revision": 1,
            "item_id": "L1-1",
            "value": original,
            "status": "rejected",
            "reason": "画面文字与台词冲突",
        },
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["revision"] == 2
    assert body["items"][0]["status"] == "rejected"
    assert body["items"][0]["reason"] == "画面文字与台词冲突"

    changed = client.patch(
        url,
        json={
            "revision": 2,
            "item_id": "L1-1",
            "value": {**original, "location": "卧室/夜晚"},
            "status": "rejected",
        },
    )
    assert changed.status_code == 422
    assert changed.json()["detail"] == "打回时不能修改卡片内容"

    confirmed = client.patch(
        url,
        json={
            "revision": 2,
            "item_id": "L1-1",
            "value": original,
            "status": "confirmed",
        },
    )
    assert confirmed.status_code == 200
    assert "reason" not in confirmed.json()["items"][0]


# ---------- 提交审核 ----------


def test_submit_with_rejected_reenters_repair(engine) -> None:
    _add_video(engine)
    payload = _payload(statuses={"L1-1": "pending"})
    task_id = _add_review_task(engine, payload)
    client = _client(engine)
    original = payload["items"][0]["original"]
    assert client.patch(
        f"/api/tasks/{task_id}/review",
        json={
            "revision": 1,
            "item_id": "L1-1",
            "value": original,
            "status": "rejected",
            "reason": "角色认错",
        },
    ).status_code == 200

    submitted = client.post(
        f"/api/tasks/{task_id}/review/submit", json={"revision": 2}
    )
    assert submitted.status_code == 200
    assert submitted.json() == {"mode": "repair", "task_id": task_id}

    with Session(engine) as db:
        task = db.get(Task, task_id)
        assert (task.status, task.stage, task.progress) == (
            "pending",
            "preprocessing",
            0,
        )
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

    # 任务已回到待执行，重复提交不能再次触发修复。
    again = client.post(f"/api/tasks/{task_id}/review/submit", json={"revision": 2})
    assert again.status_code == 409


def test_submit_with_pending_item_is_blocked(engine) -> None:
    _add_video(engine)
    task_id = _add_review_task(engine, _payload(statuses={"L1-1": "pending"}))
    client = _client(engine)

    blocked = client.post(f"/api/tasks/{task_id}/review/submit", json={"revision": 1})
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "还有未审核项"

    stale = client.post(f"/api/tasks/{task_id}/review/submit", json={"revision": 9})
    assert stale.status_code == 409


def test_submit_publishes_when_all_items_confirmed(engine) -> None:
    _add_video(engine)
    task_id = _add_review_task(engine, _payload())
    client = _client(engine)

    submitted = client.post(
        f"/api/tasks/{task_id}/review/submit", json={"revision": 1}
    )
    assert submitted.status_code == 200
    body = submitted.json()
    assert body["mode"] == "published"

    # 发布不再删除任务：保留为 done 的拆解工作记录，审核材料清空。
    with Session(engine) as db:
        task = db.get(Task, task_id)
        assert task is not None
        assert (task.status, task.stage, task.progress) == ("done", "done", 100)
        assert task.review_json is None
        assert task.repair_json == {}
        assert task.archived is False
        show = db.get(Show, body["show_id"])
        assert show.review_status == "approved"
        assert show.review_task_id == task_id
        assert show.report_json["cards"]["l2"]["ep"] == 1

    # 已发布任务仍可查询审核接口，但统一返回正式报告入口。
    after = client.get(f"/api/tasks/{task_id}/review")
    assert after.status_code == 409
    assert after.json()["detail"]["show_id"] == body["show_id"]


# ---------- Worker 修复 ----------


def _project_task_with_rejected(
    engine, rejected: list[dict], *, project_id: int = 2, video_id: int | None = None
) -> int:
    with Session(engine) as db:
        db.add(Video(id=1, title="第 1 集"))
        db.add(Project(id=project_id, title="多集项目"))
        db.commit()
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            project_id=project_id,
            status="running",
            stage="preprocessing",
            progress=0,
            review_json={"revision": 1, "items": [], "rejected": rejected},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def test_worker_cleans_project_artifacts_for_l1_rejection(engine, session_factory) -> None:
    worker = TaskWorker(session_factory=session_factory)
    work = settings.data_dir / "work"
    for name in ("l1.json", "l2.json", "l3.json", "l4.json"):
        _touch(work / "1" / "cards" / name)
    _touch(work / "project_2" / "cards" / "l3.json")
    _touch(work / "project_2" / "cards" / "l4.json")
    task_id = _project_task_with_rejected(
        engine,
        [{"id": "L1-1", "layer": "L1", "video_id": 1, "ep": 1, "scene_id": "EP1-S1", "label": "EP1-S1"}],
    )

    with session_factory() as db:
        worker._apply_review_rejections(db, db.get(Task, task_id))

    assert not (work / "1" / "cards" / "l1.json").exists()
    assert not (work / "1" / "cards" / "l2.json").exists()
    assert (work / "1" / "cards" / "l3.json").exists()
    assert not (work / "project_2" / "cards" / "l3.json").exists()
    assert not (work / "project_2" / "cards" / "l4.json").exists()
    with session_factory() as db:
        assert db.get(Task, task_id).review_json is None


def test_worker_cleans_project_aggregate_for_l3_rejection(engine, session_factory) -> None:
    worker = TaskWorker(session_factory=session_factory)
    work = settings.data_dir / "work"
    for name in ("l1.json", "l2.json"):
        _touch(work / "1" / "cards" / name)
    _touch(work / "project_2" / "cards" / "l3.json")
    _touch(work / "project_2" / "cards" / "l4.json")
    task_id = _project_task_with_rejected(
        engine,
        [{"id": "L3-3", "layer": "L3", "video_id": None, "ep": None, "scene_id": None, "label": "情绪债与信息差"}],
    )

    with session_factory() as db:
        worker._apply_review_rejections(db, db.get(Task, task_id))

    assert (work / "1" / "cards" / "l1.json").exists()
    assert (work / "1" / "cards" / "l2.json").exists()
    assert not (work / "project_2" / "cards" / "l3.json").exists()
    assert not (work / "project_2" / "cards" / "l4.json").exists()
    with session_factory() as db:
        assert db.get(Task, task_id).review_json is None


def test_worker_cleans_single_video_downstream_cards(engine, session_factory) -> None:
    worker = TaskWorker(session_factory=session_factory)
    work = settings.data_dir / "work"
    for name in ("l1.json", "l2.json", "l3.json", "l4.json"):
        _touch(work / "1" / "cards" / name)
    with Session(engine) as db:
        db.add(Video(id=1, title="第 1 集"))
        db.commit()
    with Session(engine) as db:
        task = Task(
            video_id=1,
            status="running",
            stage="preprocessing",
            progress=0,
            review_json={
                "revision": 1,
                "items": [],
                "rejected": [
                    {"id": "L1-1", "layer": "L1", "video_id": 1, "ep": 1, "scene_id": "EP1-S1", "label": "EP1-S1"}
                ],
            },
        )
        db.add(task)
        db.commit()
        task_id = task.id

    with session_factory() as db:
        worker._apply_review_rejections(db, db.get(Task, task_id))

    for name in ("l1.json", "l2.json", "l3.json", "l4.json"):
        assert not (work / "1" / "cards" / name).exists()
    with session_factory() as db:
        assert db.get(Task, task_id).review_json is None


def test_worker_without_rejections_keeps_review(engine, session_factory) -> None:
    worker = TaskWorker(session_factory=session_factory)
    with Session(engine) as db:
        db.add(Video(id=1, title="第 1 集"))
        db.commit()
    with Session(engine) as db:
        task = Task(
            video_id=1,
            status="running",
            stage="preprocessing",
            review_json={"revision": 1, "items": []},
        )
        db.add(task)
        db.commit()
        task_id = task.id

    with session_factory() as db:
        worker._apply_review_rejections(db, db.get(Task, task_id))

    with session_factory() as db:
        assert db.get(Task, task_id).review_json == {"revision": 1, "items": []}


# ---------- 锚点改名 ----------


def test_anchor_rename_is_applied_on_publish(engine) -> None:
    _add_video(engine)
    payload = _payload()
    payload["media"] = {
        "1": {
            "anchors": [{"char_key": "角色A", "frame": "ep1_s1_0.jpg"}],
            "frames": {},
        }
    }
    task_id = _add_review_task(engine, payload)
    client = _client(engine)
    url = f"/api/tasks/{task_id}/review/anchors/角色A"

    renamed = client.patch(url, json={"revision": 1, "name": "  顾言  "})
    assert renamed.status_code == 200
    body = renamed.json()
    assert body["anchor_names"] == {"角色A": "顾言"}
    assert body["revision"] == 2

    for payload_name in ("   ", "角" * 21):
        invalid = client.patch(url, json={"revision": 2, "name": payload_name})
        assert invalid.status_code == 422
        assert invalid.json()["detail"] == "角色名称需为 1-20 个字符"

    stale = client.patch(url, json={"revision": 1, "name": "顾言"})
    assert stale.status_code == 409

    published = client.post(
        f"/api/tasks/{task_id}/review/submit", json={"revision": 2}
    )
    assert published.status_code == 200
    show_id = published.json()["show_id"]

    with Session(engine) as db:
        cards = db.get(Show, show_id).report_json["cards"]
    assert cards["l1"]["cards"][0]["who"] == ["顾言"]
    assert "顾言" in cards["l2"]["beats"][0]["summary"]
    assert "顾言" in cards["l3"]["debts"][0]["content"]
    assert "顾言" in cards["l4"]["borrow_checklist"][0]["answer"]

    after_publish = client.patch(url, json={"revision": 2, "name": "顾言"})
    assert after_publish.status_code == 409

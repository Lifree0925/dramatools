"""拆解产物查询与媒体流接口测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import artifacts as artifacts_api
from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.settings import ModelSettings
from core.models.task import Task
from core.services import secret_store


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'artifacts.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "dt_data"
    root.mkdir()
    monkeypatch.setattr(settings, "data_dir", root)
    return root


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(artifacts_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _add_video(
    engine,
    *,
    video_id: int = 1,
    title: str = "视频",
    project_id: int | None = None,
    ep_no: int | None = None,
    file_path: str = "",
    status: str = "preprocessed",
) -> None:
    with Session(engine) as db:
        db.add(
            Video(
                id=video_id,
                title=title,
                status=status,
                project_id=project_id,
                ep_no=ep_no,
                file_path=file_path,
            )
        )
        db.commit()


def _add_project(engine, *, title: str = "多集短剧", status: str = "analyzing") -> int:
    with Session(engine) as db:
        project = Project(title=title, status=status)
        db.add(project)
        db.commit()
        db.refresh(project)
        return project.id


def _add_task(
    engine,
    *,
    video_id: int | None = None,
    project_id: int | None = None,
    status: str = "running",
    stage: str = "analyzing",
    progress: int = 62,
    progress_detail: dict | None = None,
) -> int:
    with Session(engine) as db:
        task = Task(
            video_id=video_id,
            project_id=project_id,
            status=status,
            stage=stage,
            progress=progress,
            progress_detail_json=progress_detail or {},
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        return task.id


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---------- 媒体流 ----------


def test_video_file_stream(client, engine, data_dir: Path) -> None:
    media = data_dir / "videos" / "clip.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"fake-mp4-bytes")
    _add_video(engine, file_path="videos/clip.mp4")

    resp = client.get("/api/videos/1/file")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.content == b"fake-mp4-bytes"

    _add_video(engine, video_id=2, file_path="videos/missing.mp4")
    missing = client.get("/api/videos/2/file")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "视频文件不存在"


def test_video_file_rejects_path_outside_managed_video_directory(
    client, engine, tmp_path: Path
) -> None:
    secret_file = tmp_path / "private.txt"
    secret_file.write_text("private", encoding="utf-8")
    _add_video(engine, file_path=str(secret_file))

    assert client.get("/api/videos/1/file").status_code == 404


def test_frame_served_and_traversal_rejected(client, engine, data_dir: Path) -> None:
    _add_video(engine)
    frame = data_dir / "work" / "1" / "frames" / "ep1_s1_0.3.jpg"
    frame.parent.mkdir(parents=True)
    frame.write_bytes(b"\xff\xd8fake-jpeg")

    ok = client.get("/api/videos/1/frames/ep1_s1_0.3.jpg")
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/jpeg"
    assert ok.content == b"\xff\xd8fake-jpeg"

    # 锚点裁剪图与抽帧同目录，文件名必须能通过帧接口的字符集校验
    crop = frame.parent / "anchor_C_ep2.jpg"
    crop.write_bytes(b"\xff\xd8anchor-jpeg")
    crop_ok = client.get("/api/videos/1/frames/anchor_C_ep2.jpg")
    assert crop_ok.status_code == 200
    assert crop_ok.content == b"\xff\xd8anchor-jpeg"

    # 编码过的斜杠/反斜杠与不存在的文件名都必须被拒绝，不能读到 frames 目录外
    for name in ("..%2Fdramatools.db", "..%5Cdramatools.db", "a%2Fb.jpg", "x.jpg"):
        assert client.get(f"/api/videos/1/frames/{name}").status_code != 200


def test_cover_served_from_first_scene_frame(client, engine, data_dir: Path) -> None:
    _add_video(engine)
    frame = data_dir / "work" / "1" / "frames" / "ep1_s1_0.3.jpg"
    frame.parent.mkdir(parents=True)
    frame.write_bytes(b"jpeg")
    _write_json(
        data_dir / "work" / "1" / "episodes.json",
        {"scenes": [{"frames": ["ep1_s1_0.3.jpg", "ep1_s1_1.0.jpg"]}]},
    )

    resp = client.get("/api/videos/1/cover")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.content == b"jpeg"

    _add_video(engine, video_id=2)
    assert client.get("/api/videos/2/cover").status_code == 404


# ---------- episodes / anchors / cards ----------


def test_episodes_returns_cover_frame_and_missing_404(
    client, engine, data_dir: Path
) -> None:
    _add_video(engine)
    episodes = {
        "ep": 1,
        "duration": 12.0,
        "coverage": 0.8,
        "subtitle_sources": ["asr"],
        "scenes": [
            {
                "id": "EP1-S1",
                "start": 0.0,
                "end": 6.0,
                "frames": ["ep1_s1_0.3.jpg", "ep1_s1_1.0.jpg"],
            },
            {"id": "EP1-S2", "start": 6.0, "end": 12.0, "frames": ["ep1_s2_0.3.jpg"]},
        ],
    }
    _write_json(data_dir / "work" / "1" / "episodes.json", episodes)

    ok = client.get("/api/videos/1/episodes")
    assert ok.status_code == 200
    data = ok.json()
    assert data["ep"] == 1
    assert data["scenes"] == episodes["scenes"]
    assert data["cover_frame"] == "ep1_s1_0.3.jpg"

    _add_video(engine, video_id=2)
    missing = client.get("/api/videos/2/episodes")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "尚未完成预处理"


def test_anchors_normalization(client, engine, data_dir: Path) -> None:
    _add_video(engine)
    missing = client.get("/api/videos/1/anchors")
    assert missing.status_code == 200
    assert missing.json() == {"anchors": [], "missing": True}

    anchors = [{"name": "林晚", "aliases": ["晚晚"]}]
    _write_json(data_dir / "work" / "1" / "char_anchors.json", {"anchors": anchors})
    normalized = client.get("/api/videos/1/anchors")
    assert normalized.status_code == 200
    assert normalized.json() == {"anchors": anchors, "missing": False}


def test_video_cards_layer_validation_and_missing(
    client, engine, data_dir: Path
) -> None:
    _add_video(engine)

    bad = client.get("/api/videos/1/cards/l3")
    assert bad.status_code == 422
    assert bad.json()["detail"] == "layer 只能是 l1 或 l2"

    missing = client.get("/api/videos/1/cards/l1")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "该层卡片尚未生成"

    payload = {"video_id": 1, "ep": 1, "cards": [{"id": "EP1-S1"}], "skipped": False}
    _write_json(data_dir / "work" / "1" / "cards" / "l1.json", payload)
    assert client.get("/api/videos/1/cards/l1").json() == payload


def test_project_anchors_and_cards(client, engine, data_dir: Path) -> None:
    project_id = _add_project(engine)

    missing = client.get(f"/api/projects/{project_id}/anchors")
    assert missing.status_code == 200
    assert missing.json() == {"anchors": [], "missing": True}

    bad = client.get(f"/api/projects/{project_id}/cards/l2")
    assert bad.status_code == 422
    assert bad.json()["detail"] == "layer 只能是 l3 或 l4"

    assert client.get(f"/api/projects/{project_id}/cards/l3").status_code == 404

    payload = {"project_id": project_id, "cards": [{"id": "ARC1"}]}
    _write_json(
        data_dir / "work" / f"project_{project_id}" / "cards" / "l3.json", payload
    )
    assert client.get(f"/api/projects/{project_id}/cards/l3").json() == payload


# ---------- 任务详情聚合 ----------


def test_project_task_detail_aggregates_videos(
    client, engine, data_dir: Path
) -> None:
    project_id = _add_project(engine, title="别爱上恶魔", status="analyzing")
    _add_video(
        engine, video_id=3, title="EP02", project_id=project_id, ep_no=2
    )
    _add_video(
        engine, video_id=4, title="EP01", project_id=project_id, ep_no=1
    )
    _write_json(
        data_dir / "work" / "3" / "episodes.json",
        {"scenes": [{"id": "EP2-S1", "frames": ["a.jpg"]}]},
    )
    work = data_dir / "work"
    appearance = {"video_id": 3, "ep_no": 1, "ref_frame": "a.jpg"}
    _write_json(work / "3" / "cards" / "l1.json", {"ep": 1, "cards": []})
    _write_json(work / "3" / "char_anchors.json", {"anchors": []})
    _write_json(
        work / f"project_{project_id}" / "char_anchors.json",
        {"characters": [{
            "char_key": "角色A",
            "desc": "棕发",
            "appearances": [
                appearance,
                {**appearance, "video_id": 4},
                {**appearance, "ref_frame": "missing.jpg"},
            ],
        }]},
    )
    frames = work / "3" / "frames"
    frames.mkdir(parents=True)
    (frames / "a.jpg").write_bytes(b"jpg")
    _write_json(
        data_dir / "work" / "4" / "episodes.json",
        {
            "scenes": [
                {"id": "EP1-S1", "frames": ["a.jpg", "b.jpg"]},
                {"id": "EP1-S2", "frames": ["c.jpg"]},
            ]
        },
    )
    task_id = _add_task(engine, project_id=project_id)

    resp = client.get(f"/api/tasks/{task_id}/detail")
    assert resp.status_code == 200
    data = resp.json()
    assert data["video_id"] is None
    assert data["project_id"] == project_id
    assert data["video_title"] == "别爱上恶魔"
    assert data["status"] == "running"
    assert data["stage"] == "analyzing"
    assert data["stage_label"] == "AI 拆解"
    assert data["progress"] == 62
    assert data["progress_detail"] == {}
    assert data["show_id"] is None
    assert data["project"] == {
        "id": project_id,
        "title": "别爱上恶魔",
        "status": "analyzing",
        "analyzed_models": None,
    }
    assert data["project_cards"] == {"has_l3": False, "has_l4": False}
    assert [video["id"] for video in data["videos"]] == [4, 3]
    assert [video["ep_no"] for video in data["videos"]] == [1, 2]
    first, second = data["videos"]
    assert first["has_episodes"] is True
    assert first["scene_count"] == 2
    assert first["frame_count"] == 3
    assert first["has_anchors"] is False
    assert first["l1_ep"] is None
    assert second["has_episodes"] is True
    assert second["scene_count"] == 1
    assert second["frame_count"] == 1
    assert second["l1_ep"] == 1
    assert second["has_anchors"] is True
    assert second["anchor_count"] == 1
    assert client.get("/api/videos/3/anchors").json() == {
        "anchors": [{"char_key": "角色A", "desc": "棕发", "appearances": [appearance]}],
        "missing": False,
    }
    assert client.get("/api/videos/4/anchors").json() == {"anchors": [], "missing": True}
    assert all(video["preprocess_status"] == "preprocessed" for video in data["videos"])

    not_found = client.get("/api/tasks/999/detail")
    assert not_found.status_code == 404
    assert not_found.json()["detail"] == "任务不存在"


def test_project_task_detail_includes_ai_review_summary(
    client, engine, data_dir: Path
) -> None:
    project_id = _add_project(engine)
    task_id = _add_task(engine, project_id=project_id)
    remaining = [
        {
            "layer": "L3",
            "field": "debts[0]",
            "detail": "L2 中没有对应立债",
            "fix": "删除该债",
        }
    ]
    _write_json(
        data_dir / "work" / f"project_{project_id}" / "cards" / "ai_review.json",
        {
            "repaired": False,
            "fixed_count": 0,
            "remaining_issues": remaining,
            "reviewed_at": "2026-12-05T00:00:00+00:00",
        },
    )

    data = client.get(f"/api/tasks/{task_id}/detail").json()

    assert data["project_cards"]["ai_review"] == {
        "repaired": False,
        "fixed_count": 0,
        "remaining_issues": remaining,
        "reviewed_at": "2026-12-05T00:00:00+00:00",
    }


def test_task_detail_exposes_current_and_analyzed_models(client, engine) -> None:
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
                    }
                },
            )
        )
        db.commit()
    project_id = _add_project(engine, status="analyzing")
    _add_video(engine, video_id=1, project_id=project_id, ep_no=1)
    task_id = _add_task(
        engine, project_id=project_id, progress_detail={"phase": "l1"}
    )

    data = client.get(f"/api/tasks/{task_id}/detail").json()
    assert data["current_models"] == {
        "L1": "vision-model",
        "L2": "text-model",
        "L3": "text-model",
        "L4": "text-model",
    }
    assert (data["current_layer"], data["current_model"]) == ("L1", "vision-model")

    # 等待锚点确认仍属于 L1 阶段，继续显示视觉模型
    with Session(engine) as db:
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                stage="awaiting_review",
                progress_detail_json={"phase": "anchors"},
            )
        )
        db.commit()
    data = client.get(f"/api/tasks/{task_id}/detail").json()
    assert data["current_model"] == "vision-model"

    # 完成后不再有“当前模型”，改由项目记录带出拆解模型
    with Session(engine) as db:
        db.get(Project, project_id).analyzed_models = {
            "L1": "vision-model",
            "L2": "text-model",
            "L3": "text-model",
            "L4": "text-model",
        }
        db.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(stage="done", status="done", progress_detail_json={})
        )
        db.commit()
    data = client.get(f"/api/tasks/{task_id}/detail").json()
    assert data["current_model"] is None
    assert data["project"]["analyzed_models"] == {
        "L1": "vision-model",
        "L2": "text-model",
        "L3": "text-model",
        "L4": "text-model",
    }


# ---------- 鉴权 ----------


@pytest.fixture()
def main_module(data_dir: Path, monkeypatch):
    # import core.main 会获取单实例锁；此时 settings.data_dir 已被隔离到临时目录，
    # 不会触碰本机真实后端实例。
    from core import config, single_instance

    monkeypatch.setattr(config, "bootstrap_dir", data_dir)
    monkeypatch.setattr(single_instance, "bootstrap_dir", data_dir)
    import core.main as main

    return main


def test_auth_requires_token_and_accepts_query_token(
    engine, data_dir: Path, main_module
) -> None:
    _add_video(engine)
    _write_json(
        data_dir / "work" / "1" / "episodes.json",
        {"scenes": [{"frames": ["ep1_s1_0.3.jpg"]}]},
    )

    app = main_module.app

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        assert client.get("/api/videos/1/episodes").status_code == 401
        assert (
            client.get(
                "/api/videos/1/episodes", headers={"x-auth-token": "bad-token"}
            ).status_code
            == 401
        )

        ok = client.get(
            "/api/videos/1/episodes", params={"token": main_module.SESSION_TOKEN}
        )
        assert ok.status_code == 200
        assert ok.json()["cover_frame"] == "ep1_s1_0.3.jpg"
    finally:
        app.dependency_overrides.pop(get_db, None)

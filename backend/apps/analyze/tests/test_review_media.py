"""review_media 引用扫描清理：只删除无主且超过宽限期的冻结素材。"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import reports as reports_api
from apps.analyze.models.show import Show
from apps.analyze.services.task_review import prune_review_media
from core.api import tasks as tasks_api
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'review_media.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)


def _client(engine, *routers) -> TestClient:
    app = FastAPI()
    for router in routers:
        app.include_router(router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _write_blob(name: str, *, age_s: float = 0.0) -> Path:
    folder = settings.data_dir / "review_media"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"frozen")
    if age_s:
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
    return path


def test_prune_keeps_referenced_and_removes_orphans(engine) -> None:
    with Session(engine) as db:
        db.add(
            Task(
                status="failed",
                review_json={
                    "items": [],
                    "media": {
                        "1": {
                            "frames": {"a.jpg": "blobA"},
                            "video": "blobV",
                            "anchors": [],
                        }
                    },
                },
            )
        )
        db.add(
            Show(
                title="报告",
                report_json={
                    "review_evidence": {
                        "media": {
                            "2": {"frames": {"b.jpg": "blobB"}, "video": None}
                        }
                    }
                },
            )
        )
        db.commit()

    for name in ("blobA", "blobV", "blobB", "fresh.jpg"):
        _write_blob(name)
    orphan = _write_blob("orphan.jpg", age_s=3600)

    with Session(engine) as db:
        removed = prune_review_media(db)

    assert removed == 1
    assert not orphan.exists()
    for name in ("blobA", "blobV", "blobB", "fresh.jpg"):
        assert (settings.data_dir / "review_media" / name).is_file()


def test_delete_task_endpoint_prunes_media(engine) -> None:
    blob = _write_blob("blob.jpg", age_s=3600)
    with Session(engine) as db:
        task = Task(
            status="failed",
            stage="failed",
            review_json={
                "items": [],
                "media": {
                    "1": {
                        "frames": {"a.jpg": "blob.jpg"},
                        "video": None,
                        "anchors": [],
                    }
                },
            },
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id

    response = _client(engine, tasks_api.router).delete(f"/api/tasks/{task_id}")

    assert response.status_code == 204
    assert not blob.exists()


def test_reject_show_endpoint_prunes_media(engine) -> None:
    blob = _write_blob("blob.jpg", age_s=3600)
    with Session(engine) as db:
        show = Show(
            title="待审报告",
            review_status="approved",
            report_json={
                "review_evidence": {
                    "media": {
                        "1": {
                            "frames": {"a.jpg": "blob.jpg"},
                            "video": None,
                            "anchors": [],
                        }
                    }
                }
            },
        )
        db.add(show)
        db.commit()
        db.refresh(show)
        show_id = show.id

    response = _client(engine, reports_api.router).post(
        f"/api/shows/{show_id}/reject"
    )

    assert response.status_code == 204
    assert not blob.exists()

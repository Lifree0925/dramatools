"""爆款库来源分组改名：文件持久化与接口校验。"""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.api import settings as settings_api
from app.core.config import settings


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(settings_api.router)
    return TestClient(app)


def test_library_labels_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _client()
    assert client.get("/api/settings/library-labels").json() == {}

    saved = client.put(
        "/api/settings/library-labels",
        json={"key": "source-local", "title": "  本地剧名  "},
    )
    assert saved.status_code == 200
    assert saved.json() == {"source-local": "本地剧名"}
    assert (tmp_path / "library_labels.json").is_file()
    assert client.get("/api/settings/library-labels").json() == {
        "source-local": "本地剧名"
    }


def test_library_labels_reject_empty_or_unknown_key(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    client = _client()
    assert (
        client.put(
            "/api/settings/library-labels",
            json={"key": "source-local", "title": "  "},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/settings/library-labels",
            json={"key": "project-1", "title": "项目名"},
        ).status_code
        == 422
    )

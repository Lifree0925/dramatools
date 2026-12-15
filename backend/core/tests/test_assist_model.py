"""辅助模型槽：统一调度 L2–L4 与翻译审核员的服务引用。"""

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

from core.api import settings as settings_api
from core.database import Base, get_db, make_engine
from core.models.model_service import ModelService

TEST_URL = "/api/settings/assist-model"


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'assist_model.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(settings_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


@pytest.fixture()
def service(engine) -> int:
    with Session(engine) as session:
        row = ModelService(
            display_name="辅助服务",
            service_type="text",
            base_url="https://example.test/v1",
            model_name="assist-model",
        )
        session.add(row)
        session.commit()
        return int(row.id)


def _layers(client: TestClient) -> dict:
    return client.get("/api/settings/model").json()["layer_overrides"]


def test_select_service_writes_all_four_layers(client, service):
    response = client.put(TEST_URL, json={"service_id": service})
    assert response.status_code == 200

    layers = response.json()["layer_overrides"]
    for key in ("L2", "L3", "L4", "translation_review"):
        assert layers[key]["service_id"] == service
        assert layers[key]["base_url"] == "https://example.test/v1"
        assert layers[key]["model_name"] == "assist-model"


def test_null_service_id_restores_inherit(client, service):
    client.put(TEST_URL, json={"service_id": service})
    response = client.put(TEST_URL, json={"service_id": None})
    assert response.status_code == 200

    layers = _layers(client)
    assert "translation_review" not in layers
    for key in ("L2", "L3", "L4"):
        assert key not in layers


def test_unknown_service_returns_404(client):
    response = client.put(TEST_URL, json={"service_id": 9999})
    assert response.status_code == 404


def test_delete_text_model_clears_review_layer(client, service):
    client.put(TEST_URL, json={"service_id": service})
    assert client.delete("/api/settings/text-model").status_code == 204

    layers = _layers(client)
    assert "translation_review" not in layers
    assert "L2" not in layers

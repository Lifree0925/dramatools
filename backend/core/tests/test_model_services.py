"""模型服务库：增删改查、默认同步、解析链与任务快照，全程不触网。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from core.api import model_services as services_api
from core.api import settings as settings_api
from core.database import Base, get_db, make_engine
from core.llm import client as client_mod
from core.llm.resolve import EndpointConfig, resolve_layer
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.services import secret_store
from core.tasks.snapshot import (
    SnapshotSettingsSession,
    capture_model_snapshot,
    endpoint_from_snapshot,
)

API = "/api/model-services"

SERVICE_PAYLOAD = {
    "base_url": "https://service.example/v1",
    "api_key": "sk-service",
    "model_name": "service-model",
}


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("response is not json")
        return self._payload


def _ok_response(model: str = "actual-model") -> _FakeResponse:
    return _FakeResponse(
        payload={"model": model, "choices": [{"message": {"content": "pong"}}]}
    )


def _error_response(status_code: int, text: str = "upstream failed") -> _FakeResponse:
    return _FakeResponse(status_code=status_code, text=text)


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'model_services.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(services_api.router)
    app.include_router(settings_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


@pytest.fixture()
def http_mock(monkeypatch: pytest.MonkeyPatch) -> dict:
    """替换 httpx.Client：按队列返回响应或抛异常，并记录请求体。"""
    state: dict = {"queue": [], "calls": [], "timeouts": []}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **kwargs):
            self.timeout = timeout
            state["timeouts"].append(timeout)

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def _respond(self) -> _FakeResponse:
            item = state["queue"].pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def post(self, url: str, json: dict | None = None, headers: dict | None = None):
            state["calls"].append({"url": url, "json": json, "headers": headers})
            return self._respond()

        def get(self, url: str, headers: dict | None = None):
            state["calls"].append({"url": url, "json": None, "headers": headers})
            return self._respond()

    monkeypatch.setattr(client_mod.httpx, "Client", FakeClient)
    return state


def _add_service(engine, **values) -> int:
    api_key = str(values.pop("api_key", "") or "")
    with Session(engine) as db:
        service = ModelService(**values)
        db.add(service)
        db.commit()
        if api_key:
            secret_store.set_secret(f"service/{service.id}", api_key)
        return service.id


def _add_settings(engine, **values) -> None:
    default_key = str(values.pop("default_api_key", "") or "")
    asr_key = str(values.pop("asr_api_key", "") or "")
    overrides = values.get("layer_overrides")
    if isinstance(overrides, dict):
        # 层覆盖在库里只存 has_api_key 标志，Key 落在凭证库
        for layer, item in overrides.items():
            if isinstance(item, dict) and str(item.get("api_key") or ""):
                secret_store.set_secret(f"layer/{layer}", str(item["api_key"]))
                normalized = {
                    field: value for field, value in item.items() if field != "api_key"
                }
                normalized["has_api_key"] = True
                overrides[layer] = normalized
    with Session(engine) as db:
        db.add(ModelSettings(id=1, **values))
        db.commit()
    if default_key:
        secret_store.set_secret("settings/default", default_key)
    if asr_key:
        secret_store.set_secret("settings/asr", asr_key)


# ---------- 新增 ----------


def test_create_failure_does_not_persist(client, engine, http_mock: dict) -> None:
    http_mock["queue"].append(_error_response(401))

    response = client.post(API, json=SERVICE_PAYLOAD)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["service"] is None
    assert "认证失败" in body["error"]
    with Session(engine) as db:
        assert db.scalars(select(ModelService)).all() == []
        assert db.get(ModelSettings, 1) is None


def test_create_success_saves_verified_and_first_default(
    client, engine, http_mock: dict
) -> None:
    http_mock["queue"].append(_ok_response())

    response = client.post(API, json=SERVICE_PAYLOAD)

    body = response.json()
    assert body["ok"] is True
    service = body["service"]
    assert service["model_name"] == "service-model"
    assert service["base_url"] == "https://service.example/v1"
    assert service["has_api_key"] is True
    assert service["is_verified"] is True
    assert service["is_default"] is True
    assert "api_key" not in service
    # 探活必须走 chat/completions，且超时固定 20 秒
    assert http_mock["timeouts"] == [20.0]
    assert http_mock["calls"][0]["url"] == (
        "https://service.example/v1/chat/completions"
    )

    with Session(engine) as db:
        row = db.get(ModelService, service["id"])
        assert row is not None
        assert row.api_key == ""
        settings_row = db.get(ModelSettings, 1)
        assert settings_row is not None
        assert settings_row.default_base_url == "https://service.example/v1"
        assert settings_row.default_api_key == ""
        assert settings_row.default_model_name == "service-model"
    assert secret_store.get_secret(f"service/{service['id']}") == "sk-service"
    assert secret_store.get_secret("settings/default") == "sk-service"

    list_body = client.get(API).json()
    assert len(list_body) == 1
    assert "api_key" not in list_body[0]


def test_create_with_set_default_switches_default(
    client, engine, http_mock: dict
) -> None:
    _add_service(
        engine,
        base_url="https://old.example/v1",
        api_key="old-key",
        model_name="old-model",
        is_default=True,
        is_verified=True,
    )
    http_mock["queue"].append(_ok_response())

    response = client.post(API, json={**SERVICE_PAYLOAD, "set_default": True})

    assert response.json()["service"]["is_default"] is True
    with Session(engine) as db:
        rows = db.scalars(select(ModelService).order_by(ModelService.id)).all()
        assert [row.is_default for row in rows] == [False, True]
        assert db.get(ModelSettings, 1).default_model_name == "service-model"


# ---------- 更新 ----------


def test_update_keeps_blank_key_and_syncs_default(
    client, engine, http_mock: dict
) -> None:
    service_id = _add_service(
        engine,
        base_url="https://old.example/v1",
        api_key="old-key",
        model_name="old-model",
        is_default=True,
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://old.example/v1",
        default_api_key="old-key",
        default_model_name="old-model",
    )
    http_mock["queue"].append(_ok_response("new-model-actual"))

    response = client.put(
        f"{API}/{service_id}",
        json={
            "base_url": "https://new.example/v1",
            "model_name": "new-model",
            "api_key": "",
        },
    )

    body = response.json()
    assert body == {"ok": True, "verified": True, "error": None}
    with Session(engine) as db:
        row = db.get(ModelService, service_id)
        assert row.base_url == "https://new.example/v1"
        assert row.model_name == "new-model"
        assert row.api_key == ""
        assert row.is_verified is True
        settings_row = db.get(ModelSettings, 1)
        assert settings_row.default_base_url == "https://new.example/v1"
        assert settings_row.default_api_key == ""
        assert settings_row.default_model_name == "new-model"
    assert secret_store.get_secret(f"service/{service_id}") == "old-key"
    assert secret_store.get_secret("settings/default") == "old-key"


def test_update_failure_marks_unverified(client, engine, http_mock: dict) -> None:
    service_id = _add_service(
        engine,
        base_url="https://old.example/v1",
        api_key="old-key",
        model_name="old-model",
        is_default=True,
        is_verified=True,
    )
    http_mock["queue"].append(_error_response(500))

    response = client.put(
        f"{API}/{service_id}",
        json={
            "base_url": "https://broken.example/v1",
            "model_name": "broken-model",
            "api_key": "new-key",
        },
    )

    body = response.json()
    assert body["ok"] is True
    assert body["verified"] is False
    assert "暂时不可用" in body["error"]
    with Session(engine) as db:
        row = db.get(ModelService, service_id)
        assert row.is_verified is False
        assert row.last_test_error == body["error"]
        assert row.api_key == ""
    assert secret_store.get_secret(f"service/{service_id}") == "new-key"


def test_settings_save_cannot_clobber_service_default(client, engine) -> None:
    _add_service(
        engine,
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="default-model",
        is_default=True,
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="default-key",
        default_model_name="default-model",
    )

    response = client.put(
        "/api/settings/model",
        json={
            "default_model": {
                "base_url": "https://stale.example/v1",
                "api_key": "stale-key",
                "model_name": "stale-model",
            },
            "asr": {"base_url": "", "api_key": "", "model_name": ""},
            "layer_overrides": {},
            "anchor_review": False,
        },
    )

    assert response.status_code == 200
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.default_base_url == "https://default.example/v1"
        assert row.default_api_key == ""
        assert row.default_model_name == "default-model"
    assert secret_store.get_secret("settings/default") == "default-key"


def test_settings_save_collects_model_options_by_base_url(client, engine) -> None:
    payload = {
        "default_model": {
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": "sk-a",
            "model_name": "glm-5.3-flash",
        },
        "asr": {
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": "",
            "model_name": "glm-4v-flash",
        },
        "layer_overrides": {
            "l1_vision": {
                "base_url": "https://other.example/v1",
                "api_key": "sk-b",
                "model_name": "vision-model",
            }
        },
        "anchor_review": False,
    }

    response = client.put("/api/settings/model", json=payload)

    assert response.status_code == 200
    options = response.json()["model_options"]
    assert options["https://open.bigmodel.cn/api/paas/v4"] == [
        "glm-5.3-flash",
        "glm-4v-flash",
    ]
    assert options["https://other.example/v1"] == ["vision-model"]

    # 同一 Key 换模型名保存：旧名保留，新名追加，供下拉切换
    response = client.put(
        "/api/settings/model",
        json={
            "default_model": {
                "base_url": "https://open.bigmodel.cn/api/paas/v4",
                "api_key": "",
                "model_name": "glm-5.5",
            },
            "asr": {"base_url": "", "api_key": "", "model_name": ""},
            "layer_overrides": {},
            "anchor_review": False,
        },
    )
    assert response.status_code == 200
    options = response.json()["model_options"]["https://open.bigmodel.cn/api/paas/v4"]
    assert options == ["glm-5.3-flash", "glm-4v-flash", "glm-5.5"]

    # 显式提交分组列表：删除未选中模型；正在使用的模型始终保留
    response = client.put(
        "/api/settings/model",
        json={
            "default_model": {
                "base_url": "https://open.bigmodel.cn/api/paas/v4",
                "api_key": "",
                "model_name": "glm-5.5",
            },
            "asr": {"base_url": "", "api_key": "", "model_name": ""},
            "layer_overrides": {},
            "anchor_review": False,
            "model_options": {
                "https://open.bigmodel.cn/api/paas/v4": ["glm-5.5"]
            },
        },
    )
    assert response.status_code == 200
    options = response.json()["model_options"]["https://open.bigmodel.cn/api/paas/v4"]
    assert options == ["glm-5.5"]
    # 未提交的分组不受影响
    assert response.json()["model_options"]["https://other.example/v1"] == [
        "vision-model"
    ]


def test_clearing_text_model_base_url_drops_old_key(client, engine) -> None:
    """文本模型清空 Base URL 表示沿用主模型，旧 Key 不能带到主模型地址上。"""
    first = {
        "default_model": {
            "base_url": "https://main.example/v1",
            "api_key": "sk-main",
            "model_name": "main-model",
        },
        "asr": {"base_url": "", "api_key": "", "model_name": ""},
        "layer_overrides": {
            "L2": {
                "base_url": "https://text.example/v1",
                "api_key": "sk-text",
                "model_name": "text-model",
            }
        },
        "anchor_review": False,
    }
    assert client.put("/api/settings/model", json=first).status_code == 200

    second = {
        "default_model": {
            "base_url": "https://main.example/v1",
            "api_key": "",
            "model_name": "main-model",
        },
        "asr": {"base_url": "", "api_key": "", "model_name": ""},
        "layer_overrides": {
            "L2": {"base_url": "", "api_key": "", "model_name": "text-model"}
        },
        "anchor_review": False,
    }
    assert client.put("/api/settings/model", json=second).status_code == 200

    with Session(engine) as db:
        endpoint = resolve_layer(db, "L2")
    # 地址与 Key 回落主模型，模型名保留文本模型的选择
    assert endpoint.base_url == "https://main.example/v1"
    assert endpoint.api_key == "sk-main"
    assert endpoint.model_name == "text-model"


def test_put_model_options_replaces_group_and_removes_empty(client, engine) -> None:
    _add_settings(
        engine,
        model_options={
            "https://a.example/v1": ["m1", "m2"],
            "https://b.example/v1": ["n1"],
        },
    )

    # 分组整体覆盖：模型下拉框删除选项后提交剩余列表
    body = client.put(
        "/api/settings/model-options",
        json={"base_url": "https://a.example/v1/", "names": ["m2"]},
    ).json()
    assert body["model_options"] == {
        "https://a.example/v1": ["m2"],
        "https://b.example/v1": ["n1"],
    }

    # 空列表删除整组
    body = client.put(
        "/api/settings/model-options",
        json={"base_url": "https://a.example/v1", "names": []},
    ).json()
    assert body["model_options"] == {"https://b.example/v1": ["n1"]}


# ---------- 测试与默认 ----------


def test_test_endpoint_updates_verified_state(client, engine, http_mock: dict) -> None:
    service_id = _add_service(
        engine,
        base_url=SERVICE_PAYLOAD["base_url"],
        api_key=SERVICE_PAYLOAD["api_key"],
        model_name=SERVICE_PAYLOAD["model_name"],
        is_verified=False,
        last_test_error="旧错误",
    )
    http_mock["queue"].append(_ok_response("ping-model"))

    body = client.post(f"{API}/{service_id}/test").json()

    assert body["ok"] is True
    assert body["model"] == "ping-model"
    assert isinstance(body["latency_ms"], int)
    with Session(engine) as db:
        row = db.get(ModelService, service_id)
        assert row.is_verified is True
        assert row.last_test_error is None


def test_set_default_makes_it_unique_and_syncs_settings(
    client, engine
) -> None:
    first = _add_service(
        engine,
        base_url="https://first.example/v1",
        api_key="first-key",
        model_name="first-model",
        is_default=True,
        is_verified=True,
    )
    second = _add_service(
        engine,
        base_url="https://second.example/v1",
        api_key="second-key",
        model_name="second-model",
        is_verified=True,
    )

    body = client.post(f"{API}/{second}/default").json()

    assert body["ok"] is True
    assert body["service"]["id"] == second
    with Session(engine) as db:
        assert db.get(ModelService, first).is_default is False
        assert db.get(ModelService, second).is_default is True
        row = db.get(ModelSettings, 1)
        assert row.default_base_url == "https://second.example/v1"
        assert row.default_api_key == ""
        assert row.default_model_name == "second-model"
    assert secret_store.get_secret("settings/default") == "second-key"


# ---------- 删除 ----------


def test_delete_default_transfers_to_other_service(client, engine) -> None:
    default_id = _add_service(
        engine,
        base_url="https://default.example/v1",
        api_key="key",
        model_name="default-model",
        is_default=True,
        is_verified=True,
    )
    backup_id = _add_service(
        engine,
        base_url="https://backup.example/v1",
        api_key="backup-key",
        model_name="backup-model",
        is_verified=True,
    )

    response = client.delete(f"{API}/{default_id}")

    assert response.status_code == 204
    with Session(engine) as db:
        assert db.get(ModelService, default_id) is None
        backup = db.get(ModelService, backup_id)
        assert backup.is_default is True
        row = db.get(ModelSettings, 1)
        assert row.default_base_url == "https://backup.example/v1"
        assert row.default_api_key == ""
        assert row.default_model_name == "backup-model"
    assert secret_store.get_secret("settings/default") == "backup-key"


def test_delete_last_default_clears_settings_slot(client, engine) -> None:
    service_id = _add_service(
        engine,
        base_url="https://default.example/v1",
        api_key="key",
        model_name="default-model",
        is_default=True,
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="key",
        default_model_name="default-model",
    )

    response = client.delete(f"{API}/{service_id}")

    assert response.status_code == 204
    with Session(engine) as db:
        assert db.get(ModelService, service_id) is None
        row = db.get(ModelSettings, 1)
        assert row.default_base_url == ""
        assert row.default_api_key == ""
        assert row.default_model_name == ""


def test_delete_clears_referencing_layers(client, engine) -> None:
    target = _add_service(
        engine,
        base_url="https://target.example/v1",
        api_key="target-key",
        model_name="target-model",
        is_verified=True,
    )
    default = _add_service(
        engine,
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="default-model",
        is_default=True,
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="default-key",
        default_model_name="default-model",
        layer_overrides={
            "L1": {"service_id": target},
            "L2": {"service_id": default},
            "L3": {
                "base_url": "https://legacy.example/v1",
                "api_key": "legacy-key",
                "model_name": "legacy-model",
            },
        },
    )

    response = client.delete(f"{API}/{target}")

    assert response.status_code == 204
    with Session(engine) as db:
        assert db.get(ModelService, target) is None
        overrides = db.get(ModelSettings, 1).layer_overrides
        assert "L1" not in overrides
        assert overrides["L2"] == {"service_id": default}
        assert overrides["L3"]["model_name"] == "legacy-model"


# ---------- 解析链 ----------


def test_resolve_layer_reads_service_reference(engine) -> None:
    service_id = _add_service(
        engine,
        base_url="https://service.example/v1",
        api_key="sk-service",
        model_name="service-model",
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="default-key",
        default_model_name="default-model",
        layer_overrides={
            "L1": {"service_id": service_id},
            "L2": {"service_id": 9999},
            "L3": {"model_name": "legacy-model"},
        },
    )

    with Session(engine) as db:
        assert resolve_layer(db, "L1") == EndpointConfig(
            base_url="https://service.example/v1",
            api_key="sk-service",
            model_name="service-model",
        )
        # 服务已删/不存在：回落默认槽
        assert resolve_layer(db, "L2") == EndpointConfig(
            base_url="https://default.example/v1",
            api_key="default-key",
            model_name="default-model",
        )
        # 旧三件套形态保持原语义
        assert resolve_layer(db, "L3") == EndpointConfig(
            base_url="https://default.example/v1",
            api_key="default-key",
            model_name="legacy-model",
        )


def test_settings_out_exposes_service_id_without_key(engine) -> None:
    service_id = _add_service(
        engine,
        base_url="https://service.example/v1",
        api_key="sk-service",
        model_name="service-model",
        is_verified=True,
    )
    _add_settings(
        engine,
        layer_overrides={"L1": {"service_id": service_id}},
    )

    app = FastAPI()
    app.include_router(settings_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    body = TestClient(app).get("/api/settings/model").json()

    layer = body["layer_overrides"]["L1"]
    assert layer == {
        "base_url": "https://service.example/v1",
        "model_name": "service-model",
        "has_api_key": True,
        "service_id": service_id,
    }


def test_capture_snapshot_expands_service_and_drops_missing(engine) -> None:
    service_id = _add_service(
        engine,
        base_url="https://service.example/v1",
        api_key="sk-service",
        model_name="service-model",
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="default-key",
        default_model_name="default-model",
        layer_overrides={
            "L1": {"service_id": service_id},
            "L2": {"service_id": 9999},
            "L3": {
                "base_url": "https://legacy.example/v1",
                "api_key": "legacy-key",
                "model_name": "legacy-model",
            },
        },
    )

    with Session(engine) as db:
        snapshot = capture_model_snapshot(db)

    assert snapshot["layer_overrides"]["L1"]["base_url"] == "https://service.example/v1"
    assert snapshot["layer_overrides"]["L1"]["model_name"] == "service-model"
    # 快照里是机器密钥加密的 token，不能再出现明文
    assert snapshot["layer_overrides"]["L1"]["api_key"] != "sk-service"
    assert (
        secret_store.decrypt_token(snapshot["layer_overrides"]["L1"]["api_key"])
        == "sk-service"
    )
    # 缺失服务：该层直接移除，任务执行时回落默认槽
    assert "L2" not in snapshot["layer_overrides"]
    assert snapshot["layer_overrides"]["L3"]["model_name"] == "legacy-model"

    assert endpoint_from_snapshot(snapshot, "L1") == EndpointConfig(
        base_url="https://service.example/v1",
        api_key="sk-service",
        model_name="service-model",
    )
    assert endpoint_from_snapshot(snapshot, "L2") == EndpointConfig(
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="default-model",
    )

    session = SnapshotSettingsSession(snapshot)
    assert resolve_layer(session, "L1") == endpoint_from_snapshot(snapshot, "L1")


# ---------- 拉取可用模型列表 ----------


def test_fetch_models_borrows_default_slot_key(client, engine, http_mock: dict) -> None:
    _add_settings(
        engine,
        default_base_url="https://open.example/v1/",
        default_api_key="sk-default",
        default_model_name="default-model",
    )
    http_mock["queue"].append(
        _FakeResponse(
            payload={"data": [{"id": "glm-b"}, {"id": "glm-a"}, {"id": "glm-a"}]}
        )
    )

    body = client.post(
        f"{API}/fetch-models", json={"base_url": "https://open.example/v1"}
    ).json()

    assert body == {"ok": True, "models": ["glm-a", "glm-b"], "error": None}
    call = http_mock["calls"][0]
    # 请求地址尾斜杠归一化，且只传 base_url 时借用默认槽 Key
    assert call["url"] == "https://open.example/v1/models"
    assert call["headers"] == {"Authorization": "Bearer sk-default"}
    assert http_mock["timeouts"] == [15.0]


def test_fetch_models_borrows_layer_override_key(client, engine, http_mock: dict) -> None:
    _add_settings(
        engine,
        default_base_url="https://default.example/v1",
        default_api_key="",
        default_model_name="default-model",
        layer_overrides={
            # 服务引用没有内联 Key，应跳过
            "L2": {"service_id": 404},
            "L3": {
                "base_url": "https://layered.example/v1/",
                "api_key": "sk-layer",
                "model_name": "layer-model",
            },
        },
    )
    http_mock["queue"].append(
        _FakeResponse(payload={"data": [{"id": "layered-model"}]})
    )

    body = client.post(
        f"{API}/fetch-models", json={"base_url": "https://layered.example/v1"}
    ).json()

    assert body == {"ok": True, "models": ["layered-model"], "error": None}
    # 默认槽 Key 为空时，借用层覆盖中同地址端点的 Key
    assert http_mock["calls"][0]["headers"] == {"Authorization": "Bearer sk-layer"}


def test_fetch_models_borrows_service_key(client, engine, http_mock: dict) -> None:
    service_id = _add_service(
        engine,
        base_url="https://service.example/v1",
        api_key="sk-service",
        model_name="service-model",
        is_verified=True,
    )
    http_mock["queue"].append(_FakeResponse(payload={"data": [{"id": "model-x"}]}))

    body = client.post(
        f"{API}/fetch-models",
        json={"base_url": "https://service.example/v1", "service_id": service_id},
    ).json()

    assert body["ok"] is True
    assert body["models"] == ["model-x"]
    assert http_mock["calls"][0]["headers"] == {"Authorization": "Bearer sk-service"}


def test_fetch_models_borrows_default_service_key_with_different_base_url(
    client, engine, http_mock: dict
) -> None:
    # 文本模型 Key 留空沿用主模型：地址不同（网关/聚合服务）也借用默认服务 Key
    _add_service(
        engine,
        base_url="https://main.example/v1",
        api_key="sk-main",
        model_name="main-model",
        is_default=True,
        is_verified=True,
    )
    _add_settings(
        engine,
        default_base_url="https://main.example/v1",
        default_api_key="sk-main",
        default_model_name="main-model",
    )
    http_mock["queue"].append(_FakeResponse(payload={"data": [{"id": "text-model"}]}))

    body = client.post(
        f"{API}/fetch-models", json={"base_url": "https://text.example/v1"}
    ).json()

    assert body == {"ok": True, "models": ["text-model"], "error": None}
    assert http_mock["calls"][0]["headers"] == {"Authorization": "Bearer sk-main"}


def test_fetch_models_non_2xx_returns_error_with_status(
    client, engine, http_mock: dict
) -> None:
    http_mock["queue"].append(_error_response(401))

    body = client.post(
        f"{API}/fetch-models",
        json={"base_url": "https://open.example/v1", "api_key": "sk-bad"},
    ).json()

    assert body["ok"] is False
    assert "401" in body["error"]
    assert body["models"] == []


def test_fetch_models_parses_ollama_style(client, engine, http_mock: dict) -> None:
    http_mock["queue"].append(
        _FakeResponse(
            payload={"models": [{"name": "qwen2.5"}, {"name": "llama3"}]}
        )
    )

    body = client.post(
        f"{API}/fetch-models",
        json={"base_url": "http://localhost:11434/v1", "api_key": "ollama"},
    ).json()

    assert body == {"ok": True, "models": ["llama3", "qwen2.5"], "error": None}

"""设置页「测试连接」接口：缺 Key、成功探活与上游异常转换。"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze.provider import (
    EndpointConfig,
    ProviderError,
    ping_model,
)
from core.api import settings as settings_api
from core.database import Base, get_db, make_engine
from core.llm import client as client_mod
from core.llm.errors import ConfigurationError
from core.models.settings import ModelSettings
from core.services import secret_store

TEST_URL = "/api/settings/model/test"


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'model_test.db'}")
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
def ping_mock(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"calls": [], "result": "actual-model", "error": None}

    def fake_ping(cfg, *, timeout: float = 20.0) -> str:
        state["calls"].append({"cfg": cfg, "timeout": timeout})
        if state["error"] is not None:
            raise state["error"]
        return state["result"]

    monkeypatch.setattr(settings_api, "ping_model", fake_ping)
    return state


def _payload(api_key: str | None = "") -> dict:
    return {
        "default_model": {
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": api_key,
            "model_name": "glm-5.3-flash",
        }
    }


def _save_default(engine, api_key: str) -> None:
    secret_store.set_secret("settings/default", api_key)
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://saved.example/v1",
                default_model_name="saved-model",
            )
        )
        db.commit()


def test_missing_api_key_returns_readable_error(
    client: TestClient, engine, ping_mock: dict
) -> None:
    response = client.post(TEST_URL, json=_payload(api_key=""))

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["latency_ms"] is None
    assert body["error"] == "未配置 API Key"
    assert ping_mock["calls"] == []
    # 测试接口不得顺手创建配置行
    with Session(engine) as db:
        assert db.get(ModelSettings, 1) is None


def test_blank_key_falls_back_to_saved_key(
    client: TestClient, engine, ping_mock: dict
) -> None:
    _save_default(engine, "stored-key")

    response = client.post(TEST_URL, json=_payload(api_key=""))

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "ok": True,
        "latency_ms": body["latency_ms"],
        "model": "actual-model",
        "error": None,
    }
    assert isinstance(body["latency_ms"], int)
    assert ping_mock["calls"][0]["cfg"].api_key == "stored-key"
    assert ping_mock["calls"][0]["timeout"] == 20.0


def test_draft_key_overrides_saved_key(
    client: TestClient, engine, ping_mock: dict
) -> None:
    _save_default(engine, "stored-key")

    response = client.post(TEST_URL, json=_payload(api_key="draft-key"))

    assert response.json()["ok"] is True
    cfg = ping_mock["calls"][0]["cfg"]
    assert cfg.api_key == "draft-key"
    assert cfg.base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert cfg.model_name == "glm-5.3-flash"


@pytest.mark.parametrize("missing_field", ["base_url", "model_name"])
def test_blank_endpoint_fields_return_error(
    client: TestClient, ping_mock: dict, missing_field: str
) -> None:
    payload = _payload(api_key="sk-test")
    payload["default_model"][missing_field] = "   "

    response = client.post(TEST_URL, json=payload)

    body = response.json()
    assert body["ok"] is False
    assert "请填写" in body["error"]
    assert ping_mock["calls"] == []


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, "认证失败"),
        (403, "认证失败"),
        (404, "模型不存在"),
        (429, "请求过于频繁"),
        (500, "暂时不可用"),
        (400, "拒绝了测试请求"),
    ],
)
def test_provider_status_codes_are_translated(
    client: TestClient,
    ping_mock: dict,
    status_code: int,
    expected: str,
) -> None:
    ping_mock["error"] = ProviderError("upstream failed", status_code=status_code)

    response = client.post(TEST_URL, json=_payload(api_key="sk-test"))

    body = response.json()
    assert body["ok"] is False
    assert expected in body["error"]
    assert "upstream failed" not in body["error"]


def test_timeout_and_network_errors_keep_client_message(
    client: TestClient, ping_mock: dict
) -> None:
    ping_mock["error"] = ProviderError("连接超时：模型服务未在 20 秒内响应")

    response = client.post(TEST_URL, json=_payload(api_key="sk-test"))

    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "连接超时：模型服务未在 20 秒内响应"


def test_test_endpoint_does_not_mutate_saved_settings(
    client: TestClient, engine, ping_mock: dict
) -> None:
    _save_default(engine, "stored-key")

    client.post(TEST_URL, json=_payload(api_key="draft-key"))

    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row is not None
        assert row.default_api_key == ""
        assert row.default_base_url == "https://saved.example/v1"
        assert row.default_model_name == "saved-model"
    assert secret_store.get_secret("settings/default") == "stored-key"


# ---------- 最小探活请求本身 ----------


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("response is not json")
        return self._payload


@pytest.fixture()
def http_mock(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"queue": [], "calls": [], "timeout": None}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **kwargs):
            state["timeout"] = timeout

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def post(self, url: str, json: dict | None = None, headers: dict | None = None):
            state["calls"].append({"url": url, "json": json, "headers": headers})
            item = state["queue"].pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(client_mod.httpx, "Client", FakeClient)
    return state


def _ping_cfg(**overrides) -> EndpointConfig:
    values = {
        "base_url": "https://open.bigmodel.cn/api/paas/v4/",
        "api_key": "sk-test-secret",
        "model_name": "glm-5.3-flash",
    }
    values.update(overrides)
    return EndpointConfig(**values)


def test_ping_sends_minimal_request_without_retry(http_mock: dict) -> None:
    http_mock["queue"].append(
        _FakeResponse(
            payload={
                "model": "glm-5.3-flash-actual",
                "choices": [{"message": {"content": "pong"}}],
            }
        )
    )

    model = ping_model(_ping_cfg())

    assert model == "glm-5.3-flash-actual"
    assert http_mock["timeout"] == 20.0
    assert len(http_mock["calls"]) == 1
    call = http_mock["calls"][0]
    assert call["url"] == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    assert call["json"] == {
        "model": "glm-5.3-flash",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 4,
    }
    assert call["headers"]["Authorization"] == "Bearer sk-test-secret"


def test_ping_requires_key_and_does_not_call_upstream(http_mock: dict) -> None:
    with pytest.raises(ConfigurationError):
        ping_model(_ping_cfg(api_key=""))

    assert http_mock["calls"] == []


def test_ping_401_redacts_key(http_mock: dict) -> None:
    secret = "sk-test-secret"
    http_mock["queue"].append(
        _FakeResponse(status_code=401, text=f"invalid api key: {secret}")
    )

    with pytest.raises(ProviderError) as excinfo:
        ping_model(_ping_cfg())

    assert excinfo.value.status_code == 401
    assert secret not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_ping_timeout_reports_chinese_message(http_mock: dict) -> None:
    http_mock["queue"].append(httpx.TimeoutException("timeout"))

    with pytest.raises(ProviderError) as excinfo:
        ping_model(_ping_cfg())

    assert excinfo.value.status_code is None
    assert "超时" in str(excinfo.value)


def test_ping_rejects_non_chat_response(http_mock: dict) -> None:
    http_mock["queue"].append(_FakeResponse(payload={"ok": True}))

    with pytest.raises(ProviderError) as excinfo:
        ping_model(_ping_cfg())

    assert "choices" in str(excinfo.value)


TEXT_MODEL_URL = "/api/settings/text-model"
TEXT_MODEL_TEST_URL = "/api/settings/text-model/test"


def _layers(engine) -> dict:
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        return dict(row.layer_overrides) if row is not None else {}


def test_test_text_model_requires_config(
    client: TestClient, engine, ping_mock: dict
) -> None:
    response = client.post(TEXT_MODEL_TEST_URL)

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "latency_ms": None,
        "model": None,
        "error": "尚未配置文本模型",
    }
    assert ping_mock["calls"] == []


def test_save_text_model_tests_and_writes_layers(
    client: TestClient, engine, ping_mock: dict
) -> None:
    response = client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["model"] == "actual-model"
    assert isinstance(body["latency_ms"], int)
    assert ping_mock["calls"][0]["cfg"] == EndpointConfig(
        base_url="https://text.example/v1",
        api_key="sk-text",
        model_name="text-model",
    )

    layers = _layers(engine)
    for key in ("L2", "L3", "L4"):
        assert layers[key] == {
            "base_url": "https://text.example/v1",
            "model_name": "text-model",
            "has_api_key": True,
        }
    assert secret_store.get_secret("layer/L2") == "sk-text"
    assert secret_store.get_secret("layer/L3") == "sk-text"
    assert secret_store.get_secret("layer/L4") == "sk-text"
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.text_model_verified is True
        assert row.text_model_last_error is None


def test_save_text_model_borrows_saved_layer_key(
    client: TestClient, engine, ping_mock: dict
) -> None:
    payload = {
        "base_url": "https://text.example/v1",
        "api_key": "sk-text",
        "model_name": "text-model",
    }
    assert client.put(TEXT_MODEL_URL, json=payload).json()["ok"] is True
    ping_mock["calls"].clear()

    response = client.put(
        TEXT_MODEL_URL,
        json={**payload, "api_key": "", "model_name": "text-model-2"},
    )

    assert response.json()["ok"] is True
    assert ping_mock["calls"][0]["cfg"].api_key == "sk-text"
    assert secret_store.get_secret("layer/L2") == "sk-text"


def test_save_text_model_without_key_borrows_default_key(
    client: TestClient, engine, ping_mock: dict
) -> None:
    secret_store.set_secret("settings/default", "main-key")

    response = client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://gateway.example/v1",
            "api_key": "",
            "model_name": "gateway-text",
        },
    )

    assert response.json()["ok"] is True
    assert ping_mock["calls"][0]["cfg"].api_key == "main-key"
    layers = _layers(engine)
    assert layers["L2"] == {
        "base_url": "https://gateway.example/v1",
        "model_name": "gateway-text",
    }
    assert secret_store.get_secret("layer/L2") is None


def test_save_text_model_failed_probe_does_not_write(
    client: TestClient, engine, ping_mock: dict
) -> None:
    ping_mock["error"] = ProviderError("upstream failed", status_code=401)

    response = client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    )

    body = response.json()
    assert body["ok"] is False
    assert body["error"] is not None
    assert _layers(engine) == {}
    assert secret_store.get_secret("layer/L2") is None


def test_test_saved_text_model_uses_layer_config(
    client: TestClient, engine, ping_mock: dict
) -> None:
    assert client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    ).json()["ok"] is True
    ping_mock["calls"].clear()

    response = client.post(TEXT_MODEL_TEST_URL)

    assert response.json()["ok"] is True
    assert ping_mock["calls"][0]["cfg"] == EndpointConfig(
        base_url="https://text.example/v1",
        api_key="sk-text",
        model_name="text-model",
    )
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.text_model_verified is True
        assert row.text_model_last_error is None


def test_text_model_test_failure_persists_state(
    client: TestClient, engine, ping_mock: dict
) -> None:
    assert client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    ).json()["ok"] is True
    ping_mock["error"] = ProviderError("upstream failed", status_code=401)

    response = client.post(TEXT_MODEL_TEST_URL)

    assert response.json()["ok"] is False
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.text_model_verified is False
        assert row.text_model_last_error is not None


def test_global_save_resets_text_verification_when_layers_change(
    client: TestClient, engine, ping_mock: dict
) -> None:
    assert client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    ).json()["ok"] is True
    with Session(engine) as db:
        assert db.get(ModelSettings, 1).text_model_verified is True

    payload = {
        "default_model": {
            "base_url": "https://main.example/v1",
            "api_key": "",
            "model_name": "main-model",
        },
        "asr": {"base_url": "", "api_key": "", "model_name": ""},
        "layer_overrides": {
            "L2": {
                "base_url": "https://other.example/v1",
                "api_key": "",
                "model_name": "other-model",
            },
            "L3": {
                "base_url": "https://other.example/v1",
                "api_key": "",
                "model_name": "other-model",
            },
            "L4": {
                "base_url": "https://other.example/v1",
                "api_key": "",
                "model_name": "other-model",
            },
        },
        "anchor_review": False,
    }

    assert client.put("/api/settings/model", json=payload).status_code == 200

    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.text_model_verified is False
        assert row.text_model_last_error is None


def test_delete_text_model_clears_layers_and_keys(
    client: TestClient, engine, ping_mock: dict
) -> None:
    assert client.put(
        TEXT_MODEL_URL,
        json={
            "base_url": "https://text.example/v1",
            "api_key": "sk-text",
            "model_name": "text-model",
        },
    ).json()["ok"] is True

    response = client.delete(TEXT_MODEL_URL)

    assert response.status_code == 204
    assert _layers(engine) == {}
    assert secret_store.get_secret("layer/L2") is None
    assert secret_store.get_secret("layer/L3") is None
    assert secret_store.get_secret("layer/L4") is None
    with Session(engine) as db:
        row = db.get(ModelSettings, 1)
        assert row.text_model_verified is False
        assert row.text_model_last_error is None

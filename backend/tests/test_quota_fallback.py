"""文本模型用量耗尽 → 主模型接替：client 层切换 + resolve 层粘性重定向。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.database import Base
from app.llm import client as client_mod
from app.llm import EndpointConfig, LLMClient, ProviderError, resolve_layer
from app.llm import resolve as resolve_mod
from app.models.settings import ModelSettings
from app.services import secret_store
from app.tasks.snapshot import SnapshotSettingsSession


class DemoModel(BaseModel):
    title: str


def _chat_payload(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("response is not json")
        return self._payload


@pytest.fixture
def http_mock(monkeypatch: pytest.MonkeyPatch) -> dict:
    """替换 httpx.Client：按队列依次返回响应，并记录每次请求。"""
    state: dict = {"queue": [], "calls": []}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **kwargs):
            self.timeout = timeout

        def __enter__(self) -> "FakeClient":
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


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(client_mod.time, "sleep", recorded.append)
    return recorded


@pytest.fixture(autouse=True)
def _clear_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    # 耗尽集合是进程级状态，用例间必须清零
    monkeypatch.setattr(resolve_mod, "_quota_exhausted", set())


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _text_cfg(**overrides) -> EndpointConfig:
    values = {
        "base_url": "https://text.example/v1",
        "api_key": "sk-text",
        "model_name": "cheap-text-4",
    }
    values.update(overrides)
    return EndpointConfig(**values)


def _main_cfg() -> EndpointConfig:
    return EndpointConfig(
        base_url="https://main.example/v1",
        api_key="sk-main",
        model_name="glm-main",
    )


def _valid() -> _FakeResponse:
    return _FakeResponse(payload=_chat_payload('{"title": "第一集"}'))


# ---------- client 层：当前调用接替 ----------


def test_429_retry_exhausted_switches_to_fallback(http_mock: dict, sleeps: list) -> None:
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    http_mock["queue"] = [
        _FakeResponse(status_code=429, text="rate limit"),
        _FakeResponse(status_code=429, text="rate limit"),
        _FakeResponse(status_code=429, text="rate limit"),
        _valid(),
    ]
    result = client.chat_json([], DemoModel)
    assert result.title == "第一集"
    # 前 3 次打文本模型（默认重试 2 次），第 4 次打主模型
    urls = [call["url"] for call in http_mock["calls"]]
    assert urls[:3] == ["https://text.example/v1/chat/completions"] * 3
    assert urls[3] == "https://main.example/v1/chat/completions"
    # 文本端点被标记耗尽，后续层 resolve 直接重定向
    assert resolve_mod.is_quota_exhausted(_text_cfg())


def test_quota_keyword_4xx_switches_without_retry(http_mock: dict, sleeps: list) -> None:
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    http_mock["queue"] = [
        _FakeResponse(
            status_code=403,
            text='{"error": {"message": "insufficient quota"}}',
        ),
        _valid(),
    ]
    result = client.chat_json([], DemoModel)
    assert result.title == "第一集"
    assert len(http_mock["calls"]) == 2
    assert http_mock["calls"][1]["url"] == "https://main.example/v1/chat/completions"


def test_chinese_quota_message_switches(http_mock: dict, sleeps: list) -> None:
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    http_mock["queue"] = [
        _FakeResponse(status_code=402, text="您的账户余额不足，用量已用完"),
        _valid(),
    ]
    assert client.chat_json([], DemoModel).title == "第一集"


def test_fallback_failure_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    http_mock["queue"] = [
        _FakeResponse(status_code=429, text="x"),
    ] * 3 + [
        _FakeResponse(status_code=500, text="boom"),
    ] * 3
    with pytest.raises(ProviderError):
        client.chat_json([], DemoModel)


def test_no_fallback_configured_raises(http_mock: dict, sleeps: list) -> None:
    client = LLMClient(_text_cfg())
    http_mock["queue"] = [_FakeResponse(status_code=429, text="x")] * 3
    with pytest.raises(ProviderError) as exc:
        client.chat_json([], DemoModel)
    assert "429" in str(exc.value)


def test_fallback_not_used_when_main_also_exhausted(http_mock: dict, sleeps: list) -> None:
    resolve_mod.mark_quota_exhausted(_main_cfg())
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    http_mock["queue"] = [_FakeResponse(status_code=429, text="x")] * 3
    with pytest.raises(ProviderError):
        client.chat_json([], DemoModel)
    # 未向主模型发任何请求，避免两个耗尽端点间空转
    assert all("main" not in call["url"] for call in http_mock["calls"])


def test_same_config_disables_fallback() -> None:
    cfg = _text_cfg()
    client = LLMClient(cfg, fallback_cfg=cfg)
    assert client._fallback_cfg is None


def test_timeout_and_connection_errors_do_not_fallback(
    http_mock: dict, sleeps: list
) -> None:
    client = LLMClient(_text_cfg(), fallback_cfg=_main_cfg())
    import httpx

    http_mock["queue"] = [httpx.TimeoutException("t")] * 3
    with pytest.raises(ProviderError):
        client.chat_json([], DemoModel)
    assert all("main" not in call["url"] for call in http_mock["calls"])
    assert not resolve_mod.is_quota_exhausted(_text_cfg())


# ---------- resolve 层：粘性重定向 ----------


def _add_settings(db: Session) -> None:
    db.add(
        ModelSettings(
            default_base_url="https://main.example/v1",
            default_model_name="glm-main",
            layer_overrides={
                "L2": {
                    "base_url": "https://text.example/v1",
                    "model_name": "cheap-text-4",
                    "has_api_key": True,
                }
            },
        )
    )
    db.commit()
    secret_store.set_secret("settings/default", "sk-main")
    secret_store.set_secret("layer/L2", "sk-text")


def test_exhausted_text_layer_redirects_to_defaults(db: Session) -> None:
    _add_settings(db)
    resolve_mod.mark_quota_exhausted(_text_cfg())

    cfg = resolve_layer(db, "L2")
    assert (cfg.base_url, cfg.model_name) == ("https://main.example/v1", "glm-main")
    # 视觉层不受文本耗尽影响
    assert resolve_layer(db, "L1").model_name == "glm-main"


def test_exhausted_layer_kept_when_main_also_exhausted(db: Session) -> None:
    _add_settings(db)
    resolve_mod.mark_quota_exhausted(_text_cfg())
    resolve_mod.mark_quota_exhausted(_main_cfg())

    cfg = resolve_layer(db, "L2")
    assert cfg.model_name == "cheap-text-4"


def test_no_override_layer_returns_defaults_unchanged(db: Session) -> None:
    _add_settings(db)
    resolve_mod.mark_quota_exhausted(_text_cfg())
    # L3 无覆盖：解析结果本来就是默认槽，无重定向需求
    assert resolve_layer(db, "L3").model_name == "glm-main"


def test_snapshot_session_redirects_to_snapshot_defaults() -> None:
    """快照会话同样生效：接替目标取快照内的默认槽，而非当前设置。"""
    snapshot = {
        "base_url": "https://main.example/v1",
        "api_key": secret_store.encrypt_token("sk-main"),
        "model_name": "glm-main",
        "layer_overrides": {
            "L2": {
                "base_url": "https://text.example/v1",
                "api_key": secret_store.encrypt_token("sk-text"),
                "model_name": "cheap-text-4",
            }
        },
    }
    session = SnapshotSettingsSession(snapshot)
    resolve_mod.mark_quota_exhausted(_text_cfg())

    cfg = resolve_layer(session, "L2")
    assert (cfg.base_url, cfg.model_name) == ("https://main.example/v1", "glm-main")

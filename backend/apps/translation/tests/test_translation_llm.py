"""P2.3d 翻译 LLM 接线测试：provider 移植、adapter 错误映射与 client 扩展。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.translation.translation.llm_adapter import (
    TranslationChat,
    TranslationLLMError,
    build_translation_chat,
)
from apps.translation.translation.prompts import (
    DRAFT_SYSTEM,
    POLISH_SYSTEM,
    THINKING_STANDARD_MARKER,
)
from apps.translation.translation.translation import (
    CarryOverModel,
    DraftOutputModel,
    PolishOutputModel,
    TranslationEntryModel,
    estimate_window_output_tokens,
    translate_window_draft,
    translate_window_polish,
)
from core.database import Base
from core.llm import client as client_mod
from core.llm import resolve as resolve_mod
from core.llm.client import LLMClient
from core.llm.errors import ProviderError
from core.llm.resolve import EndpointConfig
from core.models.settings import ModelSettings
from core.services import secret_store


class _DemoModel(BaseModel):
    title: str
    score: float


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("response is not json")
        return self._payload


@pytest.fixture(autouse=True)
def _clear_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    # 耗尽集合是进程级状态，用例间必须清零
    monkeypatch.setattr(resolve_mod, "_quota_exhausted", set())


@pytest.fixture
def http_mock(monkeypatch: pytest.MonkeyPatch) -> dict:
    """替换 httpx.Client：按队列依次返回响应，并记录每次请求。"""
    state: dict = {"queue": [], "calls": []}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **kwargs):
            self.timeout = timeout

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


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(client_mod.time, "sleep", recorded.append)
    return recorded


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _cfg(**overrides) -> EndpointConfig:
    values = {
        "base_url": "https://text.example/v1",
        "api_key": "sk-test-secret",
        "model_name": "GLM-5.3-Flash",
    }
    values.update(overrides)
    return EndpointConfig(**values)


def _valid_response() -> _FakeResponse:
    return _FakeResponse(
        payload={
            "choices": [
                {
                    "message": {"content": '{"title": "第一集", "score": 9.5}'},
                    "finish_reason": "stop",
                }
            ]
        }
    )


def _seg(segment_id: str, speaker: str, text: str) -> dict:
    return {
        "segment_id": segment_id,
        "segment_type": "dialogue",
        "speaker_name": speaker,
        "source_text": text,
    }


class _FakeProvider:
    """只实现 TranslationChat.chat 的鸭子类型替身，记录每次调用参数。"""

    def __init__(self, outputs: list[BaseModel]) -> None:
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    def chat(
        self,
        messages: list[dict],
        schema: type[BaseModel],
        *,
        temperature: float,
        thinking: str | None,
        reasoning_effort: str | None,
        max_tokens: int | None,
        stage: str,
    ) -> BaseModel:
        self.calls.append(
            {
                "messages": messages,
                "schema": schema,
                "temperature": temperature,
                "thinking": thinking,
                "reasoning_effort": reasoning_effort,
                "max_tokens": max_tokens,
                "stage": stage,
            }
        )
        return self.outputs.pop(0)


# ---------- 参照 translation.rs 两个 provider 用例 ----------


def test_translate_window_draft_with_fake_provider() -> None:
    provider = _FakeProvider(
        [
            DraftOutputModel(
                window_id="DRAFT",
                translations=[TranslationEntryModel(segment_id="s1", target_text="Let's go.")],
                carry_over=CarryOverModel(ongoing_state="leaving"),
            )
        ]
    )
    segments = [_seg("s1", "甲", "我们走吧。")]
    context = SimpleNamespace(prompt_text="[SOURCE SEGMENTS]\ns1 我们走吧。")

    entries, carry = translate_window_draft(provider, "fake", "DRAFT", context, 5, segments)

    assert len(entries) == 1
    assert entries[0].segment_id == "s1"
    assert entries[0].target_text == "Let's go."
    assert carry is not None
    assert carry.ongoing_state == "leaving"

    call = provider.calls[0]
    assert call["schema"] is DraftOutputModel
    assert call["thinking"] == "disabled"
    assert call["reasoning_effort"] is None
    assert call["max_tokens"] == min(estimate_window_output_tokens(5), 8192)
    assert call["stage"] == "draft"
    assert call["messages"][0] == {"role": "system", "content": DRAFT_SYSTEM}
    assert call["messages"][1] == {"role": "user", "content": context.prompt_text}


def test_translate_window_polish_with_fake_provider() -> None:
    provider = _FakeProvider(
        [
            PolishOutputModel(
                window_id="POLISH",
                translations=[
                    TranslationEntryModel(segment_id="s1", target_text="XIAOMAN: Let's go.")
                ],
                carry_over=CarryOverModel(),
            )
        ]
    )
    segments = [_seg("s1", "林小满", "林小满：我们走吧。")]
    draft = [TranslationEntryModel(segment_id="s1", target_text="Let's go.")]
    context = SimpleNamespace(prompt_text="[SOURCE SEGMENTS]\ns1 林小满：我们走吧。")

    entries, _carry = translate_window_polish(
        provider, "fake", "POLISH", context, draft, None, segments, False
    )

    assert len(entries) == 1
    assert entries[0].target_text == "XIAOMAN: Let's go."

    call = provider.calls[0]
    assert call["schema"] is PolishOutputModel
    # 源文本很短：参照允许思考，并给 low 推理档、不限制输出预算
    assert call["thinking"] == "enabled"
    assert call["reasoning_effort"] == "low"
    assert call["max_tokens"] is None
    assert call["stage"] == "polish"
    system = call["messages"][0]["content"]
    assert system.startswith(POLISH_SYSTEM)
    assert THINKING_STANDARD_MARKER in system
    user = call["messages"][1]["content"]
    assert user.startswith(context.prompt_text)
    assert "[FAITHFUL DRAFT]" in user
    assert "notes" not in user


# ---------- adapter 错误映射 ----------


def _chat_with_error(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> TranslationLLMError:
    provider = TranslationChat(_cfg())

    def _raise(*args, **kwargs):
        raise exc

    monkeypatch.setattr(provider._client, "chat_json", _raise)
    with pytest.raises(TranslationLLMError) as excinfo:
        provider.chat(
            [{"role": "user", "content": "hi"}],
            _DemoModel,
            temperature=0.0,
            thinking="disabled",
            reasoning_effort=None,
            max_tokens=None,
            stage="test",
        )
    return excinfo.value


def test_adapter_maps_finish_reason_length(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chat_with_error(
        monkeypatch,
        ProviderError("模型输出截断", raw_content='{"window_id":', finish_reason="length"),
    )

    assert error.code == "output_truncated"
    assert error.retryable is True


def test_adapter_maps_context_length_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chat_with_error(
        monkeypatch,
        ProviderError(
            '模型服务返回 HTTP 400：{"error":{"message":"maximum context length exceeded"}}',
            status_code=400,
        ),
    )

    assert error.code == "context_length"
    assert error.retryable is False


def test_adapter_maps_413_as_context_length(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chat_with_error(
        monkeypatch,
        ProviderError("模型服务返回 HTTP 413：payload too large", status_code=413),
    )

    assert error.code == "context_length"
    assert error.retryable is False


@pytest.mark.parametrize("status", [429, 500, 503])
def test_adapter_marks_rate_limit_and_5xx_retryable(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    error = _chat_with_error(
        monkeypatch,
        ProviderError(f"模型服务返回 HTTP {status}：上游异常", status_code=status),
    )

    assert error.code == "provider_error"
    assert error.retryable is True


def test_adapter_marks_timeout_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chat_with_error(
        monkeypatch, ProviderError("模型服务请求超时（已尝试 3 次）")
    )

    assert error.code == "provider_error"
    assert error.retryable is True


def test_adapter_marks_4xx_not_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    error = _chat_with_error(
        monkeypatch,
        ProviderError("模型服务返回 HTTP 401：认证失败", status_code=401),
    )

    assert error.code == "provider_error"
    assert error.retryable is False


def test_adapter_distinguishes_bad_json_and_schema_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_json = _chat_with_error(
        monkeypatch, ProviderError("内容不是 JSON", raw_content="不是 JSON")
    )
    assert bad_json.code == "bad_json"
    assert bad_json.retryable is False

    schema_error = _chat_with_error(
        monkeypatch,
        ProviderError("模型返回内容不符合结构", raw_content='{"window_id": "w"}'),
    )
    assert schema_error.code == "schema_validation"
    assert schema_error.retryable is False


# ---------- client 扩展 ----------


@pytest.mark.parametrize(("max_tokens", "expected"), [(4096, 4096), (None, 32768)])
def test_chat_json_max_tokens_passthrough(
    http_mock: dict, sleeps: list, max_tokens: int | None, expected: int
) -> None:
    http_mock["queue"].append(_valid_response())

    result = LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}], _DemoModel, max_tokens=max_tokens
    )

    assert result == _DemoModel(title="第一集", score=9.5)
    assert http_mock["calls"][0]["json"]["max_tokens"] == expected
    assert sleeps == []


def test_chat_json_max_tokens_survives_quota_fallback(
    http_mock: dict, sleeps: list
) -> None:
    primary = _cfg()
    fallback = _cfg(base_url="https://backup.example/v1", model_name="backup-model")
    http_mock["queue"].append(
        _FakeResponse(status_code=429, text="quota exceeded for this key")
    )
    http_mock["queue"].append(_valid_response())

    result = LLMClient(primary, fallback).chat_json(
        [{"role": "user", "content": "hi"}],
        _DemoModel,
        max_retries=0,
        max_tokens=4096,
    )

    assert result.title == "第一集"
    assert len(http_mock["calls"]) == 2
    assert http_mock["calls"][0]["json"]["max_tokens"] == 4096
    assert http_mock["calls"][1]["json"]["max_tokens"] == 4096
    assert http_mock["calls"][1]["json"]["model"] == "backup-model"


def test_parse_content_attaches_finish_reason(http_mock: dict, sleeps: list) -> None:
    content = '{"title": "第一集"}'
    http_mock["queue"].append(
        _FakeResponse(
            payload={
                "choices": [
                    {"message": {"content": content}, "finish_reason": "length"}
                ]
            }
        )
    )

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json(
            [{"role": "user", "content": "hi"}], _DemoModel
        )

    assert excinfo.value.finish_reason == "length"
    assert excinfo.value.raw_content == content
    assert sleeps == []


def test_parse_content_without_finish_reason_stays_none(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(
        _FakeResponse(
            payload={
                "choices": [
                    {"message": {"content": '{"title": "第一集"}'}}
                ]
            }
        )
    )

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json(
            [{"role": "user", "content": "hi"}], _DemoModel
        )

    assert excinfo.value.finish_reason is None


# ---------- 配置构造 ----------


def test_build_translation_chat_uses_default_slot(db: Session) -> None:
    secret_store.set_secret("settings/default", "sk-default")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
        )
    )
    db.commit()

    chat = build_translation_chat(db)

    assert isinstance(chat, TranslationChat)
    assert chat._client.cfg == EndpointConfig(
        base_url="https://default.example/v1",
        api_key="sk-default",
        model_name="default-model",
    )

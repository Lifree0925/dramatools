"""S4a 模型接入层单元测试：配置解析 + OpenAI 兼容客户端，全程不触网。"""

from __future__ import annotations

import base64
import copy
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p2_analyze._llm import CardValidationError, chat_card
from apps.analyze.pipeline.p2_analyze.repair import repair_card
from core.database import Base
from core.llm import (
    ConfigurationError,
    EndpointConfig,
    LLMClient,
    ProviderError,
    image_data_url,
    image_part,
    normalize_base_url,
    resolve_asr,
    resolve_layer,
)
from core.llm import client as client_mod
from core.models.settings import ModelSettings
from core.services import secret_store


class DemoModel(BaseModel):
    title: str
    score: float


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
    """替换 httpx.Client：按队列依次返回响应或抛异常，并记录每次请求。"""
    state: dict = {"queue": [], "calls": [], "timeouts": []}

    class FakeClient:
        def __init__(self, timeout: float | None = None, **kwargs):
            self.timeout = timeout
            state["timeouts"].append(timeout)

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *exc_info) -> bool:
            return False

        def post(self, url: str, json: dict | None = None, headers: dict | None = None):
            # 拷贝：真实 httpx 序列化发送，调用方后续修改 payload 不影响已发记录
            state["calls"].append(
                {"url": url, "json": copy.deepcopy(json), "headers": headers}
            )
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
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key": "sk-test-secret",
        "model_name": "GLM-5.3-Flash",
    }
    values.update(overrides)
    return EndpointConfig(**values)


def _valid_response() -> _FakeResponse:
    return _FakeResponse(payload=_chat_payload('{"title": "第一集", "score": 9.5}'))


# ---------- 配置解析 ----------


def test_resolve_layer_uses_override(db: Session) -> None:
    secret_store.set_secret("settings/default", "default-key")
    secret_store.set_secret("layer/L1", "vision-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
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

    assert resolve_layer(db, "L1") == EndpointConfig(
        base_url="https://vision.example/v1",
        api_key="vision-key",
        model_name="vision-model",
    )


def test_resolve_layer_falls_back_to_default(db: Session) -> None:
    secret_store.set_secret("settings/default", "default-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
            layer_overrides={"L1": {"base_url": "https://vision.example/v1"}},
        )
    )
    db.commit()

    assert resolve_layer(db, "L4") == EndpointConfig(
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="default-model",
    )


def test_resolve_layer_without_settings_row_returns_empty_config(db: Session) -> None:
    assert resolve_layer(db, "L1") == EndpointConfig(base_url="", api_key="", model_name="")


def test_resolve_layer_override_with_missing_fields_stays_empty(db: Session) -> None:
    # 层覆盖只填模型名（同服务商分层升档）时，base_url/key 回落默认槽
    secret_store.set_secret("settings/default", "default-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
            layer_overrides={"L2": {"model_name": "text-model"}},
        )
    )
    db.commit()

    assert resolve_layer(db, "L2") == EndpointConfig(
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="text-model",
    )


def test_resolve_layer_ignores_malformed_overrides(db: Session) -> None:
    secret_store.set_secret("settings/default", "default-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
            layer_overrides=["not-a-dict"],
        )
    )
    db.commit()

    assert resolve_layer(db, "L1").api_key == "default-key"


def test_resolve_asr_prefers_asr_slot(db: Session) -> None:
    secret_store.set_secret("settings/default", "default-key")
    secret_store.set_secret("settings/asr", "asr-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
            asr_base_url="https://asr.example/v1",
            asr_model_name="whisper-1",
        )
    )
    db.commit()

    assert resolve_asr(db) == EndpointConfig(
        base_url="https://asr.example/v1",
        api_key="asr-key",
        model_name="whisper-1",
    )


def test_resolve_asr_falls_back_when_base_url_blank(db: Session) -> None:
    secret_store.set_secret("settings/default", "default-key")
    secret_store.set_secret("settings/asr", "unused-key")
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://default.example/v1",
            default_model_name="default-model",
            asr_base_url="   ",
            asr_model_name="unused-model",
        )
    )
    db.commit()

    assert resolve_asr(db) == EndpointConfig(
        base_url="https://default.example/v1",
        api_key="default-key",
        model_name="default-model",
    )


# ---------- Base URL 归一化 ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://open.bigmodel.cn/api/paas/v4", "https://open.bigmodel.cn/api/paas/v4"),
        ("https://open.bigmodel.cn/api/paas/v4/", "https://open.bigmodel.cn/api/paas/v4"),
        (
            "https://open.bigmodel.cn/api/paas/v4/chat/completions",
            "https://open.bigmodel.cn/api/paas/v4",
        ),
        (
            "https://open.bigmodel.cn/api/paas/v4/chat/completions/",
            "https://open.bigmodel.cn/api/paas/v4",
        ),
        ("  https://example.com/v1/  ", "https://example.com/v1"),
        ("", ""),
    ],
)
def test_normalize_base_url(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


# ---------- 图片 data URL ----------


def test_image_part_builds_data_url() -> None:
    raw = b"\x89PNG\r\n\x1a\n"
    encoded = base64.b64encode(raw).decode("ascii")
    assert image_data_url(raw, "image/png") == f"data:image/png;base64,{encoded}"
    assert image_part(raw, "image/png") == {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{encoded}"},
    }


def test_chat_json_sends_image_content_block_unchanged(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].append(_valid_response())
    part = image_part(b"fake-jpeg", "image/jpeg")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图拆解"},
                part,
            ],
        }
    ]

    result = LLMClient(_cfg()).chat_json(messages, DemoModel)

    assert isinstance(result, DemoModel)
    sent = http_mock["calls"][0]["json"]["messages"]
    assert sent[0]["role"] == "system"
    assert sent[1]["content"][1] == part
    # 调用方列表不被就地修改
    assert len(messages) == 1
    assert sleeps == []


# ---------- 请求成功与 system 注入 ----------


def test_chat_json_success_payload_and_url(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].append(_valid_response())
    messages = [{"role": "user", "content": "拆解这段剧情"}]

    result = LLMClient(_cfg(base_url="https://x.example/v1/chat/completions/")).chat_json(
        messages, DemoModel, temperature=0.3
    )

    assert result == DemoModel(title="第一集", score=9.5)
    call = http_mock["calls"][0]
    assert call["url"] == "https://x.example/v1/chat/completions"
    assert call["json"]["model"] == "GLM-5.3-Flash"
    assert call["json"]["temperature"] == 0.3
    assert call["json"]["response_format"]["type"] == "json_schema"
    assert call["json"]["response_format"]["json_schema"]["name"] == "DemoModel"
    assert call["json"]["response_format"]["json_schema"]["schema"]["properties"]["title"]
    assert "DemoModel" in call["json"]["messages"][0]["content"]
    assert call["headers"]["Authorization"] == "Bearer sk-test-secret"
    assert sleeps == []


def test_chat_json_glm53_thinking_uses_high_reasoning(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())

    LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, thinking=True
    )

    # GLM-5.3 系列不认 thinking.enabled，必须显式给推理档位。
    assert http_mock["calls"][0]["json"]["reasoning_effort"] == "high"
    assert "thinking" not in http_mock["calls"][0]["json"]


def test_chat_json_glm53_defaults_to_low_reasoning(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())

    LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    # 不传会落到服务端默认 max，高量视觉调用会被思考阶段拖慢甚至超时。
    assert http_mock["calls"][0]["json"]["reasoning_effort"] == "low"
    assert "thinking" not in http_mock["calls"][0]["json"]


def test_build_payload_deepseek_disables_implicit_thinking() -> None:
    # DeepSeek flash 默认隐式推理，推理链会吃穿译文输出预算；必须显式关闭
    payload = LLMClient._build_payload(
        [{"role": "user", "content": "hi"}],
        DemoModel,
        "deepseek-chat-flash",
        temperature=0.0,
        thinking=False,
        reasoning_effort=None,
    )
    assert payload["thinking"] == {"type": "disabled"}


def test_build_payload_generic_model_omits_thinking() -> None:
    payload = LLMClient._build_payload(
        [{"role": "user", "content": "hi"}],
        DemoModel,
        "gpt-4o-mini",
        temperature=0.0,
        thinking=False,
        reasoning_effort=None,
    )
    assert "thinking" not in payload


def test_chat_json_thinking_400_degrades_by_dropping_key(
    http_mock: dict, sleeps: list
) -> None:
    """thinking.enabled 被拒绝时降级为移除键，而不是 low 等厂商私有值。

    回归：low 是智谱系取值，多数 OpenAI 兼容服务商只认 enabled/disabled
    或直接拒绝未知值，导致 polish 窗口一次尝试即永久失败。
    """
    http_mock["queue"].append(
        _FakeResponse(status_code=400, payload={"error": {"code": "bad_request"}})
    )
    http_mock["queue"].append(_valid_response())

    result = LLMClient(_cfg(model_name="gpt-4o-mini")).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, thinking=True
    )

    assert isinstance(result, DemoModel)
    first = http_mock["calls"][0]["json"]
    second = http_mock["calls"][1]["json"]
    assert first["thinking"] == {"type": "enabled"}
    # 降级重发不携带 thinking 键，等价普通请求
    assert "thinking" not in second


def test_chat_json_explicit_reasoning_effort_passthrough(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())

    LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}],
        DemoModel,
        reasoning_effort="max",
    )

    assert http_mock["calls"][0]["json"]["reasoning_effort"] == "max"


def test_chat_json_other_models_keep_thinking_field(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())

    LLMClient(_cfg(model_name="gpt-4o")).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, thinking=True
    )

    # 非 GLM-5.3 服务商不认 reasoning_effort，仍沿用 thinking 开关。
    assert http_mock["calls"][0]["json"]["thinking"] == {"type": "enabled"}
    assert "reasoning_effort" not in http_mock["calls"][0]["json"]


def test_chat_json_appends_schema_instruction_to_existing_system(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())
    messages = [
        {"role": "system", "content": "你是短剧拆解器"},
        {"role": "user", "content": "开始"},
    ]

    LLMClient(_cfg()).chat_json(messages, DemoModel)

    sent = http_mock["calls"][0]["json"]["messages"]
    assert len(sent) == 2
    assert sent[0]["content"].startswith("你是短剧拆解器")
    assert "DemoModel" in sent[0]["content"]


# ---------- 重试与退避 ----------


def test_chat_json_retries_429_then_succeeds(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].extend(
        [
            _FakeResponse(status_code=429, text="rate limited"),
            _valid_response(),
        ]
    )

    result = LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, max_retries=2
    )

    assert result.title == "第一集"
    assert len(http_mock["calls"]) == 2
    assert sleeps == [1.0]


def test_chat_json_5xx_backoff_then_succeeds(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].extend(
        [
            _FakeResponse(status_code=500, text="boom"),
            _FakeResponse(status_code=503, text="busy"),
            _valid_response(),
        ]
    )

    result = LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, max_retries=2
    )

    assert result.score == 9.5
    assert len(http_mock["calls"]) == 3
    assert sleeps == [1.0, 2.0]


def test_chat_json_retry_exhausted_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    secret = "sk-test-secret"
    http_mock["queue"].extend(
        [_FakeResponse(status_code=500, text=f"upstream echo {secret}") for _ in range(3)]
    )

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    assert excinfo.value.status_code == 500
    assert len(http_mock["calls"]) == 3
    assert sleeps == [1.0, 2.0]
    assert secret not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_chat_json_timeout_retries_then_succeeds(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].extend(
        [
            httpx.TimeoutException("timeout"),
            _valid_response(),
        ]
    )

    result = LLMClient(_cfg()).chat_json(
        [{"role": "user", "content": "hi"}], DemoModel, max_retries=1
    )

    assert result.title == "第一集"
    assert len(http_mock["calls"]) == 2
    assert sleeps == [1.0]


def test_chat_json_timeout_exhausted_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].extend([httpx.TimeoutException("timeout") for _ in range(3)])

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json(
            [{"role": "user", "content": "hi"}], DemoModel, max_retries=2
        )

    assert excinfo.value.status_code is None
    assert len(http_mock["calls"]) == 3
    assert sleeps == [1.0, 2.0]


def test_chat_json_client_error_does_not_retry(http_mock: dict, sleeps: list) -> None:
    # 400 会先降级 json_object 重发一次；降级后仍 400 才抛错，且不进入退避重试
    http_mock["queue"].append(_FakeResponse(status_code=400, text="bad request"))
    http_mock["queue"].append(_FakeResponse(status_code=400, text="bad request"))

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json(
            [{"role": "user", "content": "hi"}], DemoModel, max_retries=2
        )

    assert excinfo.value.status_code == 400
    assert len(http_mock["calls"]) == 2
    # 第二次请求已降级为 json_object
    assert http_mock["calls"][1]["json"]["response_format"] == {"type": "json_object"}
    assert sleeps == []


def test_chat_json_401_redacts_api_key(http_mock: dict, sleeps: list) -> None:
    secret = "sk-test-secret"
    http_mock["queue"].append(
        _FakeResponse(status_code=401, text=f"invalid api key: {secret}")
    )

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    assert excinfo.value.status_code == 401
    assert secret not in str(excinfo.value)
    assert "***" in str(excinfo.value)
    assert sleeps == []


def test_chat_json_connection_error_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].append(httpx.ConnectError("connection refused"))

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    assert excinfo.value.status_code is None
    assert len(http_mock["calls"]) == 1
    assert sleeps == []


# ---------- schema 校验失败 ----------


@pytest.mark.parametrize(
    "content",
    [
        "这不是 JSON",
        '{"title": "第一集"}',
    ],
)
def test_chat_json_invalid_content_raises_provider_error(
    http_mock: dict, sleeps: list, content: str
) -> None:
    http_mock["queue"].append(_FakeResponse(payload=_chat_payload(content)))

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    # 上游 HTTP 成功但内容不合格，没有可用的上游状态码
    assert excinfo.value.status_code is None
    assert "DemoModel" in str(excinfo.value)
    # 原始文本要随异常带出，修复专家才能回灌
    assert excinfo.value.raw_content == content
    # schema 解析失败不重试
    assert len(http_mock["calls"]) == 1
    assert sleeps == []


def test_chat_json_non_json_response_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].append(_FakeResponse(status_code=200, payload=None, text="<html>"))

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    assert excinfo.value.status_code == 200
    assert len(http_mock["calls"]) == 1


def test_chat_json_missing_choices_raises_provider_error(http_mock: dict, sleeps: list) -> None:
    http_mock["queue"].append(_FakeResponse(payload={"choices": []}))

    with pytest.raises(ProviderError) as excinfo:
        LLMClient(_cfg()).chat_json([{"role": "user", "content": "hi"}], DemoModel)

    assert "choices" in str(excinfo.value)


def test_chat_json_requires_api_key(http_mock: dict, sleeps: list) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        LLMClient(_cfg(api_key="")).chat_json(
            [{"role": "user", "content": "hi"}], DemoModel
        )

    assert "API Key" in str(excinfo.value)
    assert http_mock["calls"] == []
    assert sleeps == []


# ---------- 修复专家 ----------


def _invalid_response(content: str = '{"title": "第一集"}') -> _FakeResponse:
    return _FakeResponse(payload=_chat_payload(content))


def test_repair_card_feeds_back_raw_output_with_high_reasoning(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].extend([_invalid_response(), _valid_response()])
    messages = [{"role": "user", "content": "拆解这段剧情"}]
    error = ProviderError("模型返回内容不符合 DemoModel 结构：score 缺失")

    card = repair_card(
        LLMClient(_cfg()),
        messages,
        DemoModel,
        error,
        '{"title": "第一集"}',
        context="L3 弧卡",
    )

    assert card == DemoModel(title="第一集", score=9.5)
    assert len(http_mock["calls"]) == 2
    first = http_mock["calls"][0]["json"]
    assert first["reasoning_effort"] == "high"
    assert "thinking" not in first
    assert first["max_tokens"] == 32768
    assert http_mock["timeouts"][0] == 600.0
    prompt = first["messages"][-1]["content"]
    assert '{"title": "第一集"}' in prompt
    assert "score 缺失" in prompt
    assert "DemoModel" in prompt
    assert "逐字段对照 schema" in prompt
    # 第二次重灌带上第一次修复失败的输出，而不是一直用最初那份
    second = http_mock["calls"][1]["json"]
    assert second["reasoning_effort"] == "high"
    assert '{"title": "第一集"}' in second["messages"][-1]["content"]


def test_repair_card_raises_after_two_failed_attempts(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].extend(
        [_invalid_response('{"title": "第一集"}'), _invalid_response('{"score": 3}')]
    )

    with pytest.raises(CardValidationError) as excinfo:
        repair_card(
            LLMClient(_cfg()),
            [{"role": "user", "content": "hi"}],
            DemoModel,
            "初始校验错误",
            "旧输出",
        )

    assert "修复专家" in str(excinfo.value)
    # 报告最后一次修复尝试的原始输出
    assert excinfo.value.raw_output == '{"score": 3}'
    assert len(http_mock["calls"]) == 2


def test_chat_card_passes_high_reasoning_to_client(
    http_mock: dict, sleeps: list
) -> None:
    http_mock["queue"].append(_valid_response())

    chat_card(
        LLMClient(_cfg()),
        [{"role": "user", "content": "hi"}],
        DemoModel,
        thinking=True,
        reasoning_effort="high",
    )

    assert http_mock["calls"][0]["json"]["reasoning_effort"] == "high"


def test_chat_card_auto_repair_recovers_from_schema_failures(
    http_mock: dict, sleeps: list
) -> None:
    # 正常路径 3 次均失败，第 4 次为修复专家的重生成
    http_mock["queue"].extend(
        [_invalid_response(), _invalid_response(), _invalid_response(), _valid_response()]
    )

    card = chat_card(
        LLMClient(_cfg()),
        [{"role": "user", "content": "hi"}],
        DemoModel,
        auto_repair=True,
    )

    assert card == DemoModel(title="第一集", score=9.5)
    assert len(http_mock["calls"]) == 4
    repair_call = http_mock["calls"][3]["json"]
    assert repair_call["reasoning_effort"] == "high"
    prompt = repair_call["messages"][-1]["content"]
    assert "上一次输出如下" in prompt
    assert '{"title": "第一集"}' in prompt


def test_chat_card_auto_repair_failure_raises_original_error(
    http_mock: dict, sleeps: list
) -> None:
    # 3 次正常调用 + 2 次修复尝试全部失败
    http_mock["queue"].extend([_invalid_response() for _ in range(5)])

    with pytest.raises(CardValidationError) as excinfo:
        chat_card(
            LLMClient(_cfg()),
            [{"role": "user", "content": "hi"}],
            DemoModel,
            auto_repair=True,
        )

    assert len(http_mock["calls"]) == 5
    assert excinfo.value.raw_output == '{"title": "第一集"}'

"""翻译层 LLM 适配：把 LLMClient 的异常收敛成翻译流程可判定的错误码。

参照 mangatrans `llm/openai_compat.rs` 的错误分层：只有超时/网络/429/5xx
和明确可恢复的截断才标记 retryable，认证、参数、上下文超限与结构错误
直接失败，避免任务层对不可恢复错误反复重排。
"""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.llm.client import LLMClient
from core.llm.errors import ProviderError
from core.llm.resolve import EndpointConfig, resolve_defaults

logger = logging.getLogger(__name__)

# 与参照 openai_compat.rs 的 CONTEXT_LENGTH_MARKERS 逐项一致：不同服务商
# 对上下文/输出预算超限的措辞差异很大，只能按特征文本兜底识别。
_CONTEXT_LENGTH_MARKERS = (
    "context length",
    "context_length",
    "context window",
    "context limit",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
    "reduce the length",
    "max_tokens",
    "上下文长度",
    "超出上下文",
    "请求过长",
)


class TranslationLLMError(Exception):
    """翻译调用失败的归一化异常（对应参照 LlmError 的 code/retryable 语义）。"""

    def __init__(self, message: str, retryable: bool, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.code = code


def _is_context_length_error(status: int | None, detail: str) -> bool:
    """按参照 is_context_length_error 判定：413 直接命中，其余看文本特征。"""
    if status == 413:
        return True
    if status not in (400, 422):
        return False
    lowered = detail.lower()
    return any(marker in lowered for marker in _CONTEXT_LENGTH_MARKERS)


def _map_provider_error(exc: ProviderError) -> TranslationLLMError:
    detail = str(exc)
    if exc.finish_reason == "length":
        # 输出被截断属于可恢复错误：翻译层会关思考、提预算后重试
        return TranslationLLMError(detail, True, "output_truncated")
    status = exc.status_code
    if _is_context_length_error(status, detail):
        return TranslationLLMError(detail, False, "context_length")
    if status is None and exc.raw_content is not None:
        # 区分参照里的两条路径：JSON 本身非法走 chat_json 的低温度重问，
        # JSON 合法但字段不符走 chat_json_validate 的 [FIX] 重问
        try:
            json.loads(exc.raw_content)
        except ValueError:
            return TranslationLLMError(detail, False, "bad_json")
        return TranslationLLMError(detail, False, "schema_validation")
    if status is None or status == 429 or status >= 500:
        # 超时/网络错误没有状态码；LLMClient 已做过退避重试，这里保留可重排标记
        return TranslationLLMError(detail, True, "provider_error")
    if status == 200:
        # 网关/代理返回 HTML 或非 JSON 内容：服务端偶发异常，可重排；
        # 判不可重排会让窗口一次尝试即永久失败
        return TranslationLLMError(detail, True, "provider_error")
    return TranslationLLMError(detail, False, "provider_error")


class TranslationChat:
    """翻译流程使用的 Chat 包装：统一 thinking 映射与错误码。"""

    def __init__(self, cfg: EndpointConfig, fallback: EndpointConfig | None = None) -> None:
        self._client = LLMClient(cfg, fallback)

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
        timeout: float | None = None,
    ) -> BaseModel:
        # llm_calls 用量账本属于后续阶段；当前 stage 只用于日志定位窗口/阶段
        logger.debug(
            "翻译 LLM 调用 stage=%s model=%s thinking=%s max_tokens=%s",
            stage,
            self._client.cfg.model_name,
            thinking,
            max_tokens,
        )
        try:
            return self._client.chat_json(
                messages,
                schema,
                temperature=temperature,
                thinking=thinking == "enabled",
                reasoning_effort=reasoning_effort,
                max_tokens=max_tokens,
                # None 时维持客户端 300s 默认；预生成等短任务由调用方显式收紧
                timeout=timeout if timeout is not None else 300.0,
            )
        except ProviderError as exc:
            raise _map_provider_error(exc) from exc


def build_translation_chat(db: Session) -> TranslationChat:
    """翻译任务直接复用默认文本模型槽。

    翻译是单阶段任务，不参与 L1–L4 的分层覆盖：用户为拆解各层换模型时
    不应意外改变翻译模型；后续若需要独立翻译槽位再扩展解析。
    """
    return TranslationChat(resolve_defaults(db))

"""LLM 卡片调用统一入口：结构校验失败重试一次，再失败显式报错。

Provider 层的 chat_json 负责传输与 JSON 解析；本模块再兜一层 Pydantic 校验，
因为质量规则要求卡片字段与枚举严格可入库，不能把校验失败静默降级。
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.pipeline.p2_analyze.provider import ProviderError

logger = logging.getLogger(__name__)

CardT = TypeVar("CardT", bound=BaseModel)


class CardValidationError(RuntimeError):
    """重试后仍未通过 Pydantic 校验的卡片输出。"""

    def __init__(self, message: str, *, raw_output: str | None = None) -> None:
        super().__init__(message)
        # 最后一次模型原始文本：修复专家据此做定点重生成，无需再盲跑一轮
        self.raw_output = raw_output


def _raw_text(value: object) -> str | None:
    """把客户端返回值统一成可回灌文本；拿不到文本时返回 None。"""

    if isinstance(value, str):
        return value
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _is_schema_failure(exc: ProviderError, model: type[BaseModel]) -> bool:
    """Provider 把 Pydantic 校验失败包装成 ProviderError，需要识别出来重试。

    真实 LLMClient 在响应结构不合法时抛
    `ProviderError("模型返回内容不符合 <Schema> 结构")`；HTTP/超时类错误
    不应重试（Provider 内部已按退避处理），因此只认这个结构与 schema 名。
    """

    message = str(exc)
    return "模型返回内容不符合" in message and model.__name__ in message


def chat_card(
    client,
    messages: list[dict],
    model: type[CardT],
    *,
    temperature: float = 0.0,
    context: str = "",
    timeout: float | None = None,
    auto_repair: bool = False,
    thinking: bool = False,
    reasoning_effort: str | None = None,
    max_retries: int | None = None,
) -> CardT:
    """调用模型并返回校验后的卡片实例；最多尝试两次。

    timeout 供 L3/L4 这类大输入层单独放宽：多集聚合时模型思考时间明显
    长于单场景，沿用默认 300s 会被误判为服务超时。
    auto_repair 仅 L2/L3/L4 开启：这些层失败会拖垮整份报告，值得再做
    带上下文的重生成；L1 已有逐场景降级兜底，不做额外修复。
    thinking 透传给 client，仅修复专家路径会置 True。
    reasoning_effort 透传给 client（仅 GLM-5.3 生效），L1/锚点用 low 提速。
    max_retries 透传给 client，供 L1/锚点这类高量调用收紧重试预算。
    """

    last_error: Exception | None = None
    last_raw: str | None = None
    current_messages = messages
    # GLM 输出存在间歇性波动（同场景偶发坏 JSON/字段漂移），重试 2 次
    # 显著降低单场景失败率；L1 失败已有跳过兜底，重试成本可控
    for attempt in range(3):
        raw = None
        try:
            # None 表示沿用 Provider 默认超时，不能把 None 透传成无限等待
            extra = {} if timeout is None else {"timeout": timeout}
            # 只在显式指定时传参：部分测试替身/旧客户端不接受这些关键字
            if thinking:
                extra["thinking"] = True
            if reasoning_effort is not None:
                extra["reasoning_effort"] = reasoning_effort
            if max_retries is not None:
                extra["max_retries"] = max_retries
            raw = client.chat_json(
                current_messages, model, temperature=temperature, **extra
            )
            if isinstance(raw, model):
                return raw
            return model.model_validate(raw)
        except (ValidationError, json.JSONDecodeError) as exc:
            last_error = exc
            last_raw = _raw_text(raw) or last_raw
        except ProviderError as exc:
            if not _is_schema_failure(exc, model):
                raise
            last_error = exc
            # 真实客户端把校验失败包成 ProviderError，原始文本在 raw_content
            last_raw = getattr(exc, "raw_content", None) or last_raw
        if attempt == 0:
            # 把校验错误回灌给模型，比盲目重试同一条 prompt 更能纠正枚举/字段漂移。
            current_messages = messages + [
                {
                    "role": "user",
                    "content": (
                        f"上一次输出未通过 {model.__name__} 结构校验：{last_error}\n"
                        "请严格按给定字段、枚举与证据格式重新输出完整 JSON，"
                        "不要新增字段，也不要输出 JSON 以外的解释文字。"
                    ),
                }
            ]

    label = context or model.__name__
    error = CardValidationError(
        f"{label} 输出校验失败（已重试 1 次）：{last_error}",
        raw_output=last_raw,
    )
    if auto_repair and last_raw:
        # 延迟导入：repair 依赖本模块的 CardValidationError，顶层互导会成环
        from app.pipeline.p2_analyze.repair import repair_card

        logger.info("修复专家介入：%s", label)
        try:
            card = repair_card(
                client, messages, model, last_error, last_raw, context=context
            )
        except Exception as exc:  # noqa: BLE001 修复失败仍走原错误路径
            logger.warning("修复专家未能修复 %s：%s", label, exc)
            raise error from exc
        logger.info("修复专家完成：%s", label)
        return card
    raise error

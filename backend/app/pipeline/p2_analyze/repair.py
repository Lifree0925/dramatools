"""修复专家：把校验失败的上一次输出与具体错误回灌给模型，定点重生成。

普通重试只是重复原 prompt，枚举/字段漂移往往原样复现；带上原始输出与
校验错误再开启思考模式，模型才能逐字段对照 schema 纠正。
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.pipeline.p2_analyze._llm import CardValidationError
from app.pipeline.p2_analyze.provider import ProviderError

logger = logging.getLogger(__name__)

CardT = TypeVar("CardT", bound=BaseModel)

# 修复是失败后的最后兜底，尝试次数必须收敛，避免坏输出反复放大成本
_REPAIR_ATTEMPTS = 2
_REPAIR_TIMEOUT = 600.0


def _raw_text(value: object) -> str:
    """统一成文本：真实客户端给字符串，测试/兼容路径可能给已解析对象。"""

    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _build_messages(
    messages: list[dict],
    schema: type[BaseModel],
    error: object,
    raw_output: str,
) -> list[dict]:
    return messages + [
        {
            "role": "user",
            "content": (
                f"上一次输出如下：\n{raw_output}\n\n"
                f"该输出未通过 {schema.__name__} 结构校验，错误是：\n{error}\n\n"
                "请逐字段对照 schema 修复后只输出完整 JSON，不要新增字段，"
                "也不要输出 JSON 以外的解释文字。"
            ),
        }
    ]


def repair_card(
    client,
    messages: list[dict],
    schema: type[CardT],
    error: object,
    raw_output: str,
    context: str = "",
) -> CardT:
    """回灌失败输出并重生成卡片；2 次仍失败抛 CardValidationError。

    max_retries=0：传输层的 429/5xx 退避已由 client 负责，这里的两次
    尝试是修复语义上的次数，不能再叠加，否则成本和耗时都不可控。
    """

    label = context or schema.__name__
    last_error: object = error
    last_raw = _raw_text(raw_output)

    for _ in range(_REPAIR_ATTEMPTS):
        try:
            raw = client.chat_json(
                _build_messages(messages, schema, last_error, last_raw),
                schema,
                temperature=0.0,
                max_retries=0,
                timeout=_REPAIR_TIMEOUT,
                thinking=True,
                # GLM-5.3 系列用档位而不是 thinking.enabled；修复保持增强推理。
                reasoning_effort="high",
            )
            if isinstance(raw, schema):
                return raw
            return schema.model_validate(raw)
        except (ValidationError, json.JSONDecodeError) as exc:
            last_error = exc
        except ProviderError as exc:
            last_error = exc
            # 第二次回灌使用本次失败输出，而不是一直沿用最初那份
            if exc.raw_content:
                last_raw = exc.raw_content

    raise CardValidationError(
        f"{label} 输出校验失败（修复专家 {_REPAIR_ATTEMPTS} 次尝试仍失败）："
        f"{last_error}",
        raw_output=last_raw,
    )

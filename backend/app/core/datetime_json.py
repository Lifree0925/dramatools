"""API 层 datetime 序列化：naive 一律按 UTC 输出，aware 保留原时区。

SQLite 的 DateTime 列读回时丢失 tzinfo；不补时区的话前端 new Date()
会按本地时区解析 UTC 时间，导致显示偏移、活跃时长计算错误。

FastAPI >=0.16x 移除了 json_encoders 参数，序列化分三条路径，需全部覆盖：
- 无 response_model 的路由走 Pydantic TypeAdapter(Any) 的 dump_json fast path，
  由 pydantic_core 在 C 层序列化，naive datetime 无时区后缀；
- 声明 response_model 的路由走 Pydantic core schema 的 serialization；
- 直接调用 jsonable_encoder 的场景走 ENCODERS_BY_TYPE 查表。
本模块在 import 时全局注册。
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from typing import Any

import fastapi.encoders as _fastapi_encoders
import fastapi.routing as _fastapi_routing
from fastapi.responses import JSONResponse
from pydantic._internal import _generate_schema as _pydantic_generate_schema
from pydantic_core import core_schema


def isoformat_with_utc(value: datetime) -> str:
    """naive datetime 按 UTC 补时区；UTC 输出统一为 Z 后缀，其余保留原偏移。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return isoformat_with_utc(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


class UtcJSONResponse(JSONResponse):
    """兜底：直接构造 JSONResponse、绕过 jsonable_encoder 的内容同样补时区。"""

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")


def _attach_utc_to_naive(value: Any) -> Any:
    """递归给容器里的 naive datetime 补 UTC 时区（aware 保留原样）。

    dump_json fast path 在 C 层序列化：naive 输出无时区 isoformat，
    aware UTC 输出 Z 后缀，提前补时区即可让 fast path 输出正确格式。
    Pydantic model 实例不递归——其字段由各自的 core schema serialization 处理。
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, dict):
        return {k: _attach_utc_to_naive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_attach_utc_to_naive(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_attach_utc_to_naive(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return type(value)(_attach_utc_to_naive(v) for v in value)
    return value


def _install_global_encoders() -> None:
    # jsonable_encoder 按精确类型查 ENCODERS_BY_TYPE，替换即覆盖该路径
    _fastapi_encoders.ENCODERS_BY_TYPE[datetime] = isoformat_with_utc

    def _datetime_schema_handler(_self: Any, _obj: Any) -> Any:
        return core_schema.datetime_schema(
            serialization=core_schema.plain_serializer_function_ser_schema(
                isoformat_with_utc, when_used="always"
            )
        )

    # Pydantic 类型到 schema 的映射表：替换 datetime 条目让 response_model
    # 路由的序列化同样输出带时区字符串；serialization 不影响输入校验
    handlers = getattr(_pydantic_generate_schema.GenerateSchema, "_handlers", None)
    if handlers is not None and datetime in handlers:
        handlers[datetime] = _datetime_schema_handler
    else:
        # pydantic 内部结构变化时降级，序列化不拖垮服务
        print(
            "backend: pydantic datetime schema handler not found; "
            "response_model time fields may lack timezone marker",
            flush=True,
        )

    _orig_serialize_response = _fastapi_routing.serialize_response

    async def _serialize_response_utc(**kwargs: Any) -> Any:
        # dump_json fast path 与 field.serialize(mode="json") 都会把 naive
        # datetime 编成无时区 isoformat，两条路径统一在序列化前补 UTC
        kwargs["response_content"] = _attach_utc_to_naive(
            kwargs["response_content"]
        )
        return await _orig_serialize_response(**kwargs)

    # routing 模块内按模块全局名调用 serialize_response，替换即全局生效
    _fastapi_routing.serialize_response = _serialize_response_utc


_install_global_encoders()

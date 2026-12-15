"""模型接入层：分层配置解析 + OpenAI 兼容 JSON 客户端。

包级 re-export 走惰性 __getattr__：client 依赖 httpx，启动链上能省则省。
类型检查期（TYPE_CHECKING）静态导入，保持 IDE 与 pyright 的类型可见性。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.llm.client import LLMClient, image_data_url, image_part, normalize_base_url
    from core.llm.errors import ConfigurationError, ProviderError
    from core.llm.resolve import EndpointConfig, resolve_asr, resolve_layer

__all__ = [
    "ConfigurationError",
    "EndpointConfig",
    "LLMClient",
    "ProviderError",
    "image_data_url",
    "image_part",
    "normalize_base_url",
    "resolve_asr",
    "resolve_layer",
]

_LAZY_EXPORTS = {
    "ConfigurationError": ("core.llm.errors", "ConfigurationError"),
    "EndpointConfig": ("core.llm.resolve", "EndpointConfig"),
    "LLMClient": ("core.llm.client", "LLMClient"),
    "ProviderError": ("core.llm.errors", "ProviderError"),
    "image_data_url": ("core.llm.client", "image_data_url"),
    "image_part": ("core.llm.client", "image_part"),
    "normalize_base_url": ("core.llm.client", "normalize_base_url"),
    "resolve_asr": ("core.llm.resolve", "resolve_asr"),
    "resolve_layer": ("core.llm.resolve", "resolve_layer"),
}


def __getattr__(name: str):
    lazy = _LAZY_EXPORTS.get(name)
    if lazy is None:
        # 子模块名（如 core.llm.client）交给 import 系统常规兜底
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(lazy[0]), lazy[1])
    globals()[name] = value
    return value

"""P2 拆解层对模型接入层（app/llm）的统一入口。

并行开发期的占位实现已随 app.llm 就绪移除；保留本薄层让 P2 各模块
不直接依赖 app.llm 的内部结构，接入层演进时改动集中在此处。
"""

from app.llm.client import LLMClient
from app.llm.errors import ConfigurationError, ProviderError
from app.llm.resolve import EndpointConfig, resolve_defaults, resolve_layer

__all__ = [
    "ConfigurationError",
    "EndpointConfig",
    "LLMClient",
    "ProviderError",
    "ping_model",
    "resolve_defaults",
    "resolve_layer",
]


def ping_model(cfg: EndpointConfig, *, timeout: float = 20.0) -> str:
    """设置页「测试连接」的最小探活入口；不重试，避免按钮等待时间不可控。"""
    return LLMClient(cfg).chat_ping(timeout=timeout)

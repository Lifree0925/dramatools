"""从 settings 表单行解析模型端点配置。

settings 表是单行配置（id=1）：默认槽位供 L1–L4 与 ASR 共用，
layer_overrides 中的层名（"L1".."L4"）覆盖默认槽位，ASR 槽位仅在
asr_base_url 有值时才启用。

用量耗尽接替：文本层（L2–L4）覆盖的模型被服务商判定用量耗尽后，
本模块在进程内记录该端点指纹，后续解析直接回落默认槽（主模型），
当前调用本身的接替由 LLMClient 完成。
"""

import hashlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.services import secret_store

logger = logging.getLogger(__name__)

_SETTINGS_ID = 1
TEXT_LAYERS = ("L2", "L3", "L4")


class SettingsLookup(Protocol):
    """resolve_* 只需 get 查 ModelSettings 单行；真实 Session 与任务快照会话都满足。"""

    def get(self, entity: Any, ident: Any) -> Any: ...


@dataclass(frozen=True)
class EndpointConfig:
    base_url: str
    api_key: str
    model_name: str


def _text(value: object) -> str:
    """JSON 列可能存着 None/数字等脏值，统一收敛为字符串，避免上层拼接出错。"""
    return value if isinstance(value, str) else ""


def _fingerprint(cfg: EndpointConfig) -> tuple[str, str, str]:
    """端点的耗尽标记键：Key 只用哈希前缀，密钥本身不进内存集合。"""
    digest = hashlib.sha256(cfg.api_key.encode("utf-8")).hexdigest()[:16]
    return (cfg.base_url, cfg.model_name, digest)


# 用量耗尽的文本模型端点集合；进程内粘性（重启后重新探测一次）。
# 锁保护：API 线程池可能并发读写。
_quota_exhausted: set[tuple[str, str, str]] = set()
_quota_lock = threading.Lock()


def mark_quota_exhausted(cfg: EndpointConfig) -> None:
    with _quota_lock:
        _quota_exhausted.add(_fingerprint(cfg))


def is_quota_exhausted(cfg: EndpointConfig) -> bool:
    with _quota_lock:
        return _fingerprint(cfg) in _quota_exhausted


def _load_row(db: SettingsLookup) -> ModelSettings | None:
    return db.get(ModelSettings, _SETTINGS_ID)


def _defaults(row: ModelSettings | None) -> EndpointConfig:
    # 配置行不存在等同于尚未配置：各字段留空，由调用方抛 ConfigurationError。
    if row is None:
        return EndpointConfig(
            base_url="",
            api_key=secret_store.get_secret("settings/default") or "",
            model_name="",
        )
    return EndpointConfig(
        base_url=_text(row.default_base_url),
        api_key=secret_store.get_secret("settings/default") or "",
        model_name=_text(row.default_model_name),
    )


def _resolve_layer_cfg(
    db: SettingsLookup, layer: str, row: ModelSettings | None, defaults: EndpointConfig
) -> EndpointConfig:
    overrides = row.layer_overrides if row is not None else None
    if isinstance(overrides, dict):
        override = overrides.get(layer)
        if isinstance(override, dict):
            service_id = override.get("service_id")
            if isinstance(service_id, int) and not isinstance(service_id, bool):
                service = db.get(ModelService, service_id)
                if service is not None:
                    # 服务行自身保证三件套完整，不能再与默认槽拼字段
                    return EndpointConfig(
                        base_url=_text(service.base_url),
                        api_key=secret_store.get_secret(f"service/{service_id}") or "",
                        model_name=_text(service.model_name),
                    )
                return defaults
            # settings 表条目只有 has_api_key 标志；快照合成的内存行直接带明文
            key = ""
            if override.get("has_api_key"):
                key = secret_store.get_secret(f"layer/{layer}") or ""
            elif "api_key" in override:
                key = _text(override.get("api_key"))
            return EndpointConfig(
                base_url=_text(override.get("base_url")) or defaults.base_url,
                api_key=key or defaults.api_key,
                model_name=_text(override.get("model_name")) or defaults.model_name,
            )
    return defaults


def resolve_layer(db: SettingsLookup, layer: str) -> EndpointConfig:
    """解析某一层（L1–L4）的端点配置；覆盖项缺失的字段回落默认槽。

    设置页的层覆盖允许只填模型名（同服务商分层升档是最常见场景），
    空字段回落到默认槽位，避免「换了模型名但 Base URL 为空」直接报错。

    文本层覆盖的端点已标记用量耗尽时，直接解析到默认槽（主模型），
    后续层与后续任务不再向耗尽端点发请求。
    """
    row = _load_row(db)
    defaults = _defaults(row)
    cfg = _resolve_layer_cfg(db, layer, row, defaults)
    if (
        layer in TEXT_LAYERS
        and cfg != defaults
        and is_quota_exhausted(cfg)
        and not is_quota_exhausted(defaults)
    ):
        logger.warning(
            "文本模型 %s（%s）用量已耗尽，%s 由主模型 %s 接替",
            cfg.model_name,
            cfg.base_url,
            layer,
            defaults.model_name,
        )
        return defaults
    return cfg


def resolve_defaults(db: SettingsLookup) -> EndpointConfig:
    """解析默认槽（主模型）配置，供用量耗尽后的接替客户端构造。"""
    return _defaults(_load_row(db))


def resolve_asr(db: SettingsLookup) -> EndpointConfig:
    """解析 ASR 端点配置：asr_base_url 有值才使用 ASR 槽位，否则整体回落默认槽位。"""
    row = _load_row(db)
    if row is not None and _text(row.asr_base_url).strip():
        return EndpointConfig(
            base_url=_text(row.asr_base_url),
            api_key=secret_store.get_secret("settings/asr") or "",
            model_name=_text(row.asr_model_name),
        )
    return _defaults(row)

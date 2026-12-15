"""任务级模型配置快照。

任务创建/重试时把 settings 表里的默认模型与分层覆盖整体复制进任务行，执行
期间只读快照。这样用户在任务跑动时改配置不会让同一任务前几层用旧服务商、
后几层用新服务商。快照中的 Key 以机器密钥加密的 token 形式落库，执行期解密一次。
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

from sqlalchemy.orm import Session

from core.llm.resolve import EndpointConfig, resolve_layer
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.services import secret_store

_SETTINGS_ID = 1


def _text(value: object) -> str:
    """JSON 列可能存着 None/数字等脏值，统一收敛为字符串。"""
    return value if isinstance(value, str) else ""


def _expand_overrides(db: Session, overrides: dict) -> dict:
    """把 {service_id} 引用展开成完整三件套，执行期只认快照。

    服务行不存在时删除该层，让任务按默认槽运行；保留引用会让执行期
    再次查库，违背快照隔离。
    """
    expanded: dict = {}
    for key, item in overrides.items():
        if not isinstance(item, dict):
            expanded[key] = copy.deepcopy(item)
            continue
        service_id = item.get("service_id")
        if isinstance(service_id, int) and not isinstance(service_id, bool):
            service = db.get(ModelService, service_id)
            if service is None:
                continue
            expanded[key] = {
                "base_url": _text(service.base_url),
                "api_key": secret_store.encrypt_token(
                    secret_store.get_secret(f"service/{service.id}") or ""
                ),
                "model_name": _text(service.model_name),
            }
            continue
        copied = copy.deepcopy(item)
        # 旧数据可能残留明文 api_key 或 has_api_key 标志；快照统一只存加密 token
        if _text(copied.get("api_key")) or copied.get("has_api_key"):
            copied["api_key"] = secret_store.encrypt_token(
                secret_store.get_secret(f"layer/{key}") or ""
            )
        else:
            copied["api_key"] = ""
        copied.pop("has_api_key", None)
        expanded[key] = copied
    return expanded


def capture_model_snapshot(db: Session, *, auto_review: bool = False) -> dict:
    """读取当前模型配置并返回可 JSON 序列化的快照。"""
    row = db.get(ModelSettings, _SETTINGS_ID)
    overrides = row.layer_overrides if row is not None else None
    raw_overrides = overrides if isinstance(overrides, dict) else {}

    return {
        "base_url": _text(row.default_base_url) if row is not None else "",
        "api_key": secret_store.encrypt_token(
            secret_store.get_secret("settings/default") or ""
        ),
        "model_name": _text(row.default_model_name) if row is not None else "",
        "layer_overrides": _expand_overrides(db, raw_overrides),
        # 锚点确认开关属于任务执行语义，和模型配置一样按任务创建时固化，
        # 避免跑到一半改设置导致同一任务前后集行为不一致。
        "anchor_review": bool(getattr(row, "anchor_review", False))
        if row is not None
        else False,
        # 审核方式同样在创建时固化：任务跑到审核阶段前用户改不了，也必须可追溯
        "auto_review": bool(auto_review),
    }


def endpoint_from_snapshot(snapshot: dict | None, layer: str) -> EndpointConfig:
    """按层从快照构造端点配置；层覆盖优先，且不回落默认槽位。

    覆盖项只填部分字段时保持为空，与 resolve_layer 的语义一致：跨服务商
    拼接 Base URL/Key 会导致难以排查的鉴权失败。
    """
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    overrides = snapshot.get("layer_overrides")
    if isinstance(overrides, dict):
        override = overrides.get(layer)
        if isinstance(override, dict):
            return EndpointConfig(
                base_url=_text(override.get("base_url")),
                api_key=secret_store.decrypt_token(_text(override.get("api_key"))),
                model_name=_text(override.get("model_name")),
            )
    return EndpointConfig(
        base_url=_text(snapshot.get("base_url")),
        api_key=secret_store.decrypt_token(_text(snapshot.get("api_key"))),
        model_name=_text(snapshot.get("model_name")),
    )


class SnapshotSettingsSession:
    """只读伪 Session，仅实现 P2 的 resolve_layer 所需的 get()。

    analyze_video 内部固定调用 resolve_layer(db, layer)，而 P2 不允许改动。
    这里给它一个由快照合成的 settings 行：P2 照常解析出 EndpointConfig，
    但读不到真实 settings 表，任务执行因此被快照隔离。
    """

    def __init__(self, snapshot: dict | None) -> None:
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        overrides = snapshot.get("layer_overrides")
        layer_overrides = copy.deepcopy(overrides if isinstance(overrides, dict) else {})
        # 合成行解密一次成明文，resolve_layer 的 "api_key" 分支可直接使用
        for item in layer_overrides.values():
            if isinstance(item, dict) and "api_key" in item:
                item["api_key"] = secret_store.decrypt_token(_text(item.get("api_key")))
        self._row = SimpleNamespace(
            default_base_url=_text(snapshot.get("base_url")),
            default_api_key=secret_store.decrypt_token(_text(snapshot.get("api_key"))),
            default_model_name=_text(snapshot.get("model_name")),
            # 快照只固化模型配置；ASR 槽位不在任务执行期使用
            asr_base_url="",
            asr_api_key="",
            asr_model_name="",
            layer_overrides=layer_overrides,
            # analyze 通过 db.get(ModelSettings, 1) 读取开关，快照必须带同名字段
            anchor_review=bool(snapshot.get("anchor_review", False)),
        )

    def get(self, entity, ident=None, **_kwargs):
        if entity is ModelSettings and ident in (None, _SETTINGS_ID):
            return self._row
        return None


MODEL_LAYERS = ("L1", "L2", "L3", "L4")


def resolve_snapshot_models(snapshot: dict | None) -> dict[str, str]:
    """按任务快照解析各层实际模型名，供项目落库追溯。

    必须读快照而不是当前 settings：任务执行期只认创建时配置，事后改设置
    不能改变「这份产物是谁拆的」。
    """
    session = SnapshotSettingsSession(snapshot)
    return {
        layer: resolve_layer(session, layer).model_name for layer in MODEL_LAYERS
    }

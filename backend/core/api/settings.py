"""模型配置读写接口。

GET 永不返回 API Key 明文，只返回 has_api_key；PUT 中 Key 留空表示沿用旧值。
"""

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.analyze.pipeline.p2_analyze.provider import (
    ConfigurationError,
    EndpointConfig,
    ProviderError,
    ping_model,
)
from apps.analyze.services.library_labels import load_library_labels, save_library_label
from core.config import bootstrap_dir, settings
from core.database import get_db
from core.llm.errors import provider_error_message
from core.llm.resolve import resolve_layer
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.schemas.settings import (
    AssistModelIn,
    EndpointIn,
    EndpointOut,
    ModelSettingsIn,
    ModelSettingsOut,
    ModelTestOut,
)
from core.services import secret_store
from core.storage import schedule_storage, storage_state

router = APIRouter(prefix="/api/settings", tags=["settings"])

SETTINGS_ID = 1
TEXT_MODEL_LAYERS = ("L2", "L3", "L4")
# 辅助模型槽统一调度拆解 L2–L4 与翻译审核员
ASSIST_LAYER_KEYS = ("L2", "L3", "L4", "translation_review")


def _get_or_create(db: Session) -> ModelSettings:
    row = db.get(ModelSettings, SETTINGS_ID)
    if row is None:
        row = ModelSettings(id=SETTINGS_ID)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _load_layers(raw: dict | None) -> dict[str, dict]:
    return raw if isinstance(raw, dict) else {}


def _merge_layers(existing: dict[str, dict], incoming: dict[str, EndpointIn]) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    for raw_key, endpoint in incoming.items():
        key = raw_key.strip()
        if not key:
            continue
        previous = existing.get(key)
        previous = previous if isinstance(previous, dict) else {}
        if endpoint.service_id is not None:
            # 只存引用，避免服务行与三件套副本双源漂移
            merged[key] = {"service_id": endpoint.service_id}
            continue
        same_endpoint = (
            endpoint.base_url.strip() == str(previous.get("base_url") or "").strip()
        )
        carried = bool(previous.get("has_api_key")) if same_endpoint else False
        # Key 留空且地址未变 → 沿用旧凭证；地址变了旧 Key 属于另一服务商必须弃用
        incoming_key = (endpoint.api_key or "").strip()
        if incoming_key:
            secret_store.set_secret(f"layer/{key}", incoming_key)
        elif not carried:
            secret_store.delete_secret(f"layer/{key}")
        item: dict[str, str | bool] = {
            "base_url": endpoint.base_url.strip(),
            "model_name": endpoint.model_name.strip(),
        }
        if incoming_key or carried:
            item["has_api_key"] = True
        merged[key] = item
    return merged


def _text_layer_signature(layers: dict) -> tuple:
    """文本模型三层的可比指纹；Base URL/模型/服务引用/Key 有无变化都算变更。"""
    signature: list[tuple | None] = []
    for key in TEXT_MODEL_LAYERS:
        item = layers.get(key) if isinstance(layers.get(key), dict) else None
        if item is None:
            signature.append(None)
            continue
        signature.append(
            (
                str(item.get("base_url") or "").strip().rstrip("/"),
                str(item.get("model_name") or "").strip(),
                item.get("service_id"),
                bool(item.get("has_api_key")),
            )
        )
    return tuple(signature)


def _text_key_supplied(overrides: dict[str, EndpointIn]) -> bool:
    """主表单提交了新的文本模型 Key：未探活就换了凭证，验证状态必须失效。"""
    return any(
        (overrides[key].api_key or "").strip()
        for key in TEXT_MODEL_LAYERS
        if key in overrides
    )


def _collect_model_options(
    row: ModelSettings, payload: ModelSettingsIn
) -> dict[str, list[str]]:
    """把本次保存的端点模型名按 base_url 归组；显式传入的分组整体覆盖（可删除）。"""
    options = row.model_options if isinstance(row.model_options, dict) else {}
    collected: dict[str, list[str]] = {
        str(key): [str(name) for name in value]
        for key, value in options.items()
        if isinstance(value, list)
    }

    # 前端只提交被编辑的分组；空列表表示整组删除
    for raw_key, names in (payload.model_options or {}).items():
        key = str(raw_key).strip().rstrip("/")
        if not key or not isinstance(names, list):
            continue
        cleaned = [str(name).strip() for name in names if str(name).strip()]
        if cleaned:
            collected[key] = list(dict.fromkeys(cleaned))
        else:
            collected.pop(key, None)

    def remember(base_url: str, model_name: str) -> None:
        # 正在使用的模型始终保留，避免删除后下拉缺失当前项
        key = base_url.strip().rstrip("/")
        name = model_name.strip()
        if not key or not name:
            return
        names = collected.setdefault(key, [])
        if name not in names:
            names.append(name)

    remember(payload.default_model.base_url, payload.default_model.model_name)
    remember(payload.asr.base_url, payload.asr.model_name)
    for endpoint in payload.layer_overrides.values():
        # 服务库引用不归集，模型名由服务库行管理
        if endpoint.service_id is not None:
            continue
        remember(endpoint.base_url, endpoint.model_name)
    return collected


def _endpoint_out(
    base_url: str,
    model_name: str,
    has_api_key: bool,
    service_id: int | None = None,
) -> EndpointOut:
    return EndpointOut(
        base_url=base_url or "",
        model_name=model_name or "",
        has_api_key=has_api_key,
        service_id=service_id,
    )


def _layer_out(db: Session, item: dict) -> EndpointOut:
    service_id = item.get("service_id")
    if isinstance(service_id, int) and not isinstance(service_id, bool):
        service = db.get(ModelService, service_id)
        if service is not None:
            return _endpoint_out(
                service.base_url,
                service.model_name,
                bool(secret_store.get_secret(f"service/{service.id}")),
                service.id,
            )
        # 服务已删：运行时同样回落默认槽，这里也回显为空
        return _endpoint_out("", "", False)
    return _endpoint_out(
        str(item.get("base_url") or ""),
        str(item.get("model_name") or ""),
        bool(item.get("has_api_key")),
    )


def _to_out(db: Session, row: ModelSettings) -> ModelSettingsOut:
    layers = {
        key: _layer_out(db, item)
        for key, item in _load_layers(row.layer_overrides).items()
        if isinstance(item, dict)
    }
    options = row.model_options if isinstance(row.model_options, dict) else {}
    return ModelSettingsOut(
        default_model=_endpoint_out(
            row.default_base_url,
            row.default_model_name,
            bool(secret_store.get_secret("settings/default")),
        ),
        asr=_endpoint_out(
            row.asr_base_url,
            row.asr_model_name,
            bool(secret_store.get_secret("settings/asr")),
        ),
        layer_overrides=layers,
        anchor_review=bool(row.anchor_review),
        model_options={
            str(key): [str(name) for name in value]
            for key, value in options.items()
            if isinstance(value, list)
        },
        text_model_verified=bool(row.text_model_verified),
        text_model_last_error=row.text_model_last_error,
        updated_at=row.updated_at,
    )


@router.get("/model", response_model=ModelSettingsOut)
def get_model_settings(db: Session = Depends(get_db)) -> ModelSettingsOut:
    return _to_out(db, _get_or_create(db))


@router.put("/model", response_model=ModelSettingsOut)
def put_model_settings(
    payload: ModelSettingsIn, db: Session = Depends(get_db)
) -> ModelSettingsOut:
    row = _get_or_create(db)
    existing_layers = _load_layers(row.layer_overrides)

    # 有默认服务时主槽位由服务库唯一驱动：设置页保存 ASR/层覆盖时回传的
    # 默认模型可能是旧草稿，直接写入会把刚同步的主槽位覆盖回去。
    has_default_service = (
        db.scalar(
            select(ModelService.id).where(ModelService.is_default.is_(True)).limit(1)
        )
        is not None
    )
    if not has_default_service:
        row.default_base_url = payload.default_model.base_url.strip()
        row.default_model_name = payload.default_model.model_name.strip()
        if payload.default_model.api_key:
            secret_store.set_secret("settings/default", payload.default_model.api_key)

    row.asr_base_url = payload.asr.base_url.strip()
    row.asr_model_name = payload.asr.model_name.strip()
    if payload.asr.api_key:
        secret_store.set_secret("settings/asr", payload.asr.api_key)

    merged_layers = _merge_layers(existing_layers, payload.layer_overrides)
    # 主表单也能改文本模型；未走「保存并测试」时验证状态必须失效。
    if (
        _text_layer_signature(existing_layers) != _text_layer_signature(merged_layers)
        or _text_key_supplied(payload.layer_overrides)
    ):
        row.text_model_verified = False
        row.text_model_last_error = None
    row.layer_overrides = merged_layers
    row.anchor_review = bool(payload.anchor_review)

    # 保存时把各端点的模型名归入对应 base_url 组，形成「同 Key 可切换」的模型名列表；
    # 引用服务库的层覆盖由服务库管理，不在此归集。
    row.model_options = _collect_model_options(row, payload)

    db.commit()
    db.refresh(row)
    return _to_out(db, row)


@router.post("/model/test", response_model=ModelTestOut)
def test_model_settings(
    payload: ModelSettingsIn, db: Session = Depends(get_db)
) -> ModelTestOut:
    """用表单草稿做一次最小探活；不写库，Key 只用于本次请求头。"""
    endpoint = payload.default_model
    base_url = endpoint.base_url.strip()
    model_name = endpoint.model_name.strip()
    api_key = (endpoint.api_key or "").strip()

    if not base_url:
        return ModelTestOut(ok=False, error="请填写 Base URL")
    if not model_name:
        return ModelTestOut(ok=False, error="请填写模型名")
    if not api_key:
        api_key = secret_store.get_secret("settings/default") or ""
        if not api_key:
            return ModelTestOut(ok=False, error="未配置 API Key")

    started = time.perf_counter()
    try:
        model = ping_model(
            EndpointConfig(
                base_url=base_url, api_key=api_key, model_name=model_name
            ),
            timeout=20.0,
        )
    except ConfigurationError as exc:
        return ModelTestOut(ok=False, error=str(exc))
    except ProviderError as exc:
        return ModelTestOut(ok=False, error=provider_error_message(exc))

    latency_ms = int((time.perf_counter() - started) * 1000)
    return ModelTestOut(ok=True, latency_ms=latency_ms, model=model, error=None)


class TextModelIn(BaseModel):
    """文本模型三件套；Key 留空表示沿用已保存的层 Key 或主模型 Key。"""

    base_url: str = ""
    api_key: str = ""
    model_name: str = ""


def _text_layers_ready(layers: dict) -> bool:
    return all(isinstance(layers.get(key), dict) for key in TEXT_MODEL_LAYERS)


@router.post("/text-model/test", response_model=ModelTestOut)
def test_text_model(db: Session = Depends(get_db)) -> ModelTestOut:
    """测试已保存的文本模型；沿用主模型时没有可测端点。"""
    row = _get_or_create(db)
    layers = _load_layers(row.layer_overrides)
    if not _text_layers_ready(layers):
        return ModelTestOut(ok=False, error="尚未配置文本模型")

    cfg = resolve_layer(db, "L2")
    started = time.perf_counter()
    try:
        model = ping_model(cfg, timeout=20.0)
    except ConfigurationError as exc:
        row.text_model_verified = False
        row.text_model_last_error = str(exc)
        db.commit()
        return ModelTestOut(ok=False, error=str(exc))
    except ProviderError as exc:
        message = provider_error_message(exc)
        row.text_model_verified = False
        row.text_model_last_error = message
        db.commit()
        return ModelTestOut(ok=False, error=message)

    row.text_model_verified = True
    row.text_model_last_error = None
    db.commit()
    latency_ms = int((time.perf_counter() - started) * 1000)
    return ModelTestOut(ok=True, latency_ms=latency_ms, model=model, error=None)


@router.put("/text-model", response_model=ModelTestOut)
def put_text_model(payload: TextModelIn, db: Session = Depends(get_db)) -> ModelTestOut:
    """保存并测试文本模型；只有探活通过才落库，行为与主模型服务一致。"""
    row = _get_or_create(db)
    base_url = payload.base_url.strip()
    model_name = payload.model_name.strip()
    if not base_url:
        return ModelTestOut(ok=False, error="请填写 Base URL")
    if not model_name:
        return ModelTestOut(ok=False, error="请填写模型名")

    # JSON 列需换新对象，原地改字典 SQLAlchemy 不会判定为脏数据。
    layers = dict(_load_layers(row.layer_overrides))
    l2 = layers.get("L2")
    previous = l2 if isinstance(l2, dict) else {}
    same_endpoint = (
        base_url.rstrip("/")
        == str(previous.get("base_url") or "").strip().rstrip("/")
    )
    incoming_key = (payload.api_key or "").strip()
    layer_key = ""
    if incoming_key:
        layer_key = incoming_key
    elif same_endpoint and previous.get("has_api_key"):
        layer_key = secret_store.get_secret("layer/L2") or ""

    # 与运行时一致：层 Key 留空时借用主模型 Key，网关/聚合服务可共用凭证。
    probe_key = layer_key or (secret_store.get_secret("settings/default") or "")
    started = time.perf_counter()
    try:
        model = ping_model(
            EndpointConfig(
                base_url=base_url, api_key=probe_key, model_name=model_name
            ),
            timeout=20.0,
        )
    except ConfigurationError as exc:
        return ModelTestOut(ok=False, error=str(exc))
    except ProviderError as exc:
        return ModelTestOut(ok=False, error=provider_error_message(exc))

    if incoming_key:
        for key in TEXT_MODEL_LAYERS:
            secret_store.set_secret(f"layer/{key}", incoming_key)
    elif layer_key:
        # 沿用旧 Key 必须三层同步写：历史数据里各层可能存着不同服务商的 Key
        for key in TEXT_MODEL_LAYERS:
            secret_store.set_secret(f"layer/{key}", layer_key)
    else:
        # 端点变了又没有新 Key：旧层 Key 不能带到新服务商。
        for key in TEXT_MODEL_LAYERS:
            secret_store.delete_secret(f"layer/{key}")

    item: dict[str, str | bool] = {"base_url": base_url, "model_name": model_name}
    if layer_key:
        item["has_api_key"] = True
    for key in TEXT_MODEL_LAYERS:
        layers[key] = dict(item)
    row.layer_overrides = layers

    options = (
        dict(row.model_options) if isinstance(row.model_options, dict) else {}
    )
    group = base_url.rstrip("/")
    names = [str(name) for name in options.get(group, []) if str(name).strip()]
    if model_name not in names:
        names.append(model_name)
    options[group] = names
    row.model_options = options
    row.text_model_verified = True
    row.text_model_last_error = None
    db.commit()

    latency_ms = int((time.perf_counter() - started) * 1000)
    return ModelTestOut(ok=True, latency_ms=latency_ms, model=model, error=None)


@router.delete("/text-model", status_code=204)
def delete_text_model(db: Session = Depends(get_db)) -> None:
    """删除文本模型并清掉层 Key；辅助槽四层回到沿用主模型。"""
    row = _get_or_create(db)
    layers = dict(_load_layers(row.layer_overrides))
    for key in ASSIST_LAYER_KEYS:
        layers.pop(key, None)
        secret_store.delete_secret(f"layer/{key}")
    row.layer_overrides = layers
    row.text_model_verified = False
    row.text_model_last_error = None
    db.commit()


@router.put("/assist-model", response_model=ModelSettingsOut)
def put_assist_model(
    payload: AssistModelIn, db: Session = Depends(get_db)
) -> ModelSettingsOut:
    """辅助模型槽：L2–L4 与翻译审核员只存服务引用；None 恢复沿用主模型。"""
    row = _get_or_create(db)
    layers = dict(_load_layers(row.layer_overrides))
    if payload.service_id is None:
        for key in ASSIST_LAYER_KEYS:
            layers.pop(key, None)
            secret_store.delete_secret(f"layer/{key}")
    else:
        service = db.get(ModelService, payload.service_id)
        if service is None:
            raise HTTPException(status_code=404, detail="模型服务不存在")
        for key in ASSIST_LAYER_KEYS:
            layers[key] = {"service_id": service.id}
    row.layer_overrides = layers
    row.text_model_verified = False
    row.text_model_last_error = None
    db.commit()
    db.refresh(row)
    return _to_out(db, row)


class ModelOptionsIn(BaseModel):
    base_url: str
    names: list[str]


@router.put("/model-options")
def put_model_options(payload: ModelOptionsIn, db: Session = Depends(get_db)) -> dict:
    """覆盖某一 base_url 的模型名分组；空列表删除整组（模型下拉框的删除入口）。"""
    row = _get_or_create(db)
    options = row.model_options if isinstance(row.model_options, dict) else {}
    key = payload.base_url.strip().rstrip("/")
    if not key:
        raise HTTPException(status_code=422, detail="Base URL 不能为空")
    cleaned = list(
        dict.fromkeys(str(name).strip() for name in payload.names if str(name).strip())
    )
    if cleaned:
        options[key] = cleaned
    else:
        options.pop(key, None)
    row.model_options = options
    db.commit()
    return {
        "model_options": {
            str(group): [str(name) for name in names]
            for group, names in options.items()
            if isinstance(names, list)
        }
    }


class StorageLocationIn(BaseModel):
    path: str


@router.get("/storage")
def get_storage_location() -> dict:
    return storage_state(bootstrap_dir)


@router.put("/storage")
def put_storage_location(payload: StorageLocationIn) -> dict:
    try:
        return schedule_storage(bootstrap_dir, settings.data_dir, payload.path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class LibraryLabelIn(BaseModel):
    key: str
    title: str


@router.get("/library-labels")
def get_library_labels() -> dict[str, str]:
    return load_library_labels()


@router.put("/library-labels")
def put_library_label(payload: LibraryLabelIn) -> dict[str, str]:
    try:
        return save_library_label(payload.key, payload.title)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

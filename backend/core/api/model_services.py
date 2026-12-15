"""模型服务库接口：保存多个端点、测试连通性、切换默认与删除。

新增/更新都会先做一次最小探活；API Key 只写不读，且绝不进日志。
默认服务的三件套同步到 settings 默认槽位，旧解析链无需感知本表。
"""

import time

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.database import get_db
from core.llm.errors import ConfigurationError, ProviderError, provider_error_message
from core.llm.resolve import EndpointConfig
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.schemas.model_services import (
    FetchModelsIn,
    FetchModelsOut,
    ModelServiceCreateIn,
    ModelServiceCreateOut,
    ModelServiceDefaultOut,
    ModelServiceOut,
    ModelServiceTestOut,
    ModelServiceUpdateIn,
    ModelServiceUpdateOut,
)
from core.services import secret_store

router = APIRouter(prefix="/api/model-services", tags=["model-services"])

SETTINGS_ID = 1


def _normalize_service_type(raw: str | None) -> str:
    """服务类型只允许视觉/文本两档；历史预设值统一归入文本。"""
    stripped = (raw or "").strip()
    return stripped if stripped in ("vision", "text") else "text"


def _service_out(service: ModelService) -> ModelServiceOut:
    return ModelServiceOut(
        id=service.id,
        display_name=service.display_name or "",
        service_type=service.service_type or "text",
        base_url=service.base_url or "",
        model_name=service.model_name or "",
        has_api_key=bool(secret_store.get_secret(f"service/{service.id}")),
        is_default=bool(service.is_default),
        is_verified=bool(service.is_verified),
        last_test_error=service.last_test_error,
        created_at=service.created_at,
    )


def _get_or_create_settings(db: Session) -> ModelSettings:
    row = db.get(ModelSettings, SETTINGS_ID)
    if row is None:
        row = ModelSettings(id=SETTINGS_ID)
        db.add(row)
    return row


def _sync_settings_default(db: Session, service: ModelService) -> None:
    row = _get_or_create_settings(db)
    row.default_base_url = service.base_url
    secret_store.set_secret(
        "settings/default", secret_store.get_secret(f"service/{service.id}") or ""
    )
    row.default_model_name = service.model_name


def _apply_default(db: Session, service: ModelService) -> None:
    db.execute(
        update(ModelService)
        .where(ModelService.id != service.id)
        .values(is_default=False)
    )
    service.is_default = True
    _sync_settings_default(db, service)


def _probe(
    base_url: str, api_key: str, model_name: str, *, timeout: float = 20.0
) -> ModelServiceTestOut:
    started = time.perf_counter()
    try:
        # 模型客户端链含 httpx，只在探测/调用路径导入
        from core.llm.client import LLMClient

        model = LLMClient(
            EndpointConfig(
                base_url=base_url, api_key=api_key, model_name=model_name
            )
        ).chat_ping(timeout=timeout)
    except ConfigurationError as exc:
        return ModelServiceTestOut(ok=False, error=str(exc))
    except ProviderError as exc:
        return ModelServiceTestOut(ok=False, error=provider_error_message(exc))

    return ModelServiceTestOut(
        ok=True,
        latency_ms=int((time.perf_counter() - started) * 1000),
        model=model,
    )


def _resolve_fetch_key(payload: FetchModelsIn, db: Session) -> str:
    """按优先级挑一个 Key；只用于本次请求头，不落库也不回显。"""
    from core.llm.client import normalize_base_url

    explicit = (payload.api_key or "").strip()
    if explicit:
        return explicit

    if payload.service_id is not None:
        service = db.get(ModelService, payload.service_id)
        if service is not None:
            service_key = secret_store.get_secret(f"service/{service.id}")
            if service_key:
                return service_key.strip()

    # 设置页可能只改模型名、Key 留空：地址一致时沿用同槽位已保存的 Key
    target = normalize_base_url(payload.base_url)
    row = db.get(ModelSettings, SETTINGS_ID)
    if row is not None:
        default_matches = normalize_base_url(
            row.default_base_url or ""
        ) == target
        default_key = secret_store.get_secret("settings/default")
        if default_matches and default_key:
            return default_key.strip()
        asr_matches = normalize_base_url(row.asr_base_url or "") == target
        asr_key = secret_store.get_secret("settings/asr")
        if asr_matches and asr_key:
            return asr_key.strip()
        # 层覆盖可能单独配置了同一服务的 Key（默认/ASR 槽位留空），
        # 地址一致时借用它，否则拉模型列表会被上游当成未授权。
        overrides = row.layer_overrides if isinstance(row.layer_overrides, dict) else {}
        for layer_key, item in overrides.items():
            if not isinstance(item, dict):
                continue
            layer_base_url = item.get("base_url")
            if (
                isinstance(layer_base_url, str)
                and item.get("has_api_key")
                and normalize_base_url(layer_base_url) == target
            ):
                layer_api_key = secret_store.get_secret(f"layer/{layer_key}")
                if layer_api_key:
                    return layer_api_key.strip()

    # 文本模型 Key 留空沿用主模型：地址不同（如网关/聚合服务）也借用主模型 Key
    default_service = db.scalar(
        select(ModelService)
        .where(ModelService.is_default.is_(True))
        .limit(1)
    )
    if default_service is not None:
        default_service_key = secret_store.get_secret(
            f"service/{default_service.id}"
        )
        if default_service_key:
            return default_service_key.strip()
    return (secret_store.get_secret("settings/default") or "").strip()


def _parse_model_ids(data: object) -> list[str] | None:
    """兼容 OpenAI 与 Ollama 的模型列表结构；无法识别时返回 None。"""
    if not isinstance(data, dict):
        return None

    ids: list[str] = []
    recognized = False
    for key in ("data", "models"):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        recognized = True
        for item in items:
            if isinstance(item, str):
                name = item
            elif isinstance(item, dict):
                # OpenAI 用 id，Ollama 用 name；同一响应里两种都可能出现
                name = item.get("id") or item.get("name")
            else:
                continue
            if isinstance(name, str) and name.strip():
                ids.append(name.strip())
    if not recognized:
        return None
    return sorted(set(ids))


@router.post("/fetch-models", response_model=FetchModelsOut)
def fetch_models(
    payload: FetchModelsIn, db: Session = Depends(get_db)
) -> FetchModelsOut:
    import httpx

    from core.llm.client import normalize_base_url

    base_url = normalize_base_url(payload.base_url)
    if not base_url:
        return FetchModelsOut(ok=False, error="请填写 Base URL")

    api_key = _resolve_fetch_key(payload, db)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None

    try:
        # 拉模型列表是设置页的即时操作，跟随系统代理符合用户网络环境预期
        with httpx.Client(timeout=15.0) as client:
            response = client.get(f"{base_url}/models", headers=headers)
    except httpx.TimeoutException:
        return FetchModelsOut(ok=False, error="获取模型列表超时，请检查网络")
    except (httpx.RequestError, httpx.InvalidURL):
        return FetchModelsOut(
            ok=False, error="无法连接模型服务，请检查 Base URL 与网络"
        )

    if not 200 <= response.status_code < 300:
        return FetchModelsOut(
            ok=False, error=f"模型服务返回 HTTP {response.status_code}"
        )

    try:
        data = response.json()
    except ValueError:
        return FetchModelsOut(ok=False, error="模型服务返回的不是 JSON 响应")

    models = _parse_model_ids(data)
    if models is None:
        return FetchModelsOut(ok=False, error="无法从响应中识别模型列表")
    return FetchModelsOut(ok=True, models=models)


@router.get("", response_model=list[ModelServiceOut])
def list_model_services(db: Session = Depends(get_db)) -> list[ModelServiceOut]:
    rows = db.scalars(
        select(ModelService).order_by(
            ModelService.is_default.desc(),
            ModelService.created_at,
            ModelService.id,
        )
    ).all()
    return [_service_out(service) for service in rows]


@router.post("", response_model=ModelServiceCreateOut)
def create_model_service(
    payload: ModelServiceCreateIn, db: Session = Depends(get_db)
) -> ModelServiceCreateOut:
    base_url = payload.base_url.strip()
    model_name = payload.model_name.strip()
    api_key = payload.api_key.strip()

    if not base_url:
        return ModelServiceCreateOut(ok=False, error="请填写 Base URL")
    if not model_name:
        return ModelServiceCreateOut(ok=False, error="请填写模型名")
    if not api_key:
        return ModelServiceCreateOut(ok=False, error="请填写 API Key")

    probe = _probe(base_url, api_key, model_name)
    if not probe.ok:
        # 测试不通过不落库，避免服务列表堆满不可用端点
        return ModelServiceCreateOut(ok=False, error=probe.error or "连接失败")

    has_default = (
        db.scalar(
            select(ModelService.id).where(ModelService.is_default.is_(True)).limit(1)
        )
        is not None
    )
    service = ModelService(
        display_name=payload.display_name.strip(),
        service_type=_normalize_service_type(payload.service_type),
        base_url=base_url,
        model_name=model_name,
        is_verified=True,
        last_test_error=None,
    )
    db.add(service)
    db.flush()
    secret_store.set_secret(f"service/{service.id}", api_key)
    if payload.set_default or not has_default:
        _apply_default(db, service)

    db.commit()
    db.refresh(service)
    return ModelServiceCreateOut(ok=True, service=_service_out(service))


@router.put("/{service_id}", response_model=ModelServiceUpdateOut)
def update_model_service(
    service_id: int,
    payload: ModelServiceUpdateIn,
    db: Session = Depends(get_db),
) -> ModelServiceUpdateOut:
    service = db.get(ModelService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="模型服务不存在")

    base_url = payload.base_url.strip()
    model_name = payload.model_name.strip()
    if not base_url:
        raise HTTPException(status_code=400, detail="请填写 Base URL")
    if not model_name:
        raise HTTPException(status_code=400, detail="请填写模型名")

    service.base_url = base_url
    service.model_name = model_name
    if payload.display_name is not None:
        service.display_name = payload.display_name.strip()
    if payload.service_type:
        service.service_type = _normalize_service_type(payload.service_type)
    if payload.api_key:
        secret_store.set_secret(f"service/{service.id}", payload.api_key)
    if service.is_default:
        _sync_settings_default(db, service)

    # 更新后重新验证；地址/模型名变了，旧验证状态不再可信
    probe = _probe(
        service.base_url,
        secret_store.get_secret(f"service/{service.id}") or "",
        service.model_name,
    )
    service.is_verified = probe.ok
    service.last_test_error = None if probe.ok else (probe.error or "连接失败")

    db.commit()
    db.refresh(service)
    return ModelServiceUpdateOut(
        ok=True,
        verified=bool(service.is_verified),
        error=service.last_test_error,
    )


@router.post("/{service_id}/test", response_model=ModelServiceTestOut)
def test_model_service(
    service_id: int, db: Session = Depends(get_db)
) -> ModelServiceTestOut:
    service = db.get(ModelService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="模型服务不存在")

    probe = _probe(
        service.base_url,
        secret_store.get_secret(f"service/{service.id}") or "",
        service.model_name,
    )
    service.is_verified = probe.ok
    service.last_test_error = None if probe.ok else (probe.error or "连接失败")
    db.commit()
    return probe


@router.post("/{service_id}/default", response_model=ModelServiceDefaultOut)
def set_default_model_service(
    service_id: int, db: Session = Depends(get_db)
) -> ModelServiceDefaultOut:
    service = db.get(ModelService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="模型服务不存在")

    _apply_default(db, service)
    db.commit()
    db.refresh(service)
    return ModelServiceDefaultOut(ok=True, service=_service_out(service))


@router.delete("/{service_id}", status_code=204)
def delete_model_service(service_id: int, db: Session = Depends(get_db)) -> None:
    service = db.get(ModelService, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="模型服务不存在")

    if service.is_default:
        # 默认服务也允许删除：有备用服务时默认转移，没有则清空默认槽回到未配置
        successor = db.scalars(
            select(ModelService)
            .where(ModelService.id != service.id)
            .order_by(ModelService.id)
            .limit(1)
        ).first()
        if successor is not None:
            _apply_default(db, successor)
        else:
            db.execute(
                update(ModelService).values(is_default=False)
            )
            row = db.get(ModelSettings, SETTINGS_ID)
            if row is not None:
                row.default_base_url = ""
                row.default_api_key = ""
                row.default_model_name = ""
                secret_store.delete_secret("settings/default")

    row = db.get(ModelSettings, SETTINGS_ID)
    overrides = row.layer_overrides if row is not None else None
    if isinstance(overrides, dict):
        # overrides 来自 row，此处 row 必不为 None（否则 overrides 恒为 None）
        if row is None:
            raise HTTPException(status_code=404, detail="模型设置不存在")
        # 引用该服务的层清空覆盖，回落默认槽；其余层原样保留
        row.layer_overrides = {
            key: item
            for key, item in overrides.items()
            if not (isinstance(item, dict) and item.get("service_id") == service_id)
        }

    secret_store.delete_secret(f"service/{service_id}")
    db.delete(service)
    db.commit()

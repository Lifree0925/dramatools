"""模型服务库接口：保存多个端点、测试连通性、切换默认与删除。

新增/更新都会先做一次最小探活；API Key 只写不读，且绝不进日志。
默认服务的三件套同步到 settings 默认槽位，旧解析链无需感知本表。
"""

import time

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.llm.client import LLMClient
from app.llm.errors import ConfigurationError, ProviderError, provider_error_message
from app.llm.resolve import EndpointConfig
from app.models.model_service import ModelService
from app.models.settings import ModelSettings
from app.schemas.model_services import (
    ModelServiceCreateIn,
    ModelServiceCreateOut,
    ModelServiceDefaultOut,
    ModelServiceOut,
    ModelServiceTestOut,
    ModelServiceUpdateIn,
    ModelServiceUpdateOut,
)

router = APIRouter(prefix="/api/model-services", tags=["model-services"])

SETTINGS_ID = 1


def _service_out(service: ModelService) -> ModelServiceOut:
    return ModelServiceOut(
        id=service.id,
        base_url=service.base_url or "",
        model_name=service.model_name or "",
        has_api_key=bool(service.api_key),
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
    row.default_api_key = service.api_key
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
        base_url=base_url,
        api_key=api_key,
        model_name=model_name,
        is_verified=True,
        last_test_error=None,
    )
    db.add(service)
    db.flush()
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
    if payload.api_key:
        service.api_key = payload.api_key
    if service.is_default:
        _sync_settings_default(db, service)

    # 更新后重新验证；地址/模型名变了，旧验证状态不再可信
    probe = _probe(service.base_url, service.api_key, service.model_name)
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

    probe = _probe(service.base_url, service.api_key, service.model_name)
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

    row = db.get(ModelSettings, SETTINGS_ID)
    overrides = row.layer_overrides if row is not None else None
    if isinstance(overrides, dict):
        # 引用该服务的层清空覆盖，回落默认槽；其余层原样保留
        row.layer_overrides = {
            key: item
            for key, item in overrides.items()
            if not (isinstance(item, dict) and item.get("service_id") == service_id)
        }

    db.delete(service)
    db.commit()

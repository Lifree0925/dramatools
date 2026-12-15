"""模型服务库 API 模型；api_key 只进不出。"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ModelServiceCreateIn(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    display_name: str = ""
    service_type: str = "text"
    base_url: str = ""
    api_key: str = ""
    model_name: str = ""
    set_default: bool = False


class ModelServiceUpdateIn(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    display_name: str | None = None
    service_type: str | None = None
    base_url: str = ""
    # 留空沿用旧 Key
    api_key: str | None = None
    model_name: str = ""


class ModelServiceOut(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    id: int
    display_name: str
    service_type: str
    base_url: str
    model_name: str
    has_api_key: bool
    is_default: bool
    is_verified: bool
    last_test_error: str | None = None
    created_at: datetime


class ModelServiceCreateOut(BaseModel):
    ok: bool
    service: ModelServiceOut | None = None
    error: str | None = None


class ModelServiceUpdateOut(BaseModel):
    ok: bool
    verified: bool
    error: str | None = None


class ModelServiceTestOut(BaseModel):
    ok: bool
    latency_ms: int | None = None
    model: str | None = None
    error: str | None = None


class ModelServiceDefaultOut(BaseModel):
    ok: bool
    service: ModelServiceOut


class FetchModelsIn(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    base_url: str = ""
    # 前端新输入但尚未保存的 Key；留空时按服务库/设置槽位回退
    api_key: str | None = None
    # 编辑已有服务时传，借用服务库里已保存的 Key
    service_id: int | None = None


class FetchModelsOut(BaseModel):
    ok: bool
    models: list[str] = []
    error: str | None = None

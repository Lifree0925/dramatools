"""模型配置 API 模型。

api_key 只出现在请求模型中：响应模型仅返回 has_api_key，避免明文回传。
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class EndpointIn(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    base_url: str = ""
    # 留空表示沿用已保存的 Key；接口不允许通过 GET 读取明文
    api_key: str | None = None
    model_name: str = ""
    # 非空表示该层直接引用模型服务库；其余三件套字段由后端忽略
    service_id: int | None = None


class EndpointOut(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    base_url: str
    model_name: str
    has_api_key: bool
    # 前端据此回显下拉选中项；旧三件套形态为 None
    service_id: int | None = None


class ModelSettingsIn(BaseModel):
    default_model: EndpointIn = Field(default_factory=EndpointIn)
    asr: EndpointIn = Field(default_factory=EndpointIn)
    layer_overrides: dict[str, EndpointIn] = Field(default_factory=dict)
    anchor_review: bool = False
    # 传入的分组按 base_url 覆盖已保存列表（用于删除模型）；未传的分组保持不变
    model_options: dict[str, list[str]] | None = None


class ModelSettingsOut(BaseModel):
    default_model: EndpointOut
    asr: EndpointOut
    layer_overrides: dict[str, EndpointOut]
    anchor_review: bool = False
    # {base_url: [model_name, ...]}，模型名下拉的数据源
    model_options: dict[str, list[str]] = Field(default_factory=dict)
    # 文本模型（L2–L4）最近一次探活状态，供卡片持久显示
    text_model_verified: bool = False
    text_model_last_error: str | None = None
    updated_at: datetime | None = None


class AssistModelIn(BaseModel):
    """辅助模型槽：引用模型服务库；None 表示恢复沿用主模型。"""

    service_id: int | None = None


class ModelTestOut(BaseModel):
    ok: bool
    latency_ms: int | None = None
    model: str | None = None
    error: str | None = None

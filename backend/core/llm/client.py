"""OpenAI 兼容 Chat Completions 同步客户端。

只做非流式 JSON 输出：请求带 response_format=json_object，并在 system 消息里
声明目标 schema 名；返回内容必须能通过 Pydantic schema 校验。
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from core.llm.errors import ConfigurationError, ProviderError
from core.llm.resolve import EndpointConfig, is_quota_exhausted, mark_quota_exhausted

logger = logging.getLogger(__name__)

_BACKOFF_BASE_SECONDS = 1.0
_ERROR_BODY_LIMIT = 300

# 用量耗尽的错误特征：中英服务商常见措辞；429 重试耗尽后单独判定。
_QUOTA_MARKERS = (
    "quota",
    "insufficient",
    "usage limit",
    "out of credits",
    "用量",
    "余额不足",
    "欠费",
    "已用完",
    "耗尽",
)


def normalize_base_url(base_url: str) -> str:
    """归一化用户填写的 Base URL，保证客户端只追加一次 /chat/completions。"""
    url = (base_url or "").strip().rstrip("/")
    suffix = "/chat/completions"
    if url.endswith(suffix):
        url = url[: -len(suffix)].rstrip("/")
    return url


def image_data_url(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    """把图片字节编码成 OpenAI 兼容的 data URL，避免上游二次拉取本地文件。"""
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def image_part(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
    """构造视觉消息中的 image_url 内容块。"""
    return {
        "type": "image_url",
        "image_url": {"url": image_data_url(image_bytes, mime_type)},
    }


def _with_schema_instruction(messages: list[dict], schema_name: str) -> list[dict]:
    """在不改动调用方列表的前提下，把 schema 名写入 system 消息。"""
    instruction = f"请只输出一个 JSON 对象，字段结构必须符合 {schema_name}。"
    prepared = [dict(message) for message in messages]
    for message in prepared:
        if message.get("role") == "system" and isinstance(message.get("content"), str):
            message["content"] = f"{message['content']}\n\n{instruction}"
            break
    else:
        prepared.insert(0, {"role": "system", "content": instruction})
    return prepared


def _safe_body(response: httpx.Response, api_key: str) -> str:
    """截取上游错误片段用于排障，但必须抹掉可能被回显的 Key。"""
    text = getattr(response, "text", "") or ""
    if api_key:
        text = text.replace(api_key, "***")
    return text[:_ERROR_BODY_LIMIT]


def _is_quota_error(status: int, body: str) -> bool:
    """判定服务端响应是否意味着用量耗尽（限流/配额/余额类）。"""
    if status == 429:
        return True
    lowered = body.lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _finish_reason_of(data: Any) -> str | None:
    """尽力从响应里取 finish_reason：错误路径也带上，翻译层才能识别截断。"""
    try:
        reason = data["choices"][0].get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    return reason if isinstance(reason, str) else None


def _parse_content(response: httpx.Response, schema: type[BaseModel]) -> BaseModel:
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(
            "模型服务返回的不是 JSON 响应", status_code=response.status_code
        ) from exc

    finish_reason = _finish_reason_of(data)
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError(
            "模型服务响应缺少 choices[0].message.content",
            status_code=response.status_code,
            finish_reason=finish_reason,
        ) from exc

    if not isinstance(content, str):
        raise ProviderError(
            "模型返回内容不是字符串，无法按 JSON 解析",
            status_code=response.status_code,
            finish_reason=finish_reason,
        )

    content = _strip_code_fence(content)
    try:
        return schema.model_validate_json(content)
    except ValidationError as exc:
        # 带上前几条字段错误，任务错误区能直接看到哪个字段漂移
        details = exc.errors(include_url=False)[:3]
        raise ProviderError(
            f"模型返回内容不符合 {schema.__name__} 结构：{details}",
            # 修复专家需要原始文本做定点重生成；错误详情只够定位字段
            raw_content=content,
            # 输出预算耗尽时 JSON 往往被截断，交给翻译层关思考/提预算重试
            finish_reason=finish_reason,
        ) from exc


def _sleep_before_retry(attempt: int) -> None:
    # 指数退避：首次失败等 1s，第二次 2s，避免瞬时限流被连续重试放大。
    time.sleep(_BACKOFF_BASE_SECONDS * (2**attempt))


def _uses_glm53_reasoning(model_name: str) -> bool:
    """GLM-5.3 系列强制思考且默认 reasoning_effort=max，需要显式降档。"""
    name = (model_name or "").strip().lower()
    return "glm-5.3" in name or "glm-5-3" in name


def _uses_deepseek(model_name: str) -> bool:
    """DeepSeek 官方 API 的 flash 模型默认隐式推理，需显式关闭思考。"""
    name = (model_name or "").strip().lower()
    return "deepseek" in name


def _strip_code_fence(content: str) -> str:
    """剥离 Markdown 代码块包裹。

    部分模型即使带 response_format=json_object 仍偶发用 ```json 包裹输出；
    不剥离会直接导致校验失败，白白重试。
    """
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class LLMClient:
    def __init__(self, cfg: EndpointConfig, fallback_cfg: EndpointConfig | None = None):
        self.cfg = cfg
        # 用量耗尽时接替的主模型端点；与自身相同则视为无接替目标
        self._fallback_cfg = None if fallback_cfg is None or fallback_cfg == cfg else fallback_cfg

    @staticmethod
    def _build_payload(
        messages: list[dict],
        schema: type[BaseModel],
        model_name: str,
        temperature: float,
        thinking: bool,
        reasoning_effort: str | None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": _with_schema_instruction(messages, schema.__name__),
            "temperature": temperature,
            # 优先下发完整 JSON Schema（GLM structured output 等支持方会严格
            # 按结构输出，杜绝 evidence 等嵌套字段被模型自由发挥成字符串）；
            # 不支持的服务商会拒绝该格式，捕获 400 后降级 json_object。
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "schema": schema.model_json_schema(),
                },
            },
            # thinking 类模型（如 GLM-5.3 系列）的推理过程也计入输出预算；
            # L3/L4 多集聚合输入长、输出长，16384 实测仍会被思考吃穿截断
            "max_tokens": max_tokens or 32768,
        }
        if _uses_glm53_reasoning(model_name):
            # GLM-5.3 系列始终思考，服务端默认 reasoning_effort=max；
            # 锚点/L1 这类高量视觉调用必须显式降档，否则单次思考可达数分钟。
            # thinking=True 的修复专家仍用 high，保证字段修复质量。
            payload["reasoning_effort"] = reasoning_effort or (
                "high" if thinking else "low"
            )
        elif thinking:
            # 其它兼容服务商的显式思考开关；GLM-5.3 不认 enabled，不能下发。
            payload["thinking"] = {"type": "enabled"}
        elif _uses_deepseek(model_name):
            # DeepSeek 官方 API 的 flash 模型默认隐式推理，推理 token 与译文
            # 共享输出预算；不显式关闭时，大窗口的译文会被推理链吃穿预算
            # 而截断（finish_reason=length）。
            payload["thinking"] = {"type": "disabled"}
        return payload

    def _switch_to_fallback(
        self, cfg: EndpointConfig, status: int, body: str, fallback_allowed: bool
    ) -> EndpointConfig | None:
        """用量耗尽且主模型自身可用时返回接替端点，否则返回 None。"""
        fallback = self._fallback_cfg
        if (
            not fallback_allowed
            or fallback is None
            or is_quota_exhausted(fallback)
            or not _is_quota_error(status, body)
        ):
            return None
        mark_quota_exhausted(cfg)
        logger.warning(
            "模型 %s 用量耗尽（HTTP %s），本次调用由主模型 %s 接替",
            cfg.model_name,
            status,
            fallback.model_name,
        )
        return fallback

    def chat_json(
        self,
        messages: list[dict],
        schema: type[BaseModel],
        *,
        temperature: float = 0.0,
        max_retries: int = 2,
        # GLM-5.3-flash 长输入（多帧场景卡/集卡序列）响应波动大，实测可达 2 分钟+；
        # 120s 过紧会导致两层重试双双超时，任务白跑一轮
        timeout: float = 300.0,
        # 修复专家重生成时开启思考，让模型先对照 schema 定位字段漂移再输出；
        # 默认关闭，保持既有调用请求体不变
        thinking: bool = False,
        # 仅 GLM-5.3 系列生效：不传时服务端按 max 深度推理，高量视觉任务
        # 会被思考阶段拖到分钟级；调用方显式指定 low/high/max。
        reasoning_effort: str | None = None,
        # 翻译窗口按源文本长度收紧输出预算；不传时维持 32768 的既有默认
        max_tokens: int | None = None,
    ) -> BaseModel:
        return self._chat_json_with(
            self.cfg,
            messages,
            schema,
            temperature=temperature,
            max_retries=max_retries,
            timeout=timeout,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            fallback_allowed=True,
        )

    def _chat_json_with(
        self,
        cfg: EndpointConfig,
        messages: list[dict],
        schema: type[BaseModel],
        *,
        temperature: float,
        max_retries: int,
        timeout: float,
        thinking: bool,
        reasoning_effort: str | None,
        max_tokens: int | None,
        fallback_allowed: bool,
    ) -> BaseModel:
        base_url = normalize_base_url(cfg.base_url)
        api_key = cfg.api_key
        model_name = (cfg.model_name or "").strip()
        if not base_url or not api_key or not model_name:
            # 此处只报告缺失项，绝不回显 Key 内容。
            raise ConfigurationError(
                "模型配置不完整：请先在设置中填写 Base URL、API Key 和模型名"
            )

        url = f"{base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"}
        payload = self._build_payload(
            messages, schema, model_name, temperature, thinking, reasoning_effort, max_tokens
        )
        retries = max(0, max_retries)
        schema_format_rejected = False
        thinking_degraded = False

        with httpx.Client(timeout=timeout, trust_env=False) as client:
            # trust_env=False：模型 API 直连，不跟随系统/环境代理。桌面端常见
            # Clash 类全局代理，未运行或节点失效时系统代理会把每个请求拖到
            # 超时，任务在「超时重试」里空转数小时；热播榜采集用显式代理配置，
            # 不受影响。
            for attempt in range(retries + 1):
                try:
                    response = client.post(url, json=payload, headers=headers)
                except httpx.TimeoutException as exc:
                    if attempt >= retries:
                        raise ProviderError(
                            f"模型服务请求超时（已尝试 {retries + 1} 次）"
                        ) from exc
                    _sleep_before_retry(attempt)
                    continue
                except httpx.RequestError as exc:
                    # 连接失败通常来自 Base URL 配错或断网，重试无意义。
                    raise ProviderError("无法连接模型服务，请检查 Base URL 与网络") from exc

                status = response.status_code
                if status == 400:
                    try:
                        error_code = response.json().get("error", {}).get("code")
                    except ValueError:
                        error_code = None
                    if error_code == "1301":
                        # 内容安全过滤：与响应格式/参数无关，降级重发只会
                        # 再次命中同一过滤，直接失败交给上层降级处理。
                        raise ProviderError(
                            f"模型服务拒绝了该内容（内容安全过滤）："
                            f"{_safe_body(response, api_key)}",
                            status_code=400,
                        )
                    if (
                        thinking
                        and not thinking_degraded
                        and not _uses_glm53_reasoning(model_name)
                    ):
                        # 部分兼容服务商不认 thinking 字段：low 是智谱系取值，
                        # 其它服务商同样会 400；直接移除键等价普通请求，必过。
                        payload.pop("thinking", None)
                        thinking_degraded = True
                        retries += 1  # 降级重发不消耗重试配额
                        continue
                    if not schema_format_rejected:
                        # 服务商不支持 json_schema 响应格式：降级 json_object 重发。
                        payload["response_format"] = {"type": "json_object"}
                        schema_format_rejected = True
                        retries += 1  # 降级重发不消耗重试配额
                        continue
                if status == 429 or status >= 500:
                    if attempt >= retries:
                        body = _safe_body(response, api_key)
                        fallback = self._switch_to_fallback(
                            cfg, status, body, fallback_allowed
                        )
                        if fallback is not None:
                            return self._chat_json_with(
                                fallback,
                                messages,
                                schema,
                                temperature=temperature,
                                max_retries=max_retries,
                                timeout=timeout,
                                thinking=thinking,
                                reasoning_effort=reasoning_effort,
                                max_tokens=max_tokens,
                                fallback_allowed=False,
                            )
                        raise ProviderError(
                            f"模型服务返回 HTTP {status}，重试 {retries} 次后仍失败："
                            f"{body}",
                            status_code=status,
                        )
                    _sleep_before_retry(attempt)
                    continue
                if status >= 400:
                    body = _safe_body(response, api_key)
                    fallback = self._switch_to_fallback(
                        cfg, status, body, fallback_allowed
                    )
                    if fallback is not None:
                        return self._chat_json_with(
                            fallback,
                            messages,
                            schema,
                            temperature=temperature,
                            max_retries=max_retries,
                            timeout=timeout,
                            thinking=thinking,
                            reasoning_effort=reasoning_effort,
                            max_tokens=max_tokens,
                            fallback_allowed=False,
                        )
                    raise ProviderError(
                        f"模型服务返回 HTTP {status}：{body}",
                        status_code=status,
                    )
                return _parse_content(response, schema)

        # 循环内所有分支都会 return/raise，此处仅满足类型检查。
        raise ProviderError("模型请求未产生有效响应")

    def chat_ping(self, *, timeout: float = 20.0) -> str:
        """最小化探活请求，返回上游实际模型名。

        与 chat_json 不同：不注入 JSON schema、不重试、输出预算压到 4 token，
        让设置页能快速判断 Key/地址/模型名是否可用，而不是等待正式调用超时。
        """
        base_url = normalize_base_url(self.cfg.base_url)
        api_key = self.cfg.api_key
        model_name = (self.cfg.model_name or "").strip()
        if not base_url or not api_key or not model_name:
            # 此处只报告缺失项，绝不回显 Key 内容。
            raise ConfigurationError(
                "模型配置不完整：请先在设置中填写 Base URL、API Key 和模型名"
            )

        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4,
        }
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.post(
                    f"{base_url}/chat/completions", json=payload, headers=headers
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"连接超时：模型服务未在 {int(timeout)} 秒内响应"
            ) from exc
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            # 连接失败通常来自 Base URL 配错或断网；探活不重试，直接让用户修配置。
            raise ProviderError("无法连接模型服务，请检查 Base URL 与网络") from exc

        if response.status_code >= 400:
            raise ProviderError(
                f"模型服务返回 HTTP {response.status_code}："
                f"{_safe_body(response, api_key)}",
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(
                "模型服务响应不是 JSON，无法确认连接是否可用",
                status_code=response.status_code,
            ) from exc
        try:
            data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                "模型服务响应缺少 choices[0].message，可能不是兼容的 Chat 接口",
                status_code=response.status_code,
            ) from exc

        actual_model = data.get("model")
        if isinstance(actual_model, str) and actual_model.strip():
            return actual_model
        return model_name

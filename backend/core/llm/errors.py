"""模型接入层的异常类型。

调用方按类型区分：配置缺失可直接提示用户补配，上游失败则进入任务重试/告警。
"""


class ConfigurationError(Exception):
    """模型配置缺失或不完整（例如 Base URL、API Key、模型名为空）。"""


class ProviderError(Exception):
    """上游模型服务失败：4xx/5xx、超时重试耗尽、响应结构或 schema 校验不通过。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        raw_content: str | None = None,
        finish_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        # 上游 HTTP 状态码；超时/网络错误/解析失败时为 None
        self.status_code = status_code
        # schema 校验失败时的模型原始文本，供修复专家回灌；其他错误为 None
        self.raw_content = raw_content
        # 上游 finish_reason：截断（length）需要与普通结构失败区分，翻译层据此降级重试
        self.finish_reason = finish_reason


def provider_error_message(exc: ProviderError) -> str:
    """把上游状态码收敛成设置页可直接展示的简短原因。"""
    status = exc.status_code
    if status in (401, 403):
        return "认证失败：API Key 无效或无权访问该模型"
    if status == 404:
        return "模型不存在，或 Base URL 路径不正确"
    if status == 429:
        return "请求过于频繁或额度不足，请稍后重试"
    if status is not None and status >= 500:
        return "模型服务暂时不可用，请稍后重试"
    if status is not None:
        return f"模型服务拒绝了测试请求（HTTP {status}）"
    # 超时、网络错误与响应格式异常已在客户端转成中文提示
    return str(exc)

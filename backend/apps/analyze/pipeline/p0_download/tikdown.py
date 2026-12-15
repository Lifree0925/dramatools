"""TikTok 链接下载：tikdown.org 表单解析 + 服务端流式转发。

TikTok 直连需要签名参数且常被区域限制；工作流文档实测路径是向 tikdown 首页
POST 表单（字段 tiktok-url），再用响应里的 ``?stream=1&nowm=1&url=...``
由服务端代取并转发无水印 mp4。网络错误、页面结构变化、流下载失败都转成
类型化异常，入口层据此落 status=failed，避免向用户抛裸 traceback。
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from apps.analyze.pipeline.p0_download.metadata import (
    TIKDOWN_BASE_URL,
    TikdownPageMetadata,
    parse_tikdown_html,
    translate_error,
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    "Referer": TIKDOWN_BASE_URL,
}
# tikdown 需要先解析 TikTok 页面，POST 比普通请求慢；读取超时放宽到 60s。
REQUEST_TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
# 视频流是长下载，read 超时按“单次读包”计算，90s 足够慢速网络。
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=15.0, read=90.0, write=60.0, pool=15.0)

_FILENAME_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', re.IGNORECASE)


class TikDownError(Exception):
    """tikdown 下载失败基类，message 为可直接展示的中文。"""

    def __init__(self, message: str, *, meta: TikdownPageMetadata | None = None) -> None:
        super().__init__(message)
        # 解析成功但流下载失败时，调用方仍可把作者/封面写进失败记录
        self.meta = meta


class TikDownInputError(TikDownError):
    """用户提供的链接不是可接受的 TikTok 地址。"""


class TikDownNetworkError(TikDownError):
    """连接 tikdown 失败或对方返回异常状态码。"""


class TikDownPageError(TikDownError):
    """tikdown 页面明确提示视频无法解析（不存在、私有等）。"""


class TikDownParseError(TikDownError):
    """页面结构变化，拿不到无水印下载地址。"""


class TikDownDownloadError(TikDownError):
    """视频流下载或落盘失败。"""


@dataclass
class TikdownResult:
    """一次成功下载的上下文。"""

    source_url: str
    stream_url: str
    meta: TikdownPageMetadata
    suggested_filename: str | None = None


def normalize_tiktok_url(url: str | None) -> str:
    """校验并规范化 TikTok 链接，允许 www/vt/vm 等子域与短链。"""
    raw = (url or "").strip()
    if not raw:
        raise TikDownInputError("请提供 TikTok 视频链接。")
    if "://" not in raw:
        raw = f"https://{raw}"

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not (
        host == "tiktok.com" or host.endswith(".tiktok.com")
    ):
        raise TikDownInputError("链接不是有效的 TikTok 地址，请粘贴 tiktok.com 的视频链接。")
    return raw


def make_client(timeout: httpx.Timeout) -> httpx.Client:
    """浏览器化请求头 + 跟随跳转；代理仍走系统环境变量。"""
    return httpx.Client(headers=BROWSER_HEADERS, timeout=timeout, follow_redirects=True)


def _response_error_text(response: httpx.Response) -> str | None:
    """从错误页 HTML 里提取 tikdown 的错误文案。"""
    try:
        response.read()
        if not response.headers.get("content-type", "").lower().startswith("text/html"):
            return None
        meta = parse_tikdown_html(response.text, page_url=str(response.url))
        return meta.error
    except Exception:  # noqa: BLE001 错误页解析失败不影响主错误信息
        return None


def resolve(url: str, *, client: httpx.Client | None = None) -> TikdownResult:
    """POST tikdown 首页表单，返回页面元数据与无水印流地址。"""
    normalized = normalize_tiktok_url(url)
    own_client = client is None
    client = client or make_client(REQUEST_TIMEOUT)
    try:
        try:
            response = client.post(TIKDOWN_BASE_URL, data={"tiktok-url": normalized})
        except httpx.TimeoutException as exc:
            raise TikDownNetworkError(
                "连接 tikdown 下载服务超时，请检查网络后重试。"
            ) from exc
        except httpx.HTTPError as exc:
            raise TikDownNetworkError(
                f"无法连接 tikdown 下载服务（{type(exc).__name__}）。"
            ) from exc

        if response.status_code >= 400:
            detail = _response_error_text(response)
            message = f"tikdown 返回异常状态 HTTP {response.status_code}"
            if detail:
                message = f"{message}：{translate_error(detail)}"
            raise TikDownNetworkError(f"{message}。")

        meta = parse_tikdown_html(
            response.text, page_url=str(response.url), source_url=normalized
        )
        if meta.error:
            raise TikDownPageError(
                f"tikdown 无法解析该视频：{translate_error(meta.error)}", meta=meta
            )
        if not meta.nowm_url:
            raise TikDownParseError(
                "未能从 tikdown 页面获得无水印下载地址，页面结构可能已更新。",
                meta=meta,
            )
        return TikdownResult(
            source_url=normalized, stream_url=meta.nowm_url, meta=meta
        )
    finally:
        if own_client:
            client.close()


def _suggested_filename(response: httpx.Response) -> str | None:
    disposition = response.headers.get("content-disposition", "")
    match = _FILENAME_RE.search(disposition)
    if not match:
        return None
    return match.group(1).strip() or None


def download_stream(
    result: TikdownResult,
    dest: Path,
    *,
    client: httpx.Client | None = None,
) -> TikdownResult:
    """流式下载到 dest；先写 .part，校验通过后再原子改名。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f"{dest.name}.part")
    own_client = client is None
    client = client or make_client(DOWNLOAD_TIMEOUT)
    try:
        try:
            with client.stream("GET", result.stream_url) as response:
                if response.status_code != 200:
                    detail = _response_error_text(response)
                    message = f"下载视频流失败（HTTP {response.status_code}）"
                    if detail:
                        message = f"{message}：{translate_error(detail)}"
                    raise TikDownDownloadError(f"{message}。", meta=result.meta)

                content_type = response.headers.get("content-type", "").lower()
                if content_type.startswith("text/html"):
                    # 链接失效时 tikdown 仍返回 200 的 HTML 错误页，不能当视频落盘
                    response.read()
                    meta = parse_tikdown_html(
                        response.text, page_url=str(response.url)
                    )
                    detail = (
                        translate_error(meta.error)
                        if meta.error
                        else "服务返回了网页而不是视频文件，请重试。"
                    )
                    raise TikDownDownloadError(
                        f"下载视频流失败：{detail}", meta=result.meta
                    )

                result.suggested_filename = _suggested_filename(response)
                with open(part, "wb") as output:
                    for chunk in response.iter_bytes(chunk_size=256 * 1024):
                        if chunk:
                            output.write(chunk)
        except TikDownError:
            raise
        except httpx.TimeoutException as exc:
            raise TikDownDownloadError(
                "下载视频超时，网络可能不稳定，请重试。", meta=result.meta
            ) from exc
        except httpx.HTTPError as exc:
            raise TikDownDownloadError(
                f"下载视频时网络中断（{type(exc).__name__}），请重试。",
                meta=result.meta,
            ) from exc
        except OSError as exc:
            raise TikDownDownloadError(
                f"保存视频文件失败：{exc}", meta=result.meta
            ) from exc

        if not part.exists() or part.stat().st_size == 0:
            raise TikDownDownloadError("下载到的视频文件为空，请重试。", meta=result.meta)

        with open(part, "rb") as check:
            head = check.read(64)
        # HTML 错误页已被上面拦截；这里再兜底非视频内容（如 JSON/空壳）
        if b"ftyp" not in head and not content_type.startswith("video/"):
            raise TikDownDownloadError(
                "tikdown 返回的内容不是视频文件，视频可能已失效。", meta=result.meta
            )

        os.replace(part, dest)
        return result
    finally:
        if own_client:
            client.close()
        # 任何失败都不留半截文件
        if part.exists():
            with contextlib.suppress(OSError):
                part.unlink()


def download(
    url: str, dest: Path, *, client: httpx.Client | None = None
) -> TikdownResult:
    """解析 + 下载的一站式入口。"""
    own_client = client is None
    client = client or make_client(DOWNLOAD_TIMEOUT)
    try:
        result = resolve(url, client=client)
        return download_stream(result, dest, client=client)
    finally:
        if own_client:
            client.close()

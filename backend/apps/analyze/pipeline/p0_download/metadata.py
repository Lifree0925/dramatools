"""从 tikdown.org 的响应页面提取元数据。

tikdown 页面只稳定提供作者、封面与两个下载链接；标题不在响应里，
拿不到就保持 None，由调用方回退成用户可读标题。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

TIKDOWN_BASE_URL = "https://tikdown.org/"
# 页面标题是站点名而非视频标题，不能当元数据使用
_GENERIC_TITLES = {"tiktok downloader", "tikdown", ""}
_VIDEO_ID_RE = re.compile(r"/video/(\d+)")


@dataclass
class TikdownPageMetadata:
    """tikdown 响应页能提供的全部信息；缺失项为 None。"""

    title: str | None = None
    author: str | None = None
    cover_url: str | None = None
    video_id: str | None = None
    nowm_url: str | None = None
    watermark_url: str | None = None
    # 页面上的错误文案（视频不存在、私有、解析失败等）
    error: str | None = None


class _TikdownHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.error_parts: list[str] = []
        self.title_parts: list[str] = []
        self.paragraph_parts: list[list[str]] = []
        self.cover_url: str | None = None
        self.nowm_href: str | None = None
        self.watermark_href: str | None = None
        self._error_depth = 0
        self._in_title = False
        self._current_paragraph: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        classes = set((attr.get("class") or "").split())

        if tag == "div" and "error" in classes:
            self._error_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "img" and self.cover_url is None:
            src = (attr.get("src") or "").strip()
            if src:
                self.cover_url = src
        elif tag == "a":
            href = (attr.get("href") or "").strip()
            if href:
                if "nowm" in classes:
                    self.nowm_href = href
                elif "btn" in classes and self.watermark_href is None:
                    self.watermark_href = href
        elif tag == "p":
            self._current_paragraph = []
            self.paragraph_parts.append(self._current_paragraph)

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._error_depth > 0:
            self._error_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "p":
            self._current_paragraph = None

    def handle_data(self, data: str) -> None:
        if self._error_depth > 0:
            self.error_parts.append(data)
        elif self._in_title:
            self.title_parts.append(data)
        elif self._current_paragraph is not None:
            self._current_paragraph.append(data)


def tiktok_video_id(url: str | None) -> str | None:
    """从 tiktok.com/@user/video/{id} 中取数字 ID；短链返回 None。"""
    if not url:
        return None
    match = _VIDEO_ID_RE.search(url)
    return match.group(1) if match else None


def _clean(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = " ".join(text.split()).strip()
    return cleaned or None


def parse_tikdown_html(
    html: str, *, page_url: str | None = None, source_url: str | None = None
) -> TikdownPageMetadata:
    """解析 tikdown 响应页；页面上有错误提示时只返回 error。"""
    parser = _TikdownHTMLParser()
    parser.feed(html)

    error = _clean(" ".join(parser.error_parts))
    if error:
        return TikdownPageMetadata(error=error)

    title = _clean(" ".join(parser.title_parts))
    if title and title.lower() in _GENERIC_TITLES:
        title = None

    author = None
    for parts in parser.paragraph_parts:
        candidate = _clean(" ".join(parts))
        if candidate and candidate.startswith("@"):
            author = candidate
            break

    base = page_url or TIKDOWN_BASE_URL

    return TikdownPageMetadata(
        title=title,
        author=author,
        cover_url=parser.cover_url,
        video_id=tiktok_video_id(source_url),
        nowm_url=urljoin(base, parser.nowm_href) if parser.nowm_href else None,
        watermark_url=(
            urljoin(base, parser.watermark_href) if parser.watermark_href else None
        ),
    )


def translate_error(error: str | None) -> str:
    """tikdown 的报错是英文，转成用户能直接看懂的中文原因。"""
    text = (error or "").strip()
    lowered = text.lower()
    if not text:
        return "tikdown 解析失败，视频可能已失效，请稍后重试。"
    if any(
        keyword in lowered
        for keyword in ("could not find", "not found", "private", "unavailable", "deleted")
    ):
        return "视频不存在、已删除或不是公开视频，请检查链接。"
    if any(keyword in lowered for keyword in ("rate limit", "too many", "limit reached")):
        return "tikdown 请求过于频繁，请稍后重试。"
    if "invalid" in lowered and "url" in lowered:
        return "视频链接无法识别，请检查链接是否完整。"
    return "tikdown 解析失败，视频可能已失效，请稍后重试。"


def fallback_title(
    meta: TikdownPageMetadata | None, requested_title: str | None = None
) -> str:
    """用户指定标题优先，其次作者，最后用 video_id 拼一个可读标题。"""
    if requested_title and requested_title.strip():
        return requested_title.strip()
    if meta and meta.title:
        return meta.title
    if meta and meta.author:
        return f"TikTok {meta.author} 的视频"
    if meta and meta.video_id:
        return f"TikTok 视频 {meta.video_id}"
    return "TikTok 视频"


def to_meta_json(
    meta: TikdownPageMetadata | None,
    *,
    source_url: str,
    extra: dict | None = None,
) -> dict:
    """统一 meta_json 结构；未抓到的字段显式写 None，避免前端猜测。"""
    data = {
        "source": "tikdown",
        "source_url": source_url,
        "title": meta.title if meta else None,
        "author": meta.author if meta else None,
        "cover": meta.cover_url if meta else None,
        "video_id": meta.video_id if meta else None,
    }
    if extra:
        data.update(extra)
    return data

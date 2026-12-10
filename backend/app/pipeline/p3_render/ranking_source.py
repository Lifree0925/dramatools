"""内网 TokDrama 榜单简介：按剧名匹配中文简介，失败时让报告回退元数据描述。

榜单由内网服务定期采集，渲染报告时按需读取；接口不可达或超时都必须静默
降级，不能让外部榜单服务阻断本地报告生成。
"""

from __future__ import annotations

import time

import httpx

from app.core.config import settings

SUMMARY_MAX_CHARS = 600
_CACHE_TTL_S = 3600.0
_TIMEOUT_S = 3.0
_RANKING_PATH = "/api/rankings/latest"

_entries_cache: tuple[float, list[dict]] | None = None


def clip_summary(text: str) -> str:
    """压平换行并限长：简介要放进 Markdown 表格单元格，换行会截断表格。"""

    text = " ".join(text.split())
    if len(text) <= SUMMARY_MAX_CHARS:
        return text
    return text[:SUMMARY_MAX_CHARS] + "…"


def _extract_entries(payload) -> list[dict]:
    raw = payload.get("entries") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _load_entries(client: httpx.Client | None = None) -> list[dict] | None:
    """返回榜单条目；None 表示上游不可用，调用方按未命中处理。"""

    global _entries_cache
    now = time.monotonic()
    if _entries_cache is not None and now - _entries_cache[0] < _CACHE_TTL_S:
        return _entries_cache[1]

    base = str(getattr(settings, "ranking_api_base", "") or "").strip().rstrip("/")
    if not base:
        return []
    owns_client = client is None
    http_client = client or httpx.Client(timeout=_TIMEOUT_S)
    try:
        response = http_client.get(f"{base}{_RANKING_PATH}", params={"source": "tiktok"})
        response.raise_for_status()
        entries = _extract_entries(response.json())
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if owns_client:
            http_client.close()
    _entries_cache = (now, entries)
    return entries


def _match_entry(entries: list[dict], title: str) -> dict | None:
    needle = title.strip().casefold()
    if not needle:
        return None
    candidates = [
        (str(entry.get("title") or "").strip().casefold(), entry)
        for entry in entries
    ]
    for candidate, entry in candidates:
        if candidate and candidate == needle:
            return entry
    for candidate, entry in candidates:
        if candidate and (candidate in needle or needle in candidate):
            return entry
    return None


def _entry_summary(entry: dict) -> str | None:
    cn = entry.get("cn")
    if isinstance(cn, dict):
        value = cn.get("description_zh")
        if isinstance(value, str) and value.strip():
            return clip_summary(value)
    value = entry.get("description")
    if isinstance(value, str) and value.strip():
        return clip_summary(value)
    return None


def fetch_series_summary(
    title: str | None, *, client: httpx.Client | None = None
) -> str | None:
    """按剧名取榜单中文简介；未命中、超时或上游异常均返回 None。"""

    value = str(title or "").strip()
    if not value:
        return None
    entries = _load_entries(client)
    if not entries:
        return None
    entry = _match_entry(entries, value)
    return _entry_summary(entry) if entry is not None else None


def fetch_ranking_entries(
    *, client: httpx.Client | None = None
) -> list[dict] | None:
    """返回内网最新榜单条目（含名次）；未配置或上游不可用返回 None。

    条目没有显式名次字段时按列表顺序补 rank，保证调用方能按名次排序。
    """

    entries = _load_entries(client)
    if entries is None:
        return None
    # 浅拷贝后写名次：共享缓存条目不能被原地改，fetch_series_summary 复用同一缓存
    return [
        {**entry, "rank": index} if not isinstance(entry.get("rank"), int) else entry
        for index, entry in enumerate(entries, start=1)
    ]

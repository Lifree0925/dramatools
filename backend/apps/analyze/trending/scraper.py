"""通过用户选择的浏览器静默访问 TikTok 页面并监听榜单数据响应。"""

from __future__ import annotations

import logging
import random
import re
import time
import urllib.parse
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.sync_api import Page, Response

from apps.analyze.pipeline.p3_render import ranking_source
from apps.analyze.trending import cache
from apps.analyze.trending.cookies import (
    TrendingAuthError,
    check_tiktok_login,
    classify_browser_error,
    launch_collection_browser,
)
from apps.analyze.trending.covers import prefetch_covers, prefetch_full_covers
from apps.analyze.trending.themes_zh import translate_themes

logger = logging.getLogger(__name__)

RANKING_PAGE = "https://www.tiktok.com/shortdrama?lang=en"
EPISODE_PAGE = "https://www.tiktok.com/shortdrama/episode/{drama_id}/1?lang=en"
RANKING_API_MARKER = "/api/drama/theme/drama_list/"
EPISODE_API_MARKER = "/api/drama/episode/item_list/"
# 榜单页自身只请求默认条数，抓取时改写 count 参数拿到 top 50
RANKING_COUNT = 50

RANKING_TIMEOUT_SECONDS = 45
EPISODE_TIMEOUT_SECONDS = 25


def _human_pause(lo: float, hi: float) -> None:
    """随机停顿模拟人手节奏，避免固定节奏被风控识别。"""
    time.sleep(random.uniform(lo, hi))
MAX_EPISODES = 10
_UPDATED_PATTERN = re.compile(r"Updated on[^\n]{0,60}")


class TrendingFetchError(Exception):
    """抓取失败；message 直接展示给用户。"""


def _playwright_context():
    # 浏览器组件缺失时，核心 API 仍需要启动。
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise TrendingFetchError("热播榜浏览器组件不可用，请检查后端安装") from exc
    return sync_playwright()


def _response_json(response: Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 响应体可能已被释放或不是 JSON
        return None
    return payload if isinstance(payload, dict) else None


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _humanize_count(number: int) -> str:
    if number >= 1_000_000_000:
        return f"{number / 1_000_000_000:.1f}B"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}K"
    return str(number)


def _plays_value(value: Any) -> Any:
    """接口把播放量给成数字字符串，前端按 number 使用，能转就转。"""
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text.isdigit():
            return int(text)
    return value


def _plays_label(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, int | float):
        return _humanize_count(int(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return _humanize_count(int(text.replace(",", "")))
    except ValueError:
        # 接口已给 "150.3M" 一类文案时直接沿用
        return text


def _extract_updated_label(page: Page) -> str | None:
    try:
        text = page.get_by_text(re.compile(r"Updated on")).first.inner_text(timeout=5000)
    except Exception:  # noqa: BLE001 文案不是所有榜单版本都有
        return None
    match = _UPDATED_PATTERN.search(text)
    return (match.group(0) if match else text).strip() or None


def _ranking_callback(sink: list[dict[str, Any]], failures: list[int]):
    def _handle(response: Response) -> None:
        if RANKING_API_MARKER not in response.url:
            return
        if response.status >= 400:
            failures.append(response.status)
            return
        payload = _response_json(response)
        if payload and payload.get("dramaList"):
            sink.append(payload)

    return _handle


def _episode_callback(sink: list[dict[str, Any]], failures: list[int]):
    def _handle(response: Response) -> None:
        if EPISODE_API_MARKER not in response.url:
            return
        if response.status >= 400:
            failures.append(response.status)
            return
        payload = _response_json(response)
        if payload and isinstance(payload.get("itemList"), list):
            sink.append(payload)

    return _handle


def _parse_ranking(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index, drama in enumerate(payload.get("dramaList") or [], start=1):
        if not isinstance(drama, dict):
            continue
        first_info = drama.get("firstEpisodeItemInfo") or {}
        first_author = first_info.get("author") or {}
        author = drama.get("author") or {}
        user = author.get("user") or {}
        cover = drama.get("cover") or {}
        urls = cover.get("urlList") or []
        watched = drama.get("numWatched")
        themes = [
            str(theme.get("tagVal"))
            for theme in drama.get("themes") or []
            if isinstance(theme, dict) and theme.get("tagVal")
        ]
        items.append(
            {
                "rank": index,
                "drama_id": str(drama.get("dramaID") or ""),
                "title": str(drama.get("dramaName") or ""),
                "episodes": _to_int(drama.get("numVideos")),
                "plays": _plays_value(watched),
                "plays_label": _plays_label(watched),
                "themes": themes,
                "themes_zh": translate_themes(themes),
                "cover": urls[0] if urls else None,
                "author": author.get("nickname") or user.get("nickname"),
                "author_unique_id": first_author.get("uniqueId") or author.get("uniqueId"),
                "first_item_id": str(first_info.get("id")) if first_info.get("id") else None,
            }
        )
    return items


def _rewrite_ranking_count(url: str, count: int = RANKING_COUNT) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() != "count"
    ]
    query.append(("count", str(count)))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _ranking_count_route(route: Any, request: Any) -> None:
    route.continue_(url=_rewrite_ranking_count(request.url))


def _scrape_ranking() -> tuple[list[dict[str, Any]], str | None]:
    captured: list[dict[str, Any]] = []
    failures: list[int] = []
    with _playwright_context() as playwright:
        browser, context = launch_collection_browser(playwright)
        try:
            context.route(f"**{RANKING_API_MARKER}**", _ranking_count_route)
            page = context.pages[0] if context.pages else context.new_page()
            page.on("response", _ranking_callback(captured, failures))
            page.goto(RANKING_PAGE, wait_until="domcontentloaded", timeout=30_000)
            # 慢网络下 goto 可能吃满自身 30s 上限，预算从 goto 后起算，
            # 否则停顿与捕获响应的等待被挤压到没有时间。
            deadline = time.monotonic() + RANKING_TIMEOUT_SECONDS
            check_tiktok_login(context, page)
            # 放慢节奏：先驻留再分几段滚动，模拟真人浏览，避免瞬时请求触发风控
            _human_pause(1.2, 2.2)
            page.mouse.move(620, 420)
            _human_pause(0.4, 0.9)
            for _ in range(3):
                page.mouse.wheel(0, 160)
                _human_pause(0.6, 1.4)
            while not captured and time.monotonic() < deadline:
                page.wait_for_timeout(500)
            updated_label = _extract_updated_label(page) if captured else None
        except Exception as exc:
            if isinstance(exc, TrendingAuthError):
                raise
            raise TrendingFetchError(classify_browser_error(exc)) from exc
        finally:
            context.close()
            browser.close()

    if not captured:
        if 403 in failures or 429 in failures:
            raise TrendingFetchError("TikTok 暂时限制了当前网络的榜单请求，请稍后重试")
        raise TrendingFetchError("网络不佳或 TikTok 页面暂不可用，请检查网络后重试")
    return _parse_ranking(captured[0]), updated_label


def _merge_ranking_ranks(
    cached_items: list[dict[str, Any]], api_entries: list[dict]
) -> tuple[list[dict[str, Any]], int]:
    """按剧名把内网最新名次合并进本地记录；返回（新列表，内网未匹配条数）。

    未匹配条目代表本地没有记录的新剧，需要完整抓取才能拿到封面与选集。
    """
    by_title: dict[str, list[dict[str, Any]]] = {}
    for item in cached_items:
        title = str(item.get("title") or "").strip().casefold()
        if title:
            by_title.setdefault(title, []).append(item)

    unmatched = 0
    for entry in api_entries:
        title = str(entry.get("title") or "").strip().casefold()
        if not title:
            unmatched += 1
            continue
        hit = by_title.get(title)
        if hit is None:
            # 互为子串的模糊匹配只在唯一命中时采用：标题互含的不同剧
            # （系列/翻拍）会 first-match 到错误条目，名次写错还漏掉完整抓取
            fuzzy = [
                items
                for candidate, items in by_title.items()
                if candidate in title or title in candidate
            ]
            if len(fuzzy) == 1:
                hit = fuzzy[0]
        if hit is None:
            unmatched += 1
            continue
        rank = int(entry.get("rank") or 0)
        for item in hit:
            if rank > 0:
                item["rank"] = rank

    cached_items.sort(key=lambda item: int(item.get("rank") or 0) or 10**9)
    return cached_items, unmatched


def fetch_ranking(*, refresh: bool = False, cache_only: bool = False) -> dict[str, Any]:
    """返回榜单；cache_only 只读本地缓存，避免页面加载时自动联网。"""
    if not refresh:
        cached = cache.load_ranking()
        if cached is not None:
            return {**cached, "from_cache": True}
        if cache_only:
            return {
                "fetched_at": "",
                "updated_label": None,
                "items": [],
                "from_cache": True,
            }

    # 刷新优先走内网榜单接口只更新名次：本地已有记录不重新抓取，
    # 只有出现新剧（或内网接口不可用）才回退浏览器完整抓取
    cached = cache.load_ranking(max_age=0)
    if cached and cached.get("items"):
        try:
            entries = ranking_source.fetch_ranking_entries()
        except Exception:  # noqa: BLE001 内网接口异常一律回退完整抓取
            entries = None
        if entries:
            items, unmatched = _merge_ranking_ranks(cached["items"], entries)
            if unmatched == 0:
                result = {
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "updated_label": cached.get("updated_label"),
                    "items": items,
                }
                cache.save_ranking(result)
                return {**result, "from_cache": False}

    try:
        items, updated_label = _scrape_ranking()
    except TrendingFetchError:
        raise
    except Exception as exc:
        logger.warning("抓取 TikTok 热播榜失败：%s", exc)
        raise TrendingFetchError(classify_browser_error(exc)) from exc

    if not items:
        raise TrendingFetchError("TikTok 热播榜暂无数据，请稍后重试")

    result = {
        "fetched_at": datetime.now(UTC).isoformat(),
        "updated_label": updated_label,
        "items": items,
    }
    cache.save_ranking(result)
    prefetch_covers(result["items"])
    prefetch_full_covers(result["items"])
    return {**result, "from_cache": False}


def _parse_episode_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    episodes: list[dict[str, Any]] = []
    for item in payload.get("itemList") or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        ep = len(episodes) + 1
        title = str(item.get("desc") or "").strip() or f"第{ep}集"
        episodes.append({"ep": ep, "item_id": str(item["id"]), "title": title})
    return episodes


def _scrape_episodes(drama_id: str) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []
    failures: list[int] = []
    url = EPISODE_PAGE.format(drama_id=drama_id)
    with _playwright_context() as playwright:
        browser, context = launch_collection_browser(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.on("response", _episode_callback(captured, failures))
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            # 与榜单页同理：goto 自身有 30s 上限，预算从 goto 后起算
            deadline = time.monotonic() + EPISODE_TIMEOUT_SECONDS
            check_tiktok_login(context, page)
            # 与榜单页同节奏：驻留 + 分段滚动，降低被风控拦截的概率
            _human_pause(1.0, 2.0)
            page.mouse.move(620, 420)
            _human_pause(0.4, 0.9)
            for _ in range(2):
                page.mouse.wheel(0, 160)
                _human_pause(0.6, 1.3)
            while not captured and time.monotonic() < deadline:
                page.wait_for_timeout(500)
        finally:
            context.close()
            browser.close()
    if not captured:
        if 403 in failures or 429 in failures:
            raise TrendingFetchError("TikTok 暂时限制了当前网络的剧集请求，请稍后重试")
        raise TrendingFetchError("网络不佳，TikTok 剧集列表未能加载，请检查网络后重试")
    return _parse_episode_items(captured[0])


def fetch_episodes(
    drama_id: str,
    first_item_id: str | None = None,
    author_unique_id: str | None = None,
) -> dict[str, Any]:
    """返回剧集列表；无响应时按网络错误提示，明确空列表才用榜单首集兜底。

    TikTok 偶发返回空 itemList（风控/临时超时），失败或空结果重试一次，
    避免把瞬时异常误判成「只有一集」。
    """
    cached = cache.load_episodes(drama_id)
    if cached is not None:
        return {**cached, "from_cache": True}

    episodes: list[dict[str, Any]] = []
    errors = 0
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            episodes = _scrape_episodes(drama_id)
        except (TrendingFetchError, TrendingAuthError):
            raise
        except Exception as exc:  # noqa: BLE001 浏览器异常统一转成用户可读错误
            errors += 1
            last_error = exc
            logger.warning(
                "抓取剧集列表失败 drama=%s attempt=%s：%s", drama_id, attempt + 1, exc
            )
            episodes = []
            continue
        if episodes:
            break

    if episodes:
        result = {"episodes": episodes[:MAX_EPISODES], "fallback": False}
        cache.save_episodes(drama_id, result)
        return {**result, "from_cache": False}
    if errors >= 2 and last_error is not None:
        raise TrendingFetchError(classify_browser_error(last_error)) from last_error
    if first_item_id:
        return {
            "episodes": [{"ep": 1, "item_id": str(first_item_id), "title": "第1集"}],
            "fallback": True,
            "from_cache": False,
        }
    raise TrendingFetchError("获取剧集列表失败：该剧集暂不可访问，请稍后重试")

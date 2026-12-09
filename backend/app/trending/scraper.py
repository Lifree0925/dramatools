"""通过用户选择的浏览器静默访问 TikTok 页面并监听榜单数据响应。"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.sync_api import Page, Response

from app.trending import cache
from app.trending.cookies import (
    TrendingAuthError,
    check_tiktok_login,
    classify_browser_error,
    launch_collection_browser,
)
from app.trending.covers import prefetch_covers, prefetch_full_covers
from app.trending.themes_zh import translate_themes

logger = logging.getLogger(__name__)

RANKING_PAGE = "https://www.tiktok.com/shortdrama?lang=en"
EPISODE_PAGE = "https://www.tiktok.com/shortdrama/episode/{drama_id}/1?lang=en"
RANKING_API_MARKER = "/api/drama/theme/drama_list/"
EPISODE_API_MARKER = "/api/drama/episode/item_list/"

RANKING_TIMEOUT_SECONDS = 45
EPISODE_TIMEOUT_SECONDS = 25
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


def _scrape_ranking() -> tuple[list[dict[str, Any]], str | None]:
    captured: list[dict[str, Any]] = []
    failures: list[int] = []
    deadline = time.monotonic() + RANKING_TIMEOUT_SECONDS
    with _playwright_context() as playwright:
        browser, context = launch_collection_browser(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.on("response", _ranking_callback(captured, failures))
            page.goto(RANKING_PAGE, wait_until="domcontentloaded", timeout=30_000)
            check_tiktok_login(context, page)
            page.mouse.move(620, 420)
            page.wait_for_timeout(350)
            page.mouse.wheel(0, 480)
            page.wait_for_timeout(650)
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
    deadline = time.monotonic() + EPISODE_TIMEOUT_SECONDS
    url = EPISODE_PAGE.format(drama_id=drama_id)
    with _playwright_context() as playwright:
        browser, context = launch_collection_browser(playwright)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.on("response", _episode_callback(captured, failures))
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            check_tiktok_login(context, page)
            page.mouse.move(620, 420)
            page.mouse.wheel(0, 480)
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

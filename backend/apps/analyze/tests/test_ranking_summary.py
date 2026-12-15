"""内网 TokDrama 榜单简介抓取模块单元测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.pipeline.p3_render import ranking_source
from core.config import settings

BASE_URL = "http://ranking.test"
# 部分用例会替换 ranking_source.httpx.Client，这里先固定真实类避免替身递归调用自己。
_Client = httpx.Client


@pytest.fixture(autouse=True)
def _isolated_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ranking_api_base", BASE_URL)
    monkeypatch.setattr(ranking_source, "_entries_cache", None)


def _mock_client(entries, *, status: int = 200, calls: list[str] | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/rankings/latest"
        assert request.url.params["source"] == "tiktok"
        if calls is not None:
            calls.append(str(request.url))
        return httpx.Response(status, json={"entries": entries})

    return _Client(transport=httpx.MockTransport(handler))


def _timeout_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timeout", request=request)

    return _Client(transport=httpx.MockTransport(handler))


def test_exact_match_prefers_chinese_description() -> None:
    entries = [
        {"title": "Other Show", "description": "other"},
        {
            "title": "  Love Story  ",
            "description": "English synopsis",
            "cn": {"description_zh": "中文简介"},
        },
    ]

    summary = ranking_source.fetch_series_summary("love story", client=_mock_client(entries))

    assert summary == "中文简介"


def test_contains_match_when_report_title_is_longer() -> None:
    entries = [{"title": "The CEO's Secret Bride", "description": "英文简介"}]

    summary = ranking_source.fetch_series_summary(
        "TikTok 热播：The CEO's Secret Bride 第 1 集", client=_mock_client(entries)
    )

    assert summary == "英文简介"


def test_contains_match_when_entry_title_is_longer() -> None:
    entries = [
        {"title": "The CEO's Secret Bride（全集）", "cn": {"description_zh": "中文简介"}}
    ]

    summary = ranking_source.fetch_series_summary(
        "The CEO's Secret Bride", client=_mock_client(entries)
    )

    assert summary == "中文简介"


def test_unmatched_title_returns_none() -> None:
    entries = [{"title": "Another Drama", "cn": {"description_zh": "别的剧"}}]

    assert ranking_source.fetch_series_summary("不存在的剧", client=_mock_client(entries)) is None


def test_falls_back_to_raw_description() -> None:
    entries = [{"title": "无中文简介", "description": "  Original synopsis  "}]

    summary = ranking_source.fetch_series_summary("无中文简介", client=_mock_client(entries))

    assert summary == "Original synopsis"


def test_timeout_returns_none() -> None:
    with _timeout_client() as client:
        assert ranking_source.fetch_series_summary("任意剧名", client=client) is None


def test_http_error_returns_none() -> None:
    assert (
        ranking_source.fetch_series_summary(
            "任意剧名", client=_mock_client([], status=503)
        )
        is None
    )


def test_long_summary_is_clipped_and_flattened() -> None:
    entries = [
        {
            "title": "长简介剧",
            "cn": {"description_zh": "第一段\n\n" + "字" * 700},
        }
    ]

    summary = ranking_source.fetch_series_summary("长简介剧", client=_mock_client(entries))

    assert summary is not None
    assert "\n" not in summary
    assert summary.startswith("第一段 字")
    assert summary.endswith("…")
    assert len(summary) == ranking_source.SUMMARY_MAX_CHARS + 1


def test_entries_are_cached_across_reports() -> None:
    calls: list[str] = []
    entries = [{"title": "缓存剧", "cn": {"description_zh": "缓存简介"}}]
    client = _mock_client(entries, calls=calls)

    assert ranking_source.fetch_series_summary("缓存剧", client=client) == "缓存简介"
    assert ranking_source.fetch_series_summary("缓存剧", client=client) == "缓存简介"
    assert len(calls) == 1


def test_fetch_ranking_entries_fills_rank_from_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ranking_source._entries_cache = None
    client = _mock_client(
        [
            {"title": "剧一", "rank": 7},
            {"title": "剧二"},
            {"title": "剧三", "rank": 2},
        ]
    )
    entries = ranking_source.fetch_ranking_entries(client=client)
    assert entries is not None
    assert [entry["rank"] for entry in entries] == [7, 2, 2]


def test_fetch_ranking_entries_none_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ranking_source._entries_cache = None
    assert ranking_source.fetch_ranking_entries(client=_timeout_client()) is None

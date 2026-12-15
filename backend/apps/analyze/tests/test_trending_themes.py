"""热播榜题材中文映射的离线测试。"""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import trending as trending_api
from apps.analyze.trending import scraper
from apps.analyze.trending.themes_zh import THEMES_ZH, translate_theme, translate_themes


def _ranking_payload() -> dict:
    return {
        "dramaList": [
            {
                "dramaID": 1,
                "dramaName": "测试短剧",
                "numVideos": 10,
                "numWatched": "1000",
                "themes": [
                    {"tagVal": "Mistaken Identities"},
                    {"tagVal": "Unknown New Theme"},
                ],
                "cover": {"urlList": []},
                "author": {"user": {"nickname": "作者"}},
                "firstEpisodeItemInfo": {"id": 9, "author": {"uniqueId": "author"}},
            }
        ]
    }


def test_theme_mapping_is_case_insensitive() -> None:
    assert translate_theme("Mistaken Identities") == "身份误会"
    assert translate_theme("revenge") == "复仇"
    assert translate_theme("  Rags to Riches  ") == "草根逆袭"
    assert translate_theme("Family Feud") == "家族恩怨"
    assert len(THEMES_ZH) >= 35


def test_theme_mapping_keeps_unknown_text() -> None:
    assert translate_theme("Brand New Theme") == "Brand New Theme"
    assert translate_themes(None) == []


def test_translate_themes_keeps_length_and_order() -> None:
    themes = ["Revenge", "Unknown New Theme", "Vampire"]
    translated = translate_themes(themes)
    assert len(translated) == len(themes)
    assert translated == ["复仇", "Unknown New Theme", "吸血鬼"]


def test_parse_ranking_adds_themes_zh() -> None:
    item = scraper._parse_ranking(_ranking_payload())[0]
    assert item["themes"] == ["Mistaken Identities", "Unknown New Theme"]
    assert item["themes_zh"] == ["身份误会", "Unknown New Theme"]


def test_ranking_api_returns_themes_zh(monkeypatch) -> None:
    def fake_fetch_ranking(*, refresh: bool = False) -> dict:
        return {
            "fetched_at": "2026-12-04T00:00:00+00:00",
            "updated_label": None,
            "from_cache": False,
            "items": scraper._parse_ranking(_ranking_payload()),
        }

    monkeypatch.setattr(trending_api, "fetch_ranking", fake_fetch_ranking)
    app = FastAPI()
    app.include_router(trending_api.router)
    response = TestClient(app).get("/api/trending/shortdrama")

    assert response.status_code == 200
    assert response.json()["items"][0]["themes_zh"] == ["身份误会", "Unknown New Theme"]

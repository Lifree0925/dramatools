"""爆款库 FTS5 trigram 检索：写入、重发布替换、删除与短词回退。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import reports as reports_mod
from apps.analyze.models.card import Card
from apps.analyze.models.hook import Hook
from apps.analyze.models.show import Show
from apps.analyze.services.show_fts import drop_show_fts, search_show_ids, sync_show_fts
from core.config import settings
from core.database import Base, get_db, make_engine


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'show_fts.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)


def _client(engine, *routers) -> TestClient:
    app = FastAPI()
    for router in routers:
        app.include_router(router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_search_by_title_hooks_cards(session_factory) -> None:
    with session_factory() as db:
        sync_show_fts(db, 1, "霸总归来", "某账号", ["情感未决"], [{"who": "复仇千金"}])
        db.commit()

        assert search_show_ids(db, "霸总归来") == [1]
        # trigram 需要 ≥3 字，2 字类别（如「危机」）只能走 LIKE 回退
        assert search_show_ids(db, "情感未决") == [1]
        assert search_show_ids(db, "复仇千金") == [1]
        assert search_show_ids(db, "不存在的词") == []


def test_short_keyword_falls_back_to_like(session_factory) -> None:
    with session_factory() as db:
        show = Show(title="霸总归来", review_status="approved")
        db.add(show)
        db.flush()
        db.add(Hook(show_id=show.id, ep=1, category="危机", strength=3))
        db.add(
            Card(show_id=show.id, layer="L2", data_json={"who": "复仇千金"})
        )
        sync_show_fts(
            db, show.id, show.title, "", ["危机"], [{"who": "复仇千金"}]
        )
        db.commit()

        # 2 字短词 trigram 索引不到，走 LIKE 三路扫描
        assert show.id in reports_mod._search_show_ids(db, "复仇")
        # 3 字及以上走 FTS
        assert show.id in reports_mod._search_show_ids(db, "霸总归")


def test_resync_replaces_stale_content(session_factory) -> None:
    with session_factory() as db:
        sync_show_fts(db, 1, "标题", "", [], [{"who": "旧内容词"}])
        sync_show_fts(db, 1, "标题", "", [], [{"who": "新内容词"}])
        db.commit()

        assert search_show_ids(db, "旧内容词") == []
        assert search_show_ids(db, "新内容词") == [1]


def test_drop_removes_from_index(session_factory) -> None:
    with session_factory() as db:
        sync_show_fts(db, 1, "霸总归来", "", ["情感未决"], [])
        db.commit()
        assert search_show_ids(db, "霸总归来") == [1]

        drop_show_fts(db, 1)
        db.commit()
        assert search_show_ids(db, "霸总归来") == []
        assert search_show_ids(db, "情感未决") == []


def test_special_characters_no_crash(session_factory) -> None:
    with session_factory() as db:
        sync_show_fts(db, 1, "霸总归来", "", [], [{"who": "复仇千金"}])
        db.commit()

        assert search_show_ids(db, "!!!") == []
        assert search_show_ids(db, '复仇"千金') == []
        # 特殊字符查询被兜底后连接仍可继续使用
        assert search_show_ids(db, "霸总归来") == [1]


def test_reject_show_endpoint_drops_fts(engine, session_factory) -> None:
    with session_factory() as db:
        show = Show(title="待审报告", review_status="approved")
        db.add(show)
        db.commit()
        db.refresh(show)
        show_id = show.id
        sync_show_fts(db, show_id, show.title, "", [], [])
        db.commit()
        assert search_show_ids(db, "待审报告") == [show_id]

    response = _client(engine, reports_mod.router).post(
        f"/api/shows/{show_id}/reject"
    )

    assert response.status_code == 204
    with session_factory() as db:
        assert search_show_ids(db, "待审报告") == []

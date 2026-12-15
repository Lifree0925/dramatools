"""报告导出接口：md / txt / docx 三种格式与文件名清洗。"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import core.models  # noqa: F401  # 注册全部表，Show 的外键才能建表
from apps.analyze.api import reports as reports_api
from apps.analyze.models.card import Card
from apps.analyze.models.show import Show
from core.database import Base, get_db, make_engine

REPORT_MARKDOWN = """# 《测试剧》拆解报告

```dt-chart
{"version": 1, "eps": [{"ep": 1, "valence": -2}]}
```

## 爆款定位

- **情绪内核**：压抑后的爆发
- `钩子`：反转

## 全剧结构

| 集段 | 阶段 |
| :--- | ---: |
| EP1-2 | 定调 |

1. 第一步
2. 第二步
"""


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'report_export.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(reports_api.router)

    def _override_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _seed_show(
    engine, title: str = "测试剧", report_md: str = REPORT_MARKDOWN
) -> int:
    with Session(engine) as session:
        show = Show(
            title=title, report_md=report_md, review_status="approved"
        )
        session.add(show)
        session.commit()
        session.refresh(show)
        return show.id


def _export(client: TestClient, show_id: int, fmt: str) -> tuple[int, dict]:
    response = client.get(f"/api/shows/{show_id}/export/{fmt}")
    return response.status_code, response.json()


def test_export_three_formats(engine) -> None:
    show_id = _seed_show(engine)
    client = _client(engine)

    for fmt in ("md", "txt", "docx"):
        status, body = _export(client, show_id, fmt)
        assert status == 200
        assert set(body) == {"filename", "content_base64"}
        assert body["filename"] == f"测试剧.{fmt}"
        content = base64.b64decode(body["content_base64"])
        if fmt == "md":
            assert content.decode("utf-8") == REPORT_MARKDOWN
        elif fmt == "txt":
            text = content.decode("utf-8")
            assert "##" not in text
            assert "```" not in text
            assert "dt-chart" not in text
            assert "**" not in text
            assert "`" not in text
            # 表格单元格用制表符连接，表头分隔行被丢弃
            assert "集段\t阶段" in text
            assert ":---" not in text
            # 标题去掉井号，列表统一短横线，编号列表也改为短横线
            assert "爆款定位" in text
            assert "- 情绪内核：压抑后的爆发" in text
            assert "- 第二步" in text
        else:
            assert content.startswith(b"PK")


def test_get_show_returns_engines(engine) -> None:
    """报告详情返回 L4 引擎分类标签，项目页任务卡据此展示。"""
    show_id = _seed_show(engine)
    with Session(engine) as session:
        session.add(
            Card(
                show_id=show_id,
                layer="L4",
                card_index=0,
                data_json={"engines": [{"engine": "逆袭"}, {"engine": "复仇"}]},
            )
        )
        session.commit()
    client = _client(engine)
    response = client.get(f"/api/shows/{show_id}")
    assert response.status_code == 200
    assert response.json()["engines"] == ["逆袭", "复仇"]


def test_export_unknown_format_returns_422(engine) -> None:
    show_id = _seed_show(engine)
    client = _client(engine)
    response = client.get(f"/api/shows/{show_id}/export/pdf")
    assert response.status_code == 422


def test_export_missing_report_returns_404(engine) -> None:
    empty_id = _seed_show(engine, title="空报告", report_md="")
    client = _client(engine)
    assert client.get("/api/shows/9999/export/md").status_code == 404
    assert client.get(f"/api/shows/{empty_id}/export/md").status_code == 404


def test_export_filename_sanitizes_windows_chars(engine) -> None:
    invalid_title = _seed_show(engine, title='爆款/剧*名?"<>|')
    blank_title = _seed_show(engine, title="   ")
    client = _client(engine)

    _, body = _export(client, invalid_title, "txt")
    assert body["filename"].endswith(".txt")
    assert not any(char in body["filename"] for char in '\\/:*?"<>|')

    _, body = _export(client, blank_title, "docx")
    assert body["filename"] == "拆解报告.docx"

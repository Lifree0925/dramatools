"""S5a P3/P4 单测：报告渲染、爆款库入库与检索。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.analyze.api import reports as reports_api
from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.show import Show
from apps.analyze.models.template import Template
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p3_render.render import render_report
from apps.analyze.pipeline.p4_library.library import build_show
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.task import Task


@pytest.fixture(autouse=True)
def _offline_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    # 报告渲染单测不依赖内网榜单，简介走元数据/「未公开」兜底。
    monkeypatch.setattr(settings, "ranking_api_base", "")


# ---------- 构造卡片与视频 ----------


def _evidence(
    ep: int = 1,
    t: tuple[float, float] = (0.0, 4.0),
    frames: list[str] | None = None,
) -> dict:
    return {
        "ep": ep,
        "t": [t[0], t[1]],
        "frames": ["ep1_s1_0.jpg"] if frames is None else frames,
    }


def _video(video_id: int = 1, title: str = "冰球队长与书呆子女孩") -> SimpleNamespace:
    return SimpleNamespace(
        id=video_id,
        title=title,
        meta_json={"author": "@afterdarkdramas"},
        duration_s=54.753,
    )


def _meta() -> dict:
    return {
        "title": "冰球队长与书呆子女孩",
        "author": "@afterdarkdramas",
        "duration_s": 54.753,
        "subtitle_sources": ["asr"],
        "asr_pending_review": True,
        "coverage_level": "high",
        "ep": 1,
    }


def _cards(*, invalid_entries: bool = False, with_l1: bool = True) -> dict:
    beats = [
        {
            "seq": 1,
            "summary": "角色A把真相说了一半。",
            "scene_refs": ["EP1-S1"],
            "t": [0.0, 4.0],
        },
        {
            "seq": 2,
            "summary": "角色B误会后摔门离开。",
            "scene_refs": ["EP1-S2"],
            "t": [4.0, 8.0],
        },
    ]
    if invalid_entries:
        beats.append(
            {
                "seq": 3,
                "summary": "无时间引用的编造结论。",
                "scene_refs": [],
                "t": [8.0, 2.0],
            }
        )

    debts = [
        {
            "content": "角色B误以为角色A背叛",
            "established_at": {"ep": 1, "t": 6.0},
            "witnesses": ["角色C"],
            "escalations": [{"content": "证据被角色C看见", "ep": 1, "t": 7.0}],
            "expected_payoff_episode": None,
        }
    ]
    if invalid_entries:
        debts.append({"content": "无立债时间的债务条目。", "witnesses": []})

    checklist = [
        {
            "q_no": 9,
            "question": "集末钩子怎么留",
            "answer": "在误会最深处切断，留一个未解释的画面。",
            "evidence": _evidence(t=(7.0, 8.0)),
        }
    ]
    if invalid_entries:
        checklist.append(
            {
                "q_no": 10,
                "question": "下一集怎么接",
                "answer": "缺引用的下一集接法。",
                "evidence": None,
            }
        )

    cards = {
        "l2": {
            "ep": 1,
            "beats": beats,
            "ep_function": "定调",
            "emotion": {
                "valence": -2,
                "intensity": 4,
                "reason": "角色B误会角色A，愤怒离场。",
            },
            "ending_hook": {
                "category": "危机",
                "strength": 4,
                "evidence": _evidence(t=(7.0, 8.0)),
            },
            "debt_sugar_net": {
                "type": "debt",
                "content": "角色B误以为角色A背叛，愤怒离场",
                "public_witness": True,
                "evidence": _evidence(t=(5.0, 6.0)),
            },
            "reversal_count": 1,
            "reversal_positions": [2],
            "conflict": False,
        },
        "l3": {
            "debts": debts,
            "info_gaps": [
                {
                    "who_knows_what": "观众知道角色A没背叛，角色B不知道",
                    "when": {"ep": 1, "t": 3.0},
                    "audience_knows_more": True,
                }
            ],
            "villain_escalations": [],
            "victory_rhythm": [],
            "partial": True,
        },
        "l4": {
            "engines": [{"engine": "逆袭", "evidence_eps": [1]}],
            "hook_analysis": {
                "per_episode": [{"ep": 1, "category": "危机", "strength": 4}],
                "intensity_curve_note": "单集以误会危机收尾，强度 4。",
            },
            "hook_distribution": {"危机": 1},
            "hook_distribution_note": "单集样本，分布统计需多集",
            "borrow_checklist": checklist,
            "partial": True,
        },
    }
    if with_l1:
        cards["l1"] = {
            "video_id": 1,
            "ep": 1,
            "cards": [
                {
                    "scene_id": "EP1-S1",
                    "who": ["角色A"],
                    "location": "客厅/白天",
                    "physical_action": "角色A站在门边",
                    "emotion": ["紧张"],
                    "wardrobe_props": ["红色外套"],
                    "shot_type": "中景",
                    "on_screen_text": {},
                    "review": False,
                    "evidence": _evidence(),
                }
            ],
            "skipped": False,
            "skip_reason": "",
            "warnings": [],
        }
    return cards


# ---------- P3 渲染 ----------


def test_render_report_contains_required_writer_sections() -> None:
    report = render_report(_video(), _cards(), _meta(), True)

    assert report.startswith("# 《冰球队长与书呆子女孩》拆解报告")
    for section in (
        "爆款定位",
        "全剧结构骨架",
        "反转清单",
        "人物与关系",
        "冲突升级节奏",
        "悬念与信息差",
        "情绪推进",
        "钩子设计",
        "可借鉴的创作手法",
    ):
        assert f"## {section}" in report
    # v3 不再产出数据卡、逐集节拍表与内部口径说明
    for removed in (
        "数据卡",
        "逐集节拍表",
        "一页结论",
        "钩子统计",
        "质量声明",
        "程序化结论",
        "口径说明",
    ):
        assert f"## {removed}" not in report
        assert f"**{removed}**" not in report

    # 情绪趋势图数据块与反转清单（节拍摘要映射）都要落成行
    assert "```dt-chart" in report
    assert '"derived":false' in report
    assert "| EP1 | B2 | 角色B误会后摔门离开。 |" in report
    # 情绪推进用集号定位，不带秒数
    assert "| 角色B误以为角色A背叛 | EP1 | EP1 证据被角色C看见 | 未定 |" in report
    # 钩子设计：类型/强度/集末最后一拍
    assert "| EP1 | 危机 | 4/5 | 角色B误会后摔门离开。 |" in report
    assert "9. **集末钩子怎么留**：在误会最深处切断，留一个未解释的画面。（EP1）" in report

    # 编剧报告不出现帧文件名与秒级引用
    assert "ep1_s1_0.jpg" not in report
    assert "帧：" not in report


def test_render_report_without_l1_has_no_frame_references() -> None:
    report = render_report(_video(), _cards(with_l1=False), _meta(), True)
    # 画面未启用时报告照常产出，也不会出现帧文件
    assert "## 反转清单" in report
    assert ".jpg" not in report
    assert "帧：" not in report


def test_render_report_drops_invalid_evidence_silently() -> None:
    cards = _cards(invalid_entries=True)
    # 结尾钩子也去掉证据：应从钩子设计里消失
    cards["l2"]["ending_hook"]["evidence"] = None

    report = render_report(_video(), cards, _meta(), True)

    assert "无时间引用的编造结论。" not in report
    assert "无立债时间的债务条目。" not in report
    assert "缺引用的下一集接法。" not in report
    # 剔除原因属于内部口径，不写进编剧报告
    assert "已剔除" not in report
    assert "另有" not in report


# ---------- P4 入库 ----------


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'p3p4.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _add_video(session: Session, video_id: int, title: str) -> Video:
    video = Video(
        id=video_id,
        title=title,
        meta_json={"author": "@afterdarkdramas"},
        duration_s=54.753,
    )
    session.add(video)
    session.commit()
    return video


def test_build_show_extracts_hooks_debts_and_is_idempotent(engine) -> None:
    with Session(engine) as session:
        video = _add_video(session, 1, "冰球队长与书呆子女孩")
        task = Task(video_id=video.id, status="done", stage="done")
        session.add(task)
        session.flush()
        show = build_show(video, _cards(), "revision-1", session, task_id=task.id)

        assert show.video_id == 1
        assert show.title == "冰球队长与书呆子女孩"
        assert show.account == "@afterdarkdramas"
        assert show.partial is True
        assert show.template_version == "v3"
        assert session.scalar(select(func.count()).select_from(Show)) == 1
        assert session.scalar(select(func.count()).select_from(Template)) == 1

        hook = session.scalars(select(Hook)).one()
        assert (hook.ep, hook.category, hook.strength) == (1, "危机", 4)

        debt = session.scalars(select(Debt)).one()
        assert debt.content == "角色B误以为角色A背叛"
        assert "EP1" in debt.established_at and "6" in debt.established_at
        assert debt.witnesses_json == ["角色C"]
        assert debt.expected_payoff_episode is None

        # L1 一张场景卡 + L2/L3/L4 各一行
        assert session.scalar(select(func.count()).select_from(Card)) == 4

        show_id = show.id
        rebuilt = build_show(video, _cards(), "revision-2", session, task_id=task.id)
        assert rebuilt.id == show_id
        assert session.scalar(select(func.count()).select_from(Show)) == 1
        assert session.scalar(select(func.count()).select_from(Hook)) == 1
        assert session.scalar(select(func.count()).select_from(Debt)) == 1
        assert session.scalar(select(func.count()).select_from(Card)) == 4
        session.refresh(rebuilt)
        assert rebuilt.report_md == "revision-2"


# ---------- 检索与接口 ----------


def _client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(reports_api.router)

    def _override_db():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_show_search_matches_title_hook_and_card_text(engine) -> None:
    with Session(engine) as session:
        video_1 = _add_video(session, 1, "冰球队长与书呆子女孩")
        video_2 = _add_video(session, 2, "都市复仇短剧")
        first_task = Task(video_id=video_1.id, status="done", stage="done")
        second_task = Task(video_id=video_2.id, status="done", stage="done", review_json={"items": [{"id": "one"}]})
        session.add_all([first_task, second_task])
        session.flush()
        build_show(video_1, _cards(), "report-1", session, task_id=first_task.id)

        cards_2 = _cards()
        cards_2["l2"]["ending_hook"]["category"] = "反转"
        cards_2["l2"]["beats"][0]["summary"] = "秘密孩子身份曝光。"
        build_show(video_2, cards_2, "report-2", session, task_id=second_task.id)
        second_task_id = second_task.id

    client = _client(engine)
    rows = client.get("/api/shows", params={"status": "all"}).json()
    assert [row["title"] for row in rows] == ["都市复仇短剧", "冰球队长与书呆子女孩"]
    first = rows[0]
    assert set(first) == {
        "id",
        "title",
        "account",
        "project_id",
        "video_id",
        "partial",
        "review_status",
        "hook_categories",
        "engines",
        "created_at",
    }
    assert first["project_id"] is None
    assert first["review_status"] == "approved"
    assert first["hook_categories"] == ["反转"]
    assert first["engines"] == ["逆袭"]
    assert isinstance(first["created_at"], str)

    assert [
        row["title"]
        for row in client.get(
            "/api/shows", params={"q": "冰球", "status": "all"}
        ).json()
    ] == ["冰球队长与书呆子女孩"]
    # 「反转」是第二部剧的钩子分类，同时写在它的卡片文本里
    assert [
        row["title"]
        for row in client.get(
            "/api/shows", params={"q": "反转", "status": "all"}
        ).json()
    ] == ["都市复仇短剧"]
    # 「真相说了一半」只出现在第一部的卡片文本，命中说明 SQLite LIKE 能读中文原文
    assert [
        row["title"]
        for row in client.get(
            "/api/shows", params={"q": "真相说了一半", "status": "all"}
        ).json()
    ] == ["冰球队长与书呆子女孩"]
    assert (
        client.get(
            "/api/shows", params={"q": "完全不存在的关键词", "status": "all"}
        ).json()
        == []
    )

    detail = client.get(f"/api/shows/{first['id']}").json()
    assert detail["report"] == "report-2"
    assert detail["task_id"] == second_task_id
    assert detail["has_review"] is True
    assert detail["meta"]["account"] == "@afterdarkdramas"
    assert client.get("/api/shows/9999").status_code == 404


def test_generate_report_points_to_waiting_task(engine) -> None:
    with Session(engine) as session:
        video = _add_video(session, 1, "冰球队长与书呆子女孩")
        task = Task(video_id=video.id, status="waiting", stage="awaiting_report_review")
        session.add(task)
        session.commit()
        task_id = task.id

    client = _client(engine)
    response = client.post("/api/videos/1/report")
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "task_id": task_id, "message": "报告须在拆解任务中审核通过后生成",
    }
    with Session(engine) as session:
        assert session.scalar(select(Show)) is None


def test_generate_report_without_review_task_returns_409(engine) -> None:
    with Session(engine) as session:
        _add_video(session, 1, "冰球队长与书呆子女孩")

    response = _client(engine).post("/api/videos/1/report")
    assert response.status_code == 409
    assert response.json()["detail"]["task_id"] is None


def test_generate_report_missing_video_returns_404(engine) -> None:
    client = _client(engine)
    response = client.post("/api/videos/999/report")
    assert response.status_code == 404
    assert response.json()["detail"] == "视频不存在"

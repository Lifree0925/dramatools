"""爆款库报告列表、详情、检索及旧接口兼容。"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import Text, cast, delete, or_, select
from sqlalchemy.orm import Session

from apps.analyze.models.card import Card
from apps.analyze.models.debt import Debt
from apps.analyze.models.hook import Hook
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.pipeline.hook_categories import HOOK_CATEGORIES
from apps.analyze.services.report_export import build_report_export
from apps.analyze.services.show_fts import drop_show_fts, search_show_ids
from apps.analyze.services.task_review import prune_review_media
from core.database import get_db
from core.models.task import Task

router = APIRouter(tags=["reports"])

_HOOK_ORDER = {category: index for index, category in enumerate(HOOK_CATEGORIES)}


def _review_required(task_id: int | None) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"task_id": task_id, "message": "报告须在拆解任务中审核通过后生成"},
    )


def _like_pattern(keyword: str) -> str:
    escaped = (
        keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def _search_show_ids(db: Session, keyword: str) -> list[int]:
    if len(keyword) >= 3:
        # FTS5 trigram 只索引 ≥3 字序列，1-2 字中文短词命中不了，保留 LIKE
        return search_show_ids(db, keyword)
    pattern = _like_pattern(keyword)
    ids: set[int] = set(
        db.execute(
            select(Show.id).where(
                or_(
                    Show.title.like(pattern, escape="\\"),
                    Show.account.like(pattern, escape="\\"),
                )
            )
        ).scalars()
    )
    ids.update(
        db.execute(
            select(Hook.show_id).where(Hook.category.like(pattern, escape="\\"))
        ).scalars()
    )
    # cards.data_json 以 UTF-8 原文存 JSON（见 models/card.py），中文可直接 LIKE。
    ids.update(
        db.execute(
            select(Card.show_id).where(
                cast(Card.data_json, Text).like(pattern, escape="\\")
            )
        ).scalars()
    )
    return sorted(ids)


def _hooks_by_show(db: Session, show_ids: list[int]) -> dict[int, list[str]]:
    buckets: dict[int, list[str]] = {show_id: [] for show_id in show_ids}
    if not show_ids:
        return buckets
    rows = db.execute(
        select(Hook.show_id, Hook.category)
        .where(Hook.show_id.in_(show_ids))
        .distinct()
    ).all()
    for show_id, category in rows:
        if category in _HOOK_ORDER and category not in buckets[show_id]:
            buckets[show_id].append(category)
    for categories in buckets.values():
        categories.sort(key=lambda category: _HOOK_ORDER[category])
    return buckets


def _engines_by_show(db: Session, show_ids: list[int]) -> dict[int, list[str]]:
    buckets: dict[int, list[str]] = {show_id: [] for show_id in show_ids}
    if not show_ids:
        return buckets
    rows = db.execute(
        select(Card.show_id, Card.data_json).where(
            Card.show_id.in_(show_ids), Card.layer == "L4"
        )
    ).all()
    for show_id, data in rows:
        if not isinstance(data, dict):
            continue
        for item in data.get("engines") or []:
            if not isinstance(item, dict):
                continue
            engine = str(item.get("engine") or "").strip()
            if engine and engine not in buckets[show_id]:
                buckets[show_id].append(engine)
    return buckets


def _summary(show: Show, hook_categories: list[str], engines: list[str]) -> dict:
    return {
        "id": show.id,
        "title": show.title,
        "account": show.account,
        # 单集报告为 NULL；项目报告用它区分归属与前端跳转
        "project_id": show.project_id,
        "video_id": show.video_id,
        "partial": bool(show.partial),
        "review_status": show.review_status,
        "hook_categories": hook_categories,
        "engines": engines,
        "created_at": show.created_at,
    }


@router.post("/api/videos/{video_id}/report")
def generate_report(video_id: int, db: Session = Depends(get_db)) -> dict:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在")

    task_id = db.scalar(
        select(Task.id)
        .where(Task.video_id == video_id, Task.stage == "awaiting_report_review")
        .order_by(Task.id.desc())
        .limit(1)
    )
    raise _review_required(task_id)


@router.get("/api/shows")
def list_shows(
    q: str | None = None, status: str = "approved", db: Session = Depends(get_db)
) -> list[dict]:
    if status not in ("approved", "pending", "all"):
        raise HTTPException(
            status_code=422, detail="status 只能是 approved、pending 或 all"
        )
    if status == "pending":
        return []
    keyword = (q or "").strip()
    statement = select(Show).where(Show.review_status == "approved")
    if keyword:
        show_ids = _search_show_ids(db, keyword)
        if not show_ids:
            return []
        statement = statement.where(Show.id.in_(show_ids))
    shows = list(db.execute(statement.order_by(Show.id.desc())).scalars())
    show_ids = [show.id for show in shows]
    hooks = _hooks_by_show(db, show_ids)
    engines = _engines_by_show(db, show_ids)
    return [
        _summary(show, hooks.get(show.id, []), engines.get(show.id, []))
        for show in shows
    ]


@router.get("/api/shows/{show_id}")
def get_show(show_id: int, db: Session = Depends(get_db)) -> dict:
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="爆款库记录不存在")
    if show.review_status != "approved":
        raise _review_required(show.task_id)
    task = db.get(Task, show.task_id) if show.task_id is not None else None
    review = task.review_json if task is not None else None
    return {
        "id": show.id,
        "task_id": show.review_task_id or show.task_id,
        "video_id": show.video_id,
        "has_review": bool(isinstance(review, dict) and review.get("items")),
        "title": show.title,
        "account": show.account,
        "project_id": show.project_id,
        "meta": show.meta_json if isinstance(show.meta_json, dict) else {},
        "partial": bool(show.partial),
        "review_status": show.review_status,
        # 任务卡要展示报告分类标签，与列表接口保持一致
        "engines": _engines_by_show(db, [show.id]).get(show.id, []),
        "report": show.report_md,
        "created_at": show.created_at,
    }


@router.get("/api/shows/{show_id}/export/{fmt}")
def export_show_report(
    show_id: int,
    fmt: Literal["md", "txt", "docx"],
    db: Session = Depends(get_db),
) -> dict[str, str]:
    show = db.get(Show, show_id)
    if show is None or not show.report_md.strip():
        raise HTTPException(status_code=404, detail="报告不存在")
    return build_report_export(show.title, show.report_md, fmt)


@router.post("/api/shows/{show_id}/approve")
def approve_show(show_id: int, db: Session = Depends(get_db)) -> dict:
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="爆款库记录不存在")

    # 幂等：重复审核通过不报错，前端双击或重试都安全
    if show.review_status != "approved":
        raise _review_required(show.task_id)
    return {"id": show.id, "review_status": "approved"}


@router.post("/api/shows/{show_id}/reject", status_code=204)
def reject_show(show_id: int, db: Session = Depends(get_db)) -> Response:
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="爆款库记录不存在")

    if show.review_status != "approved":
        raise _review_required(show.task_id)

    # 模型没有定义 relationship cascade，这里显式清理从属行，避免残留孤儿数据
    db.execute(delete(Card).where(Card.show_id == show.id))
    db.execute(delete(Hook).where(Hook.show_id == show.id))
    db.execute(delete(Debt).where(Debt.show_id == show.id))
    db.delete(show)
    drop_show_fts(db, show.id)
    db.commit()
    prune_review_media(db)
    # work 目录产物保留，用户之后还能重新拆解生成报告
    return Response(status_code=204)

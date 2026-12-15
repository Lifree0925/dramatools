"""拆解任务接口：创建、列表、重试与取消。

路由只做参数校验与状态转换；真正的执行在 app/tasks/worker.py 的单 Worker
线程里。任务创建成功后 Worker 会被唤醒，前端轮询 /api/tasks 即可。
"""

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.services.task_review import prune_review_media
from core.database import get_db
from core.models.task import ACTIVE_TASK_STATUSES, Task
from core.mutex import analyze_guard
from core.tasks.snapshot import capture_model_snapshot
from core.tasks.worker import get_worker

router = APIRouter(tags=["tasks"])

STAGE_LABELS = {
    "preprocessing": "预处理",
    "voice_cards": "声音卡",
    "analyzing": "AI 拆解",
    "awaiting_review": "等待确认",
    "awaiting_report_review": "等待审核",
    "rendering": "渲染入库",
    "done": "完成",
    "failed": "失败",
    "canceled": "已取消",
}

def _release_project_if_idle(db: Session, task: Task) -> None:
    """取消/删除任务时兜底释放项目锁，避免项目永久显示 analyzing。"""
    if task.project_id is None:
        return
    project = db.get(Project, task.project_id)
    if project is not None and project.status == "analyzing":
        project.status = "ready"


class ResetTaskRequest(BaseModel):
    # 重新拆解：创建任务前清空既有预处理与卡片产物，真正从零开始
    reset: bool = False


_RETRYABLE_STATUSES = ("failed", "canceled")
# waiting 也是可取消状态：用户可能在确认锚点前改主意
_CANCELABLE_STATUSES = ("pending", "running", "waiting")
# 这些状态下任务仍在队列里、正在跑或在等确认，硬删除会让 Worker 悬空
_ACTIVE_TASK_STATUSES = ACTIVE_TASK_STATUSES
_DELETABLE_TASK_STATUSES = ("failed", "canceled")


def _task_item(task: Task, video_title: str | None, show_id: int | None = None) -> dict:
    return {
        "id": task.id,
        "video_id": task.video_id,
        "video_title": video_title or "",
        "project_id": task.project_id,
        "archived": bool(task.archived),
        # 任务完成入库后的报告 ID，前端据此直达报告详情页
        "show_id": show_id,
        "stage": task.stage,
        # 契约只保证六个 stage；未知值兜底原样返回，避免前端显示空白
        "stage_label": STAGE_LABELS.get(task.stage, task.stage),
        "progress": int(task.progress or 0),
        # 执行期实时明细，前端用于展示「Ep2/4 · L1 场景 5/8」这类文案
        "progress_detail": task.progress_detail_json or {},
        "status": task.status,
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _get_task(db: Session, task_id: int) -> Task:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.post("/api/videos/{video_id}/analyze-task", status_code=201)
def create_analyze_task(
    video_id: int,
    payload: ResetTaskRequest | None = None,
    db: Session = Depends(get_db),
) -> dict:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在")

    # 检查与落库必须原子：两个并发请求都能通过检查后，Worker 会跑两遍管线
    with analyze_guard(video.id, video.project_id):
        active = db.execute(
            select(Task.id)
            .where(
                # 项目任务也在写同一集的 cards 目录，必须互斥
                or_(
                    Task.video_id == video_id,
                    # video 无项目时 NULL == NULL 会被 SQL 判真；先要求任务行非空，
                    # 与 IS NOT NULL 恒假，避免误挡所有无项目视频
                    and_(
                        Task.project_id.is_not(None),
                        Task.project_id == video.project_id,
                    ),
                ),
                Task.status.in_(_ACTIVE_TASK_STATUSES),
            )
            .limit(1)
        ).scalar_one_or_none()
        if active is not None:
            raise HTTPException(status_code=409, detail="该视频已有进行中的拆解任务")

        if payload is not None and payload.reset:
            # 惰性导入：拆解管线不在启动链上
            from apps.analyze.pipeline.p2_analyze.analyze import reset_task_outputs

            reset_task_outputs([video_id])

        task = Task(
            video_id=video_id,
            status="pending",
            stage="preprocessing",
            progress=0,
            # 创建时固化配置；执行时即使设置页改了配置也按快照跑
            config_snapshot_json=capture_model_snapshot(db),
        )
        db.add(task)
        db.commit()
        db.refresh(task)

    get_worker().wake()
    return {"task_id": task.id}


@router.get("/api/tasks")
def list_tasks(archived: bool = False, db: Session = Depends(get_db)) -> list[dict]:
    rows = db.execute(
        select(Task, func.coalesce(Video.title, Project.title), Show.id)
        .join(Video, Video.id == Task.video_id, isouter=True)
        .join(Project, Project.id == Task.project_id, isouter=True)
        .join(
            Show,
            and_(
                Show.review_status == "approved",
                # 审核通过后任务保留为工作记录，正式报告的 task_id 已置空，
                # 需同时按 review_task_id 关联，列表才能直达报告。
                or_(
                    Show.task_id == Task.id,
                    Show.review_task_id == Task.id,
                ),
            ),
            isouter=True,
        )
        .where(Task.archived == archived)
        .order_by(Task.id.desc())
    ).all()
    return [_task_item(task, video_title, show_id) for task, video_title, show_id in rows]


@router.post("/api/tasks/{task_id}/archive")
def archive_task(task_id: int, db: Session = Depends(get_db)) -> dict:
    task = _get_task(db, task_id)
    if task.status != "done":
        raise HTTPException(status_code=409, detail="仅完成的任务可以归档")

    task.archived = True
    db.commit()
    return {"id": task.id, "archived": True}


@router.delete("/api/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, db: Session = Depends(get_db)) -> Response:
    task = _get_task(db, task_id)

    if task.archived or task.status in _DELETABLE_TASK_STATUSES:
        db.delete(task)
        # 同 cancel_task：删除悬挂任务时兜底释放项目锁
        _release_project_if_idle(db, task)
        db.commit()
        prune_review_media(db)
        return Response(status_code=204)
    if task.status in _ACTIVE_TASK_STATUSES:
        raise HTTPException(status_code=409, detail="进行中的任务不能删除")
    # done 且未归档：先归档再删除，避免误删成功任务的历史
    raise HTTPException(status_code=409, detail="完成的任务请先归档")


@router.post("/api/tasks/{task_id}/retry", status_code=201)
def retry_task(task_id: int, db: Session = Depends(get_db)) -> dict:
    task = _get_task(db, task_id)
    legacy_show_id = (task.review_json or {}).get("legacy_show_id")
    legacy_show = db.get(Show, legacy_show_id) if legacy_show_id is not None else None
    if legacy_show is not None and legacy_show.task_id == task.id:
        values = {
            "status": "waiting",
            "stage": "awaiting_report_review",
            "progress": 85,
            "progress_detail_json": {"phase": "awaiting_report_review", "message": "等待审核"},
        }
    else:
        old_snapshot = (
            task.config_snapshot_json
            if isinstance(task.config_snapshot_json, dict)
            else {}
        )
        snapshot = capture_model_snapshot(
            db,
            # 用户创建任务时选的 AI 审核模式属于任务语义，重试沿用旧选择；
            # 模型配置仍重新快照，保证补配模型后重试生效。
            auto_review=bool(old_snapshot.get("auto_review")),
        )
        values = {
            "status": "pending",
            "stage": "preprocessing",
            "progress": 0,
            "config_snapshot_json": snapshot,
            "review_json": None,
            # 全新重跑不带旧打回意见，避免历史修复指令干扰新一轮拆解
            "repair_json": None,
            "progress_detail_json": {},
        }

    # 用条件更新避免与 Worker 收尾/取消竞态：只有失败/已取消才能重置。
    # 重试是新的执行尝试，重新快照当前配置，用户补配模型后重试才有效。
    # stubs 把 Update.execute 推断为 Result；运行时是带 rowcount 的 CursorResult
    result = cast(
        CursorResult[Any],
        db.execute(
            update(Task)
            .where(Task.id == task_id, Task.status.in_(_RETRYABLE_STATUSES))
            .values(**values, error=None, updated_at=func.now())
        ),
    )
    db.commit()
    prune_review_media(db)
    if result.rowcount == 0:
        raise HTTPException(status_code=409, detail="仅失败或已取消的任务可以重试")

    get_worker().wake()
    return {"task_id": task_id}


@router.post("/api/tasks/{task_id}/continue")
def continue_task(task_id: int, db: Session = Depends(get_db)) -> dict:
    _get_task(db, task_id)

    # 条件更新同时兼任状态机校验：只有 Worker 已落库的 waiting 才能放行，
    # 避免重复点击或与取消操作竞态时把终态任务改回 running。
    result = cast(
        CursorResult[Any],
        db.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == "waiting", Task.stage == "awaiting_review")
            .values(status="running", stage="analyzing", updated_at=func.now())
        ),
    )
    db.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=409, detail="任务不在等待确认状态")

    return {"task_id": task_id, "status": "running", "stage": "analyzing"}


@router.post("/api/tasks/{task_id}/cancel")
def cancel_task(task_id: int, db: Session = Depends(get_db)) -> dict:
    task = _get_task(db, task_id)

    # 只标记不杀线程：Worker 在阶段边界看到 canceled 后自然停止。
    result = cast(
        CursorResult[Any],
        db.execute(
            update(Task)
            .where(Task.id == task_id, Task.status.in_(_CANCELABLE_STATUSES))
            .values(status="canceled", stage="canceled", updated_at=func.now())
        ),
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=409, detail="仅排队中或运行中的任务可以取消")
    # Worker 不在执行分支时（已崩溃/重启前取消）不会释放项目锁，这里兜底，
    # 避免项目永久显示 analyzing。
    _release_project_if_idle(db, task)
    db.commit()

    return {
        "task_id": task_id,
        "stage": "canceled",
        "stage_label": STAGE_LABELS["canceled"],
    }

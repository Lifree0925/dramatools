"""视频导入与查询接口。

端点全部用同步 def，FastAPI 会放进线程池执行；下载是分钟级同步 I/O，
不能占用事件循环。下载失败返回 502，但失败记录已落库，便于任务中心展示与重试。
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p0_download.downloader import (
    ImportInputError,
    LocalPathSource,
    UploadedFileSource,
    UrlSource,
    import_video,
)
from apps.analyze.services.task_review import prune_review_media
from core.config import settings
from core.database import get_db
from core.models.task import Task

router = APIRouter(tags=["videos"])

logger = logging.getLogger(__name__)

# waiting 也是任务未结束：此时删视频会让 Worker 恢复后找不到关联记录
_ACTIVE_TASK_STATUSES = ("pending", "running", "retrying", "waiting")


class ImportRequest(BaseModel):
    source_type: str = ""
    url: str | None = None
    local_path: str | None = None
    title: str | None = None


class ImportResponse(BaseModel):
    video_id: int
    title: str
    duration_s: float | None
    meta: dict


class VideoListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    source_type: str
    status: str
    duration_s: float | None
    created_at: datetime | None
    # 爆款库连续播放要按项目分组、按集号排序，列表直接给出归属
    project_id: int | None = None
    ep_no: int | None = None
    # 失败原因随列表返回，前端失败行无需再拉详情
    error: str | None = None


class VideoDetail(BaseModel):
    id: int
    title: str
    source_type: str
    source_url: str | None
    original_path: str | None
    file_path: str
    duration_s: float | None
    status: str
    error: str | None
    created_at: datetime | None
    meta: dict


class VideoEpUpdate(BaseModel):
    # None 表示清空集号（仍留在项目内）
    ep_no: int | None = None
    # 显式传 null 表示把视频移出项目（project_id 与 ep_no 一并清空）
    project_id: int | None = None


def _meta(video: Video) -> dict:
    return video.meta_json if isinstance(video.meta_json, dict) else {}


def _import_response(video: Video) -> ImportResponse:
    return ImportResponse(
        video_id=video.id,
        title=video.title,
        duration_s=video.duration_s,
        meta=_meta(video),
    )


def _failure_response(video: Video) -> JSONResponse:
    message = video.error or "视频导入失败。"
    return JSONResponse(
        status_code=502,
        content={"detail": message, "error": message, "video_id": video.id},
    )


def _input_error(message: str) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": message, "error": message})


@router.post("/api/import", response_model=ImportResponse)
def import_from_source(
    payload: ImportRequest, db: Session = Depends(get_db)
) -> ImportResponse | JSONResponse:
    source_type = (payload.source_type or "").strip().lower()
    try:
        if source_type == "url":
            url = (payload.url or "").strip()
            if not url:
                return _input_error("缺少视频链接 url。")
            video = import_video(UrlSource(url=url, title=payload.title), db)
        elif source_type == "local":
            local_path = (payload.local_path or "").strip()
            if not local_path:
                return _input_error("缺少本地文件路径 local_path。")
            video = import_video(
                LocalPathSource(path=local_path, title=payload.title), db
            )
        else:
            return _input_error("source_type 只能是 url 或 local。")
    except ImportInputError as exc:
        return _input_error(str(exc))

    if video.status == "failed":
        return _failure_response(video)
    return _import_response(video)


@router.post("/api/import/upload", response_model=ImportResponse)
def import_uploaded_file(
    file: UploadFile = File(...),
    title: str | None = Form(None),
    db: Session = Depends(get_db),
) -> ImportResponse | JSONResponse:
    if not file.filename:
        return _input_error("缺少上传文件名。")
    try:
        video = import_video(
            UploadedFileSource(
                filename=file.filename, fileobj=file.file, title=title
            ),
            db,
        )
    except ImportInputError as exc:
        return _input_error(str(exc))

    if video.status == "failed":
        return _failure_response(video)
    return _import_response(video)


@router.get("/api/videos", response_model=list[VideoListItem])
def list_videos(db: Session = Depends(get_db)) -> list[Video]:
    rows = db.execute(select(Video).order_by(Video.id.desc())).scalars().all()
    return list(rows)


@router.get("/api/videos/{video_id}", response_model=VideoDetail)
def get_video(video_id: int, db: Session = Depends(get_db)) -> VideoDetail:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在。")
    return VideoDetail(
        id=video.id,
        title=video.title,
        source_type=video.source_type,
        source_url=video.source_url,
        original_path=video.original_path,
        file_path=video.file_path,
        duration_s=video.duration_s,
        status=video.status,
        error=video.error,
        created_at=video.created_at,
        meta=_meta(video),
    )


@router.patch("/api/videos/{video_id}")
def update_video_ep(
    video_id: int, payload: VideoEpUpdate, db: Session = Depends(get_db)
) -> dict:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在。")

    # 显式传 project_id=null 表示移出项目；其余空 body 视为无操作。
    if "project_id" in payload.model_fields_set and payload.project_id is None:
        # 项目任务运行中移出集会让任务中途少集（失败或静默缺集），先拒绝
        if video.project_id is not None:
            active = db.execute(
                select(Task.id)
                .where(
                    Task.project_id == video.project_id,
                    Task.status.in_(_ACTIVE_TASK_STATUSES),
                )
                .limit(1)
            ).scalar_one_or_none()
            if active is not None:
                raise HTTPException(
                    status_code=409, detail="项目有进行中的拆解任务，无法移出视频"
                )
        video.project_id = None
        video.ep_no = None
        db.commit()
        db.refresh(video)
        return {"id": video.id, "project_id": None, "ep_no": None}

    # 只处理显式传入的 ep_no；空 body 视为无操作，便于前端复用同一端点。
    if "ep_no" in payload.model_fields_set:
        ep_no = payload.ep_no
        if ep_no is not None:
            if video.project_id is None:
                raise HTTPException(
                    status_code=422, detail="视频未加入项目，无法设置集号"
                )
            if not 1 <= ep_no <= 10:
                raise HTTPException(status_code=422, detail="集号必须在 1-10 之间")
            conflict = db.execute(
                select(Video.id)
                .where(
                    Video.project_id == video.project_id,
                    Video.ep_no == ep_no,
                    Video.id != video.id,
                )
                .limit(1)
            ).scalar_one_or_none()
            if conflict is not None:
                raise HTTPException(status_code=422, detail="集号已占用")
        video.ep_no = ep_no
        db.commit()
        db.refresh(video)

    return {"id": video.id, "project_id": video.project_id, "ep_no": video.ep_no}


def _remove_video_file(raw_path: str | None) -> None:
    """删除视频文件；路径为空或文件不存在都不算错误。"""
    if not raw_path:
        return
    path = Path(raw_path)
    if not path.is_file():
        # 兼容历史记录中相对 data_dir 的路径写法
        candidate = settings.data_dir / path
        if candidate.is_file():
            path = candidate
    try:
        resolved_path = path.resolve()
        if not resolved_path.is_relative_to((settings.data_dir / "videos").resolve()):
            return
        path = resolved_path
    except OSError:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("视频文件删除失败（%s）：%s", path, exc)


def _remove_work_dir(video_id: int) -> None:
    """删除预处理产物目录；目录不存在不算错误。"""
    path = (settings.data_dir / "work" / str(video_id)).resolve()
    if not path.is_relative_to((settings.data_dir / "work").resolve()):
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("视频预处理目录删除失败（%s）：%s", path, exc)


@router.delete("/api/videos/{video_id}", status_code=204)
def delete_video(video_id: int, db: Session = Depends(get_db)) -> Response:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在。")
    if video.project_id is not None:
        raise HTTPException(status_code=409, detail="视频在项目中，请先从项目移出")

    active = db.execute(
        select(Task.id)
        .where(
            Task.video_id == video_id,
            Task.status.in_(_ACTIVE_TASK_STATUSES),
        )
        .limit(1)
    ).scalar_one_or_none()
    if active is not None:
        raise HTTPException(status_code=409, detail="视频有进行中的任务，请先取消")

    file_path = video.file_path
    # 报告是资产：先把 Show 的 video_id 置空，避免外键级联把报告行一并删掉。
    db.execute(update(Show).where(Show.video_id == video_id).values(video_id=None))
    db.execute(delete(Task).where(Task.video_id == video_id))
    db.delete(video)
    db.commit()
    prune_review_media(db)

    # 记录已删除，文件清理失败只记录日志，不回滚也不向用户报错。
    _remove_video_file(file_path)
    _remove_work_dir(video_id)
    return Response(status_code=204)

"""预处理端点：触发 P1，更新视频状态并返回 episodes JSON。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from apps.analyze.models.video import Video
from apps.analyze.pipeline.p1_preprocess.preprocess import (
    PreprocessError,
    preprocess_video,
)
from apps.analyze.pipeline.p1_preprocess.scenes import FfmpegError, FfmpegUnavailable
from core.config import settings
from core.database import get_db
from core.models.task import Task

router = APIRouter(prefix="/api/videos", tags=["preprocess"])

_ACTIVE_TASK_STATUSES = ("pending", "running", "retrying", "waiting")


class PreprocessRequest(BaseModel):
    force: bool = False


def _episodes_path(video_id: int) -> Path:
    return settings.data_dir / "work" / str(video_id) / "episodes.json"


def _load_cached(video_id: int) -> dict | None:
    path = _episodes_path(video_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _set_status(db: Session, video_id: int, status: str, error: str | None = None) -> None:
    values: dict[str, object] = {"status": status}
    if error is not None:
        values["error"] = error
    db.execute(update(Video).where(Video.id == video_id).values(**values))
    db.commit()


@router.post("/{video_id}/preprocess")
def run_preprocess(
    video_id: int,
    payload: PreprocessRequest | None = None,
    db: Session = Depends(get_db),
) -> JSONResponse:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在")

    # 拆解任务运行中重跑预处理会重写 episodes.json 并清旧帧，P2 读到一半会降级或失败
    active = db.execute(
        select(Task.id)
        .where(
            or_(
                Task.video_id == video_id,
                Task.project_id == video.project_id,
            ),
            Task.status.in_(_ACTIVE_TASK_STATUSES),
        )
        .limit(1)
    ).scalar_one_or_none()
    if active is not None:
        raise HTTPException(status_code=409, detail="有进行中的拆解任务，请先取消再重新预处理")

    force = bool(payload.force) if payload else False
    if not force:
        cached = _load_cached(video_id)
        if cached is not None:
            # 缓存命中 = 产物完整，状态必须同步翻转，否则前端状态与产物脱节
            _set_status(db, video_id, "preprocessed")
            return JSONResponse(content=cached)

    try:
        result = preprocess_video(video, force=force, db=db)
    except (FfmpegUnavailable, FfmpegError) as exc:
        _set_status(db, video_id, "failed", f"预处理失败：{exc}")
        raise HTTPException(status_code=500, detail=f"预处理失败：{exc}") from exc
    except PreprocessError as exc:
        _set_status(db, video_id, "failed", f"预处理失败：{exc}")
        raise HTTPException(status_code=422, detail=f"预处理失败：{exc}") from exc

    # asr_missing 也是完整落盘的降级产物（无台词版 episodes.json），
    # 状态照常置 preprocessed；缺 Key 的提示由响应体字段承担，前端据此引导配置。
    _set_status(db, video_id, "preprocessed")
    return JSONResponse(content=result)

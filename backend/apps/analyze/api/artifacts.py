"""拆解产物查询与媒体流接口。

前端需要直接播放原始视频、看关键帧、读逐层卡片，因此这里既做文件流式响应，
也做 JSON 产物读取。任务中断时产物可能只写了一半，读侧统一按“缺失/损坏”降级，
避免任务详情页因为单个坏文件整体 500。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from core.api.tasks import STAGE_LABELS
from core.config import settings
from core.database import get_db
from core.llm.resolve import resolve_layer
from core.models.task import Task
from core.tasks.snapshot import SnapshotSettingsSession

router = APIRouter(tags=["artifacts"])

_FRAME_NAME = re.compile(r"^[A-Za-z0-9._-]+\.jpg$")
_VIDEO_MEDIA_TYPES = {".mp4": "video/mp4", ".webm": "video/webm"}
_MODEL_LAYERS = ("L1", "L2", "L3", "L4")
# P2 进度上报的 phase → 当前执行层；锚点提取也属于 L1 视觉模型
_PHASE_LAYERS = {"anchors": "L1", "l1": "L1", "l2": "L2", "l3": "L3", "l4": "L4"}


def _work_dir(video_id: int) -> Path:
    return settings.data_dir / "work" / str(video_id)


def _project_work_dir(project_id: int) -> Path:
    return settings.data_dir / "work" / f"project_{project_id}"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _normalize_anchors(path: Path) -> dict:
    payload = _read_json(path)
    if isinstance(payload, list):
        return {"anchors": payload, "missing": False}
    if isinstance(payload, dict) and isinstance(payload.get("anchors"), list):
        return {"anchors": payload["anchors"], "missing": False}
    return {"anchors": [], "missing": True}


def _require_video(db: Session, video_id: int) -> Video:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="视频不存在")
    return video


def _require_project(db: Session, project_id: int) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _task_layer_models(db: Session, task: Task) -> dict[str, str]:
    """解析任务各层模型名；有快照时按快照，避免设置页改动误导进行中的任务。"""
    snapshot = task.config_snapshot_json
    source = (
        SnapshotSettingsSession(snapshot)
        if isinstance(snapshot, dict) and snapshot
        else db
    )
    return {layer: resolve_layer(source, layer).model_name for layer in _MODEL_LAYERS}


def _current_layer(task: Task) -> str | None:
    """按进度明细判断当前工作层；非拆解阶段不显示模型。"""
    if task.stage not in ("analyzing", "awaiting_review"):
        return None
    detail = task.progress_detail_json
    if not isinstance(detail, dict):
        return None
    phase = detail.get("phase")
    return _PHASE_LAYERS.get(phase) if isinstance(phase, str) else None


def _cover_frame(payload: dict) -> str | None:
    scenes = payload.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        return None
    first = scenes[0]
    if not isinstance(first, dict):
        return None
    frames = first.get("frames")
    if isinstance(frames, list) and frames and isinstance(frames[0], str):
        return frames[0]
    return None


def _safe_frame_path(video_id: int, frame_name: str) -> Path | None:
    # 帧名来自 URL，必须同时卡住字符集与最终路径，防止用 ../ 读到数据目录其他文件。
    if not _FRAME_NAME.fullmatch(frame_name):
        return None
    frames_dir = (_work_dir(video_id) / "frames").resolve()
    candidate = (frames_dir / frame_name).resolve()
    if not candidate.is_relative_to(frames_dir):
        return None
    return candidate if candidate.is_file() else None


def _video_anchors(video: Video) -> dict:
    local = _normalize_anchors(_work_dir(video.id) / "char_anchors.json")
    if local["anchors"] or video.project_id is None:
        return local
    registry = _read_json(_project_work_dir(video.project_id) / "char_anchors.json")
    characters = registry.get("characters") if isinstance(registry, dict) else None
    if not isinstance(characters, list):
        return local
    anchors = []
    for character in characters:
        if not isinstance(character, dict):
            continue
        char_key = character.get("char_key")
        if not isinstance(char_key, str) or not char_key.strip():
            continue
        appearances = character.get("appearances")
        if not isinstance(appearances, list):
            continue
        matches = [
            appearance
            for appearance in appearances
            if isinstance(appearance, dict)
            and type(appearance.get("video_id")) is int
            and appearance.get("video_id") == video.id
            and isinstance(appearance.get("ref_frame"), str)
            and _safe_frame_path(video.id, appearance["ref_frame"]) is not None
        ]
        if matches:
            desc = character.get("desc")
            anchors.append({
                "char_key": char_key,
                "desc": desc if isinstance(desc, str) else "",
                "appearances": matches,
            })
    return {"anchors": anchors, "missing": False} if anchors else local


def _stats_for_video(video: Video) -> dict:
    work = _work_dir(video.id)
    episode = _read_json(work / "episodes.json")
    scenes = episode.get("scenes") if isinstance(episode, dict) else None
    has_episodes = isinstance(scenes, list)
    scene_count = len(scenes) if has_episodes else 0
    frame_count = 0
    if has_episodes:
        for scene in scenes:
            frames = scene.get("frames") if isinstance(scene, dict) else None
            if isinstance(frames, list):
                frame_count += len(frames)

    anchors = _video_anchors(video)
    has_anchors = not anchors["missing"] and bool(anchors["anchors"])
    l1_path = work / "cards" / "l1.json"
    l1_payload = _read_json(l1_path) if l1_path.is_file() else None
    l1_cards = l1_payload.get("cards") if isinstance(l1_payload, dict) else None
    l1_ep = l1_payload.get("ep") if isinstance(l1_payload, dict) else None
    return {
        "id": video.id,
        "title": video.title,
        "ep_no": video.ep_no,
        "preprocess_status": video.status,
        "has_episodes": has_episodes,
        "scene_count": scene_count,
        "frame_count": frame_count,
        "has_anchors": has_anchors,
        "anchor_count": len(anchors["anchors"]),
        "has_l1": l1_path.is_file(),
        "l1_count": len(l1_cards) if isinstance(l1_cards, list) else 0,
        "l1_ep": l1_ep if type(l1_ep) is int and l1_ep > 0 else None,
        "has_l2": (work / "cards" / "l2.json").is_file(),
    }


def _report_show_id(db: Session, task: Task) -> int | None:
    # 审核通过后任务会保留为工作记录，正式报告通过 review_task_id 反查
    return db.scalar(
        select(Show.id).where(
            Show.review_status == "approved",
            or_(
                Show.task_id == task.id,
                Show.review_task_id == task.id,
            ),
        )
    )


@router.get("/api/videos/{video_id}/file")
def get_video_file(video_id: int, db: Session = Depends(get_db)) -> FileResponse:
    video = db.get(Video, video_id)
    raw_path = (video.file_path or "") if video is not None else ""
    if not raw_path:
        raise HTTPException(status_code=404, detail="视频文件不存在")
    path = Path(raw_path)
    if not path.is_absolute():
        path = settings.data_dir / path
    path = path.resolve()
    data_root = settings.data_dir.resolve()
    if not path.is_relative_to(data_root / "videos"):
        raise HTTPException(status_code=404, detail="视频文件不存在")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="视频文件不存在")
    media_type = _VIDEO_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type)


@router.get("/api/videos/{video_id}/cover")
def get_video_cover(video_id: int, db: Session = Depends(get_db)) -> FileResponse:
    _require_video(db, video_id)
    path = _work_dir(video_id) / "episodes.json"
    payload = _read_json(path) if path.is_file() else None
    cover = _cover_frame(payload) if isinstance(payload, dict) else None
    frame_path = _safe_frame_path(video_id, cover) if cover else None
    if frame_path is None:
        raise HTTPException(status_code=404, detail="封面不可用")
    return FileResponse(frame_path, media_type="image/jpeg")


@router.get("/api/videos/{video_id}/frames/{frame_name}")
def get_video_frame(
    video_id: int, frame_name: str, db: Session = Depends(get_db)
) -> FileResponse:
    _require_video(db, video_id)
    path = _safe_frame_path(video_id, frame_name)
    if path is None:
        raise HTTPException(status_code=404, detail="帧不存在")
    return FileResponse(path, media_type="image/jpeg")


@router.get("/api/videos/{video_id}/episodes")
def get_video_episodes(video_id: int, db: Session = Depends(get_db)) -> dict:
    _require_video(db, video_id)
    path = _work_dir(video_id) / "episodes.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="尚未完成预处理")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=500, detail="预处理产物损坏") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=500, detail="预处理产物损坏")
    return {**payload, "cover_frame": _cover_frame(payload)}


@router.get("/api/videos/{video_id}/anchors")
def get_video_anchors(video_id: int, db: Session = Depends(get_db)) -> dict:
    return _video_anchors(_require_video(db, video_id))


@router.get("/api/videos/{video_id}/cards/{layer}")
def get_video_card(
    video_id: int, layer: str, db: Session = Depends(get_db)
) -> dict:
    if layer not in ("l1", "l2"):
        raise HTTPException(status_code=422, detail="layer 只能是 l1 或 l2")
    _require_video(db, video_id)
    path = _work_dir(video_id) / "cards" / f"{layer}.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="该层卡片尚未生成")
    payload = _read_json(path)
    if payload is None:
        raise HTTPException(status_code=500, detail="卡片产物损坏")
    return payload


@router.get("/api/projects/{project_id}/anchors")
def get_project_anchors(project_id: int, db: Session = Depends(get_db)) -> dict:
    _require_project(db, project_id)
    return _normalize_anchors(_project_work_dir(project_id) / "char_anchors.json")


@router.get("/api/projects/{project_id}/cards/{layer}")
def get_project_card(
    project_id: int, layer: str, db: Session = Depends(get_db)
) -> dict:
    if layer not in ("l3", "l4"):
        raise HTTPException(status_code=422, detail="layer 只能是 l3 或 l4")
    _require_project(db, project_id)
    path = _project_work_dir(project_id) / "cards" / f"{layer}.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="该层卡片尚未生成")
    payload = _read_json(path)
    if payload is None:
        raise HTTPException(status_code=500, detail="卡片产物损坏")
    return payload


@router.get("/api/tasks/{task_id}/detail")
def get_task_detail(task_id: int, db: Session = Depends(get_db)) -> dict:
    task = db.get(Task, task_id)
    if task is None:
        report_id = db.scalar(select(Show.id).where(
            Show.review_status == "approved",
            Show.review_task_id == task_id,
        ))
        if report_id is not None:
            raise HTTPException(409, {"show_id": report_id, "message": "审核已完成，请查看正式报告"})
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.project_id is not None:
        project = db.get(Project, task.project_id)
        video_title = project.title if project is not None else ""
        videos = list(
            db.execute(
                select(Video)
                .where(Video.project_id == task.project_id)
                # ep_no 为空的历史视频排在最后，再按 id 保证顺序稳定。
                .order_by(Video.ep_no.is_(None), Video.ep_no, Video.id)
            )
            .scalars()
            .all()
        )
        project_payload = (
            {
                "id": project.id,
                "title": project.title,
                "status": project.status,
                "analyzed_models": project.analyzed_models,
            }
            if project is not None
            else None
        )
        cards_dir = _project_work_dir(task.project_id) / "cards"
        project_cards: dict[str, Any] = {
            "has_l3": (cards_dir / "l3.json").is_file(),
            "has_l4": (cards_dir / "l4.json").is_file(),
        }
        # AI 预审修不掉的问题要能随任务详情进入人工终审；文件缺失时保持旧结构
        ai_review = _read_json(cards_dir / "ai_review.json")
        if isinstance(ai_review, dict):
            remaining = ai_review.get("remaining_issues")
            try:
                fixed_count = int(ai_review.get("fixed_count") or 0)
            except (TypeError, ValueError):
                fixed_count = 0
            project_cards["ai_review"] = {
                "repaired": bool(ai_review.get("repaired")),
                "fixed_count": fixed_count,
                "remaining_issues": (
                    remaining if isinstance(remaining, list) else []
                ),
                "reviewed_at": ai_review.get("reviewed_at"),
            }
    else:
        video = db.get(Video, task.video_id) if task.video_id is not None else None
        video_title = video.title if video is not None else ""
        videos = [video] if video is not None else []
        project_payload = None
        project_cards = {"has_l3": False, "has_l4": False}

    layer_models = _task_layer_models(db, task)
    current_layer = _current_layer(task)

    return {
        "id": task.id,
        "video_id": task.video_id,
        "project_id": task.project_id,
        "video_title": video_title,
        "status": task.status,
        "stage": task.stage,
        # 未知 stage 原样返回，与任务列表保持同一口径
        "stage_label": STAGE_LABELS.get(task.stage, task.stage),
        "archived": bool(task.archived),
        "progress": int(task.progress or 0),
        "error": task.error,
        "created_at": task.created_at,
        # 列由并行开发中的任务进度特性提供，未迁移前按空对象兜底
        "progress_detail": getattr(task, "progress_detail_json", None) or {},
        "videos": [_stats_for_video(video) for video in videos],
        "project": project_payload,
        "project_cards": project_cards,
        "show_id": _report_show_id(db, task),
        # 各层模型供前端展示当前工作模型；current_model 是当前 phase 对应的那层
        "current_models": layer_models,
        "current_layer": current_layer,
        "current_model": layer_models.get(current_layer) if current_layer else None,
    }

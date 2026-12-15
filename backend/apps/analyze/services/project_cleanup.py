"""爆款库硬删除：项目、来源分组、剧集、视频文件、工作目录、报告与任务一并清理。"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.services.show_fts import drop_show_fts
from apps.analyze.services.task_review import prune_review_media
from core.config import settings
from core.models.task import Task

logger = logging.getLogger(__name__)

_ACTIVE_TASK_STATUSES = ("pending", "running", "retrying", "waiting")
_ALLOWED_SOURCE_TYPES = {"local", "url"}


class ProjectCleanupError(RuntimeError):
    """清理的前置条件不满足，消息面向用户。"""


def _remove_video_file(raw_path: str | None) -> None:
    if not raw_path:
        return
    path = Path(raw_path)
    if not path.is_absolute():
        path = settings.data_dir / path
    try:
        resolved = path.resolve()
        videos_root = (settings.data_dir / "videos").resolve()
        if not resolved.is_relative_to(videos_root) or not resolved.is_file():
            return
        resolved.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("清理视频文件失败（%s）：%s", raw_path, exc)


def _remove_dir(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("清理目录失败（%s）：%s", path, exc)


def _remove_project_download_dirs(project_id: int) -> None:
    videos_root = settings.data_dir / "videos"
    for folder in videos_root.glob(f"{project_id}-*"):
        if folder.is_dir():
            _remove_dir(folder)


def hard_delete_library(
    db: Session, project_ids: list[int], source_types: list[str]
) -> tuple[int, int]:
    """硬删除项目与未入项目的来源分组；有进行中任务时整体拒绝。"""

    ids = sorted({int(project_id) for project_id in project_ids if int(project_id) > 0})
    sources = sorted(
        {str(source).strip() for source in source_types if str(source).strip()}
    )
    unknown = set(sources) - _ALLOWED_SOURCE_TYPES
    if unknown:
        raise ProjectCleanupError("来源分组不合法")
    if not ids and not sources:
        return 0, 0

    projects = (
        list(db.scalars(select(Project).where(Project.id.in_(ids)))) if ids else []
    )
    actual_ids = [project.id for project in projects]

    videos_by_id: dict[int, Video] = {}
    if actual_ids:
        for video in db.scalars(select(Video).where(Video.project_id.in_(actual_ids))):
            videos_by_id[video.id] = video
    if sources:
        for video in db.scalars(
            select(Video).where(
                Video.project_id.is_(None), Video.source_type.in_(sources)
            )
        ):
            videos_by_id[video.id] = video
    videos = list(videos_by_id.values())
    video_ids = [video.id for video in videos]
    video_files = [(video.id, video.file_path) for video in videos]

    task_conditions = []
    if actual_ids:
        task_conditions.append(Task.project_id.in_(actual_ids))
    if video_ids:
        task_conditions.append(Task.video_id.in_(video_ids))
    if task_conditions:
        active = db.execute(
            select(Task.id)
            .where(
                Task.status.in_(_ACTIVE_TASK_STATUSES), or_(*task_conditions)
            )
            .limit(1)
        ).scalar_one_or_none()
        if active is not None:
            raise ProjectCleanupError("所选数据有进行中的任务，请先取消后再清理")

    # 报告按项目与视频双关联；先删报告，级联清理 cards/debts/hooks。
    show_conditions = []
    if actual_ids:
        show_conditions.append(Show.project_id.in_(actual_ids))
    if video_ids:
        show_conditions.append(Show.video_id.in_(video_ids))
    if show_conditions:
        # FTS 行不能随外键级联删除，先取 id 再逐行清理索引
        doomed = list(db.scalars(select(Show.id).where(or_(*show_conditions))))
        db.execute(delete(Show).where(or_(*show_conditions)))
        for show_id in doomed:
            drop_show_fts(db, show_id)
    if task_conditions:
        db.execute(delete(Task).where(or_(*task_conditions)))
    if video_ids:
        db.execute(delete(Video).where(Video.id.in_(video_ids)))
    if actual_ids:
        db.execute(delete(Project).where(Project.id.in_(actual_ids)))
    db.commit()

    # 数据库已提交后再删文件：清理失败只会留下孤儿文件，不会留下指向空文件的记录。
    for video_id, file_path in video_files:
        _remove_video_file(file_path)
        _remove_dir(settings.data_dir / "work" / str(video_id))
    for project_id in actual_ids:
        _remove_dir(settings.data_dir / "work" / f"project_{project_id}")
        _remove_project_download_dirs(project_id)
    prune_review_media(db)
    return len(actual_ids), len(video_ids)

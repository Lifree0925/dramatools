"""榜单剧集批量下载：单后台线程串行执行，状态保存在内存。

TikTok 下载对并发敏感，且 import_video 会写 SQLite；串行最稳。任务状态只在
进程内，后端重启后丢失，用户重新发起即可，不引入额外持久化表。
"""

from __future__ import annotations

import copy
import logging
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from sqlalchemy import func, select
from yt_dlp import YoutubeDL
from yt_dlp.networking.impersonate import ImpersonateTarget

from apps.analyze.models.project import Project
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p0_download.downloader import LocalPathSource, import_video
from apps.analyze.pipeline.p0_download.local import videos_dir
from apps.analyze.trending.cookies import (
    TrendingAuthError,
    collection_proxy,
    get_cookie_browser_spec,
)
from apps.analyze.trending.login import has_login_cookie, login_cookie_file
from core.config import settings

# TikTok unique_id 合法字符集：字母数字与 . _ -
_AUTHOR_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

logger = logging.getLogger(__name__)

_JOBS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()
_VIDEO_SUFFIXES = {".mp4", ".m4v", ".webm", ".mov", ".mkv"}
_ERROR_MAX_LEN = 300
# 榜单剧集（多为官方短剧广告）匿名页面不下发播放地址，TikTok 还会对连续
# 请求做 403 限流；失败重试与集间停顿是让批量下载稳定的关键。
_RETRY_DELAY_S = 3.0
_EPISODE_DELAY_S = 1.5
# 上限规则由项目接口维护；这里仅防御任务期间项目被其他途径填满。
_MAX_PROJECT_VIDEOS = 10
_INVALID_DIR_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_PROJECT_DIR_NAME_MAX = 60


def _job_dir(job_id: str) -> Path:
    return settings.data_dir / "trending" / "downloads" / job_id


def _project_video_dir(project_id: int, title: str) -> Path:
    """项目视频目录；id 前缀保证同名项目不共用目录。"""
    cleaned = " ".join(_INVALID_DIR_CHARS.sub("_", title).split())
    cleaned = cleaned[:_PROJECT_DIR_NAME_MAX].strip(". ")
    name = f"{project_id}-{cleaned}" if cleaned else str(project_id)
    return videos_dir() / name


def _friendly_error(message: str) -> str:
    cleaned = (message or "未知错误").strip().splitlines()[0]
    if "403" in cleaned:
        # 403 多为 TikTok 对连续请求的限流，直接说明比抛原始报错更有用
        return "下载失败：TikTok 限流拒绝（403），请稍后重试"
    return f"下载失败：{cleaned[:_ERROR_MAX_LEN]}"


def _update_item(job_id: str, ep: int, **fields: Any) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        for item in job["items"]:
            if item["ep"] == ep:
                item.update(fields)
                return


def _finish_item(job_id: str, ep: int, **fields: Any) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        for item in job["items"]:
            if item["ep"] == ep:
                item.update(fields)
                break
        job["done"] += 1


def _set_job_status(job_id: str, status: str) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job["status"] = status
            if status in ("done", "failed"):
                # 供惰性裁剪判断保留期
                job["finished_at"] = time.time()


def _prune_finished_jobs_locked() -> None:
    """终态任务保留 1 小时供前端收尾轮询，过期删除防止内存只增不减。"""
    cutoff = time.time() - 3600
    stale = [
        job_id
        for job_id, job in _JOBS.items()
        if job.get("status") in ("done", "failed")
        and (job.get("finished_at") or 0) < cutoff
    ]
    for job_id in stale:
        del _JOBS[job_id]


def _find_downloaded_file(work_dir: Path, item_id: str) -> Path | None:
    candidates = [
        path
        for path in work_dir.glob(f"{item_id}.*")
        if path.is_file() and path.suffix.lower() in _VIDEO_SUFFIXES
    ]
    if not candidates:
        # 兜底：部分站点会改写文件名，取临时目录里最大的视频文件
        candidates = [
            path
            for path in work_dir.iterdir()
            if path.is_file() and path.suffix.lower() in _VIDEO_SUFFIXES
        ]
    return max(candidates, key=lambda path: path.stat().st_size, default=None)


def _existing_video_id(db_factory: Callable[[], Any], project_id: int, ep: int) -> int | None:
    """该集已在项目中时返回视频 ID：重新下载失败批次时跳过，避免重复集号。"""

    with db_factory() as db:
        video_id = db.scalars(
            select(Video.id)
            .where(Video.project_id == project_id, Video.ep_no == ep)
            .limit(1)
        ).first()
    return int(video_id) if video_id is not None else None


def _attach_to_project(
    db: Any, video: Video, project_id: int, ep: int
) -> str | None:
    """把刚导入的视频挂到项目；返回未归属原因，成功返回 None。

    视频已经落库后才归属，项目在任务期间被删或已满时不能回滚已下载文件，
    只能跳过归属并把原因带回任务项。
    """
    if db.get(Project, project_id) is None:
        return "视频已下载，但项目不存在，未加入项目"
    video_count = db.scalar(
        select(func.count(Video.id)).where(Video.project_id == project_id)
    ) or 0
    if video_count >= _MAX_PROJECT_VIDEOS:
        return f"视频已下载，但项目已满 {_MAX_PROJECT_VIDEOS} 集，未加入项目"
    if not 1 <= ep <= _MAX_PROJECT_VIDEOS:
        return f"视频已下载，但集号 {ep} 超出范围，未加入项目"
    video.project_id = project_id
    video.ep_no = ep
    db.commit()
    return None


def _download_attempts(
    browser_spec: tuple[str, str | None, None, None] | None, proxy: str
) -> list[dict[str, Any]]:
    """登录态优先级：应用内导出 cookie > 浏览器库 cookie > 匿名。

    导出的 cookie 文件绕开 Windows Chrome 应用绑定加密；浏览器库读不出登录态
    时仍保留为第二级回退。榜单剧集匿名页面无播放地址，所以匿名只作最后兜底，
    且无任何登录来源时仍匿名重试一次，覆盖间歇性限流。
    """
    anonymous_attempt: dict[str, Any] = {"proxy": proxy}
    browser_attempt = {
        "cookiesfrombrowser": browser_spec,
        "impersonate": ImpersonateTarget("chrome"),
        "proxy": proxy,
    }

    cookie_file = login_cookie_file()
    if has_login_cookie(cookie_file):
        exported_attempt = {
            "cookiefile": str(cookie_file),
            "impersonate": ImpersonateTarget("chrome"),
            "proxy": proxy,
        }
        attempts: list[dict[str, Any]] = [exported_attempt, exported_attempt]
        if browser_spec is not None:
            attempts.append(browser_attempt)
        attempts.append(anonymous_attempt)
        return attempts
    if browser_spec is not None:
        return [browser_attempt, anonymous_attempt]
    return [anonymous_attempt, anonymous_attempt]


def _download_one(
    db_factory: Callable[[], Any],
    browser_spec: tuple[str, str | None, None, None] | None,
    drama_title: str,
    episode: dict[str, Any],
    work_dir: Path,
    project_id: int | None = None,
    dest_dir: Path | None = None,
) -> tuple[int, str | None]:
    ep = int(episode.get("ep") or 0)
    item_id = str(episode.get("item_id") or "").strip()
    author = str(episode.get("author_unique_id") or "").strip()
    if not item_id:
        raise ValueError("缺少视频 ID")
    if not author:
        raise ValueError("缺少作者 ID，无法拼接下载地址")
    # author 直接拼进 URL，字符集必须收窄，否则 @ / 会改写出别的地址交给 yt-dlp
    if not _AUTHOR_ID_RE.fullmatch(author):
        raise ValueError("作者 ID 包含非法字符")

    url = f"https://www.tiktok.com/@{author}/video/{item_id}"
    proxy = collection_proxy() or ""
    attempts = _download_attempts(browser_spec, proxy)

    last_error: Exception | None = None
    for index, attempt in enumerate(attempts):
        if index > 0:
            time.sleep(_RETRY_DELAY_S)
        options: dict[str, Any] = {
            **attempt,
            "format": "mp4/best",
            "outtmpl": str(work_dir / "%(id)s.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
        }
        try:
            with YoutubeDL(cast(Any, options)) as ydl:
                ydl.extract_info(url, download=True)
            break
        except Exception as exc:  # noqa: BLE001 单次尝试失败换下一级回退
            last_error = exc
            logger.warning(
                "榜单下载尝试失败 drama=%s ep=%s：%s",
                drama_title,
                ep,
                exc,
            )
    else:
        raise (last_error if last_error is not None else RuntimeError("下载失败"))

    path = _find_downloaded_file(work_dir, item_id)
    if path is None:
        raise RuntimeError("下载完成但未找到视频文件")

    with db_factory() as db:
        video = import_video(
            LocalPathSource(
                path=str(path),
                title=f"{drama_title} EP{ep}",
                dest_dir=str(dest_dir) if dest_dir is not None else None,
            ),
            db,
        )
        if video.status != "downloaded":
            raise RuntimeError(video.error or "视频导入失败")
        # 归属与导入共用同一会话，避免两次提交之间视频处于未归属状态被他人看到
        attach_error = (
            _attach_to_project(db, video, project_id, ep)
            if project_id is not None
            else None
        )
        video_id = video.id

    # import_video 已复制到 videos/，临时文件不再需要
    path.unlink(missing_ok=True)
    return int(video_id), attach_error


def _run_job(
    job_id: str,
    db_factory: Callable[[], Any],
    drama_title: str,
    episodes: list[dict[str, Any]],
    project_id: int | None = None,
) -> None:
    work_dir = _job_dir(job_id)
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        # 项目标题在任务启动时取一次；同名项目靠 id 前缀区分，无项目保持旧目录
        project_dir: Path | None = None
        if project_id is not None:
            with db_factory() as db:
                project = db.get(Project, project_id)
            if project is not None:
                project_dir = _project_video_dir(project_id, project.title)
        try:
            browser_spec = get_cookie_browser_spec()
            cookie_error: str | None = None
        except TrendingAuthError as exc:
            # 登录态只是回退路径，读不到 cookie 仍可匿名下载公开视频
            browser_spec = None
            cookie_error = str(exc)
            logger.warning("浏览器登录信息不可用，榜单下载将匿名进行：%s", cookie_error)

        for index, episode in enumerate(episodes):
            # 连续请求会触发 TikTok 403 限流，集间留出间隔
            if index > 0:
                time.sleep(_EPISODE_DELAY_S)
            ep = int(episode.get("ep") or 0)
            if project_id is not None:
                existing = _existing_video_id(db_factory, project_id, ep)
                if existing is not None:
                    _finish_item(
                        job_id,
                        ep,
                        status="done",
                        video_id=existing,
                        error="该集已在项目中，已跳过",
                    )
                    continue
            _update_item(job_id, ep, status="downloading", error=None)
            try:
                video_id, attach_error = _download_one(
                    db_factory,
                    browser_spec,
                    drama_title,
                    episode,
                    work_dir,
                    project_id=project_id,
                    dest_dir=project_dir,
                )
            except Exception as exc:  # noqa: BLE001 单集失败不阻断后续剧集
                logger.warning(
                    "下载榜单剧集失败 drama=%s ep=%s：%s", drama_title, ep, exc
                )
                _finish_item(job_id, ep, status="failed", error=_friendly_error(str(exc)))
            else:
                if attach_error:
                    logger.error(
                        "榜单剧集未加入项目 project=%s ep=%s：%s",
                        project_id,
                        ep,
                        attach_error,
                    )
                _finish_item(
                    job_id,
                    ep,
                    status="done",
                    video_id=video_id,
                    error=attach_error,
                )
        _set_job_status(job_id, "done")
    except Exception:
        logger.exception("榜单下载任务异常 job=%s", job_id)
        _set_job_status(job_id, "failed")
    finally:
        # 已入库视频由 import_video 复制到 videos/，临时目录整体清掉避免占盘
        shutil.rmtree(work_dir, ignore_errors=True)


def create_download_job(
    db_factory: Callable[[], Any],
    drama_title: str,
    episodes: list[dict[str, Any]],
    project_id: int | None = None,
) -> str:
    job_id = uuid.uuid4().hex
    items = [
        {
            "ep": int(episode.get("ep") or 0),
            "status": "pending",
            "error": None,
            "video_id": None,
        }
        for episode in episodes
    ]
    job = {
        "job_id": job_id,
        "status": "running",
        "total": len(items),
        "done": 0,
        "project_id": project_id,
        "items": items,
    }
    with _LOCK:
        _prune_finished_jobs_locked()
        _JOBS[job_id] = job
    threading.Thread(
        target=_run_job,
        args=(job_id, db_factory, drama_title, list(episodes), project_id),
        name=f"trending-download-{job_id[:8]}",
        daemon=True,
    ).start()
    return job_id


def get_download_job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return copy.deepcopy(job) if job is not None else None

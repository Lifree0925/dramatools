"""视频导入统一入口：URL 下载、本地路径、浏览器上传都归到 videos 表。

下载失败不向上抛裸异常，而是落一条 status=failed 的记录并返回，由 API 层
转成 502 与中文提示；用户输入问题（链接/路径不合法）抛 ImportInputError。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.orm import Session

from apps.analyze.models.video import Video
from apps.analyze.pipeline.p0_download import local, metadata, tikdown

logger = logging.getLogger(__name__)

MANUAL_IMPORT_HINT = "可手动下载视频后，通过「本地文件」导入。"
_FAILED_TITLE = "TikTok 视频"
_MAX_TITLE_LEN = 500


class ImportInputError(Exception):
    """请求参数不可用；API 返回 400。"""


@dataclass(frozen=True)
class UrlSource:
    url: str
    title: str | None = None


@dataclass(frozen=True)
class LocalPathSource:
    path: str
    title: str | None = None
    # 可选子目录（如榜单下载的项目文件夹）；为空时沿用 videos/ 根目录
    dest_dir: str | None = None


@dataclass(frozen=True)
class UploadedFileSource:
    filename: str
    fileobj: BinaryIO
    title: str | None = None


ImportSource = UrlSource | LocalPathSource | UploadedFileSource


def _clip_title(title: str) -> str:
    return title.strip()[:_MAX_TITLE_LEN] or "未命名视频"


def _friendly_download_error(message: str) -> str:
    # 异常文案可能自带中/英文句号，先去掉再统一补一个，避免“。。”
    cleaned = (message or "未知错误").strip().rstrip("。.").strip()
    return f"视频下载失败：{cleaned}。{MANUAL_IMPORT_HINT}"


def _save_video(db: Session, video: Video, *, cleanup_path: Path | None = None) -> Video:
    """落库；失败时清理已复制/下载的文件，避免留下孤儿视频。"""
    try:
        db.add(video)
        db.commit()
        db.refresh(video)
        return video
    except Exception:
        db.rollback()
        if cleanup_path is not None:
            cleanup_path.unlink(missing_ok=True)
        raise


def _save_failed(
    db: Session,
    *,
    title: str,
    source_type: str,
    source_url: str | None,
    original_path: str | None,
    meta_json: dict,
    error: str,
) -> Video:
    video = Video(
        title=_clip_title(title),
        source_type=source_type,
        source_url=source_url,
        original_path=original_path,
        file_path="",
        duration_s=None,
        meta_json=meta_json,
        status="failed",
        error=error,
    )
    return _save_video(db, video)


def import_video(source: ImportSource, db: Session) -> Video:
    """统一入口；返回已落库的 Video（可能是 status=failed）。"""
    if isinstance(source, UrlSource):
        return _import_url(source, db)
    if isinstance(source, LocalPathSource):
        return _import_local(source, db)
    if isinstance(source, UploadedFileSource):
        return _import_upload(source, db)
    raise ImportInputError("未知的导入来源。")


def _import_url(source: UrlSource, db: Session) -> Video:
    try:
        normalized = tikdown.normalize_tiktok_url(source.url)
    except tikdown.TikDownInputError as exc:
        raise ImportInputError(str(exc)) from exc

    dest = local.new_destination(".mp4")
    try:
        result = tikdown.download(normalized, dest)
    except tikdown.TikDownError as exc:
        page = exc.meta
        friendly = _friendly_download_error(str(exc))
        return _save_failed(
            db,
            title=metadata.fallback_title(page, source.title),
            source_type="url",
            source_url=normalized,
            original_path=None,
            meta_json=metadata.to_meta_json(page, source_url=normalized),
            error=friendly,
        )
    except Exception:
        logger.exception("下载 TikTok 视频时发生未预期错误：%s", normalized)
        friendly = _friendly_download_error("下载过程中发生未预期错误，请重试")
        return _save_failed(
            db,
            title=metadata.fallback_title(None, source.title),
            source_type="url",
            source_url=normalized,
            original_path=None,
            meta_json=metadata.to_meta_json(None, source_url=normalized),
            error=friendly,
        )

    title = metadata.fallback_title(result.meta, source.title)
    meta_json = metadata.to_meta_json(
        result.meta,
        source_url=normalized,
        extra={"downloaded_filename": result.suggested_filename},
    )
    video = Video(
        title=_clip_title(title),
        source_type="url",
        source_url=normalized,
        original_path=None,
        file_path=str(dest),
        duration_s=local.probe_duration(dest),
        meta_json=meta_json,
        status="downloaded",
        error=None,
    )
    return _save_video(db, video, cleanup_path=dest)


def _import_local(source: LocalPathSource, db: Session) -> Video:
    try:
        info = local.register_local_file(
            source.path, title=source.title, dest_dir=source.dest_dir
        )
    except local.LocalFileError as exc:
        raise ImportInputError(str(exc)) from exc

    # 登记源路径用 resolve 后的绝对路径，方便用户回溯
    original_path = str(Path(source.path).expanduser().resolve())
    video = Video(
        title=_clip_title(info.title),
        source_type="local",
        source_url=None,
        original_path=original_path,
        file_path=str(info.path),
        duration_s=info.duration_s,
        meta_json={
            "source": "local",
            "original_filename": Path(source.path).name,
            "size_bytes": info.size_bytes,
        },
        status="downloaded",
        error=None,
    )
    return _save_video(db, video, cleanup_path=info.path)


def _import_upload(source: UploadedFileSource, db: Session) -> Video:
    try:
        info = local.save_uploaded_file(
            source.fileobj, source.filename, title=source.title
        )
    except local.LocalFileError as exc:
        raise ImportInputError(str(exc)) from exc

    original_name = Path(str(source.filename or "")).name
    video = Video(
        title=_clip_title(info.title),
        source_type="local",
        source_url=None,
        original_path=None,
        file_path=str(info.path),
        duration_s=info.duration_s,
        meta_json={
            "source": "upload",
            "original_filename": original_name,
            "size_bytes": info.size_bytes,
        },
        status="downloaded",
        error=None,
    )
    return _save_video(db, video, cleanup_path=info.path)

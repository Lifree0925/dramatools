"""本地视频登记：校验后复制到数据目录 videos/，用 uuid 防重名。

同时提供纯 Python 的 MP4 时长探测。本机与 Windows 侧不一定有 ffprobe，
读 mvhd 头即可覆盖常规 mp4；读不到时如实返回 None，不猜测。
"""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from core.config import settings

VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mov",
    ".webm",
    ".mkv",
    ".avi",
    ".flv",
    ".wmv",
    ".mpeg",
    ".mpg",
    ".ts",
}
_COPY_CHUNK = 1024 * 1024


class LocalFileError(Exception):
    """本地文件不可用；message 面向用户。"""


@dataclass
class LocalVideo:
    """已落盘的本地视频信息。"""

    path: Path
    title: str
    duration_s: float | None
    size_bytes: int


def videos_dir() -> Path:
    """数据目录下的视频存放位置，所有导入共用。"""
    path = Path(settings.data_dir) / "videos"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_destination(suffix: str, *, dest_dir: str | Path | None = None) -> Path:
    """uuid 重命名，避免同名覆盖；保留原扩展名供播放器识别。

    榜单下载会按项目分子目录，目标目录由调用方传入；目录在首次落盘时才创建。
    """
    directory = Path(dest_dir) if dest_dir is not None else videos_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{uuid.uuid4().hex}{suffix.lower()}"


def _validate_suffix(filename: str | None) -> str:
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in VIDEO_EXTENSIONS:
        allowed = "、".join(sorted(ext.lstrip(".") for ext in VIDEO_EXTENSIONS))
        shown = suffix or "无扩展名"
        raise LocalFileError(f"不支持的视频格式：{shown}。支持：{allowed}。")
    return suffix


def validate_local_path(path: str | Path) -> Path:
    """检查路径存在、非空且扩展名受支持。"""
    raw = Path(str(path or "").strip()).expanduser()
    if not str(path or "").strip():
        raise LocalFileError("请提供本地视频文件路径。")
    if not raw.exists():
        raise LocalFileError(f"本地文件不存在：{raw}")
    if not raw.is_file():
        raise LocalFileError(f"路径不是文件：{raw}")
    _validate_suffix(raw.name)
    if raw.stat().st_size <= 0:
        raise LocalFileError(f"视频文件为空：{raw.name}")
    return raw.resolve()


def _clean_title(title: str | None, fallback: str) -> str:
    cleaned = (title or "").strip()
    return (cleaned or fallback).strip() or "未命名视频"


def register_local_file(
    source_path: str | Path,
    *,
    title: str | None = None,
    dest_dir: str | Path | None = None,
) -> LocalVideo:
    """复制本地文件到数据目录并登记时长。"""
    source = validate_local_path(source_path)
    dest = new_destination(source.suffix, dest_dir=dest_dir)
    try:
        shutil.copy2(source, dest)
    except OSError as exc:
        dest.unlink(missing_ok=True)
        raise LocalFileError(f"复制本地视频失败：{exc}") from exc
    return LocalVideo(
        path=dest,
        title=_clean_title(title, source.stem),
        duration_s=probe_duration(dest),
        size_bytes=dest.stat().st_size,
    )


def save_uploaded_file(
    fileobj: BinaryIO, filename: str | None, *, title: str | None = None
) -> LocalVideo:
    """浏览器上传：直接写目标文件，避免先落临时文件再复制一遍大视频。"""
    suffix = _validate_suffix(filename)
    display_name = Path(str(filename or "")).name
    dest = new_destination(suffix)
    try:
        with open(dest, "wb") as output:
            shutil.copyfileobj(fileobj, output, length=_COPY_CHUNK)
        size = dest.stat().st_size
        if size <= 0:
            raise LocalFileError("上传的视频文件为空。")
    except LocalFileError:
        dest.unlink(missing_ok=True)
        raise
    except OSError as exc:
        dest.unlink(missing_ok=True)
        raise LocalFileError(f"保存上传文件失败：{exc}") from exc
    return LocalVideo(
        path=dest,
        title=_clean_title(title, Path(display_name).stem),
        duration_s=probe_duration(dest),
        size_bytes=size,
    )


def _find_box(
    fileobj: BinaryIO, start: int, end: int, target: bytes
) -> tuple[int, int] | None:
    """在 [start, end) 范围内找顶层 box，返回其内容区 (offset, length)。"""
    position = start
    while position + 8 <= end:
        fileobj.seek(position)
        header = fileobj.read(8)
        if len(header) < 8:
            return None
        size = int.from_bytes(header[:4], "big")
        box_type = header[4:8]
        header_size = 8
        if size == 1:
            extended = fileobj.read(8)
            if len(extended) < 8:
                return None
            size = int.from_bytes(extended, "big")
            header_size = 16
        elif size == 0:
            # size=0 表示延伸到文件/父 box 末尾
            size = end - position
        if size < header_size or position + size > end:
            return None
        if box_type == target:
            return position + header_size, size - header_size
        position += size
    return None


def _read_mvhd_duration(fileobj: BinaryIO, offset: int, length: int) -> float | None:
    fileobj.seek(offset)
    head = fileobj.read(min(4, length))
    if len(head) < 4:
        return None
    version = head[0]
    if version == 1:
        if length < 32:
            return None
        fileobj.seek(offset + 20)
        timescale = int.from_bytes(fileobj.read(4), "big")
        duration = int.from_bytes(fileobj.read(8), "big")
        unknown = 0xFFFFFFFFFFFFFFFF
    else:
        if length < 20:
            return None
        fileobj.seek(offset + 12)
        timescale = int.from_bytes(fileobj.read(4), "big")
        duration = int.from_bytes(fileobj.read(4), "big")
        unknown = 0xFFFFFFFF
    if timescale <= 0 or duration <= 0 or duration == unknown:
        return None
    return round(duration / timescale, 3)


def probe_duration(path: str | Path) -> float | None:
    """读 MP4 moov/mvhd 的 timescale 与 duration；非 mp4 或流式 mp4 返回 None。"""
    try:
        with open(path, "rb") as fileobj:
            file_size = fileobj.seek(0, os.SEEK_END)
            moov = _find_box(fileobj, 0, file_size, b"moov")
            if moov is None:
                return None
            mvhd = _find_box(fileobj, moov[0], moov[0] + moov[1], b"mvhd")
            if mvhd is None:
                return None
            return _read_mvhd_duration(fileobj, mvhd[0], mvhd[1])
    except (OSError, ValueError):
        return None

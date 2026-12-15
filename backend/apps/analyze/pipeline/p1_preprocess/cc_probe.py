"""CC 字幕探测：URL 来源用 yt-dlp 拉自动字幕，本地文件直接跳过。

自动字幕的滚动式 cue 会重复上一行文本，解析时按相邻重复合并；任何下载
或解析失败都返回 None，让上游改走 ASR，而不是中断整条预处理。
"""

from __future__ import annotations

import contextlib
import html
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, cast

from apps.analyze.pipeline.p1_preprocess.scenes import FfmpegUnavailable, find_ffmpeg
from core.subprocess_utils import run_hidden

logger = logging.getLogger(__name__)

CC_TIMEOUT = 180
_TAG_RE = re.compile(r"<[^>]+>")
_TIMING_RE = re.compile(
    r"(?:(?P<sh>\d+):)?(?P<sm>\d{1,2}):(?P<ss>\d{2})[.,](?P<sms>\d{3})\s*-->\s*"
    r"(?:(?P<eh>\d+):)?(?P<em>\d{1,2}):(?P<es>\d{2})[.,](?P<ems>\d{3})"
)


def _timestamp(hours: str | None, minutes: str, seconds: str, millis: str) -> float:
    return round(
        int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000,
        3,
    )


def _clean_text(raw: str) -> str:
    text = _TAG_RE.sub("", raw)
    text = html.unescape(text).replace("\u200b", "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_vtt(content: str) -> list[dict[str, object]]:
    """解析 WebVTT 为 {start,end,text,source:"cc"}，时间保留毫秒。"""
    normalized = content.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    segments: list[dict[str, object]] = []
    for block in re.split(r"\n\s*\n", normalized):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        timing_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_index is None:
            continue
        match = _TIMING_RE.search(lines[timing_index])
        if not match:
            continue
        start = _timestamp(match.group("sh"), match.group("sm"), match.group("ss"), match.group("sms"))
        end = _timestamp(match.group("eh"), match.group("em"), match.group("es"), match.group("ems"))
        if end <= start:
            continue

        text_lines: list[str] = []
        for line in lines[timing_index + 1 :]:
            cleaned = _clean_text(line)
            if cleaned and (not text_lines or text_lines[-1] != cleaned):
                text_lines.append(cleaned)
        text = " ".join(text_lines).strip()
        if not text:
            continue

        if segments and segments[-1]["text"] == text:
            # 自动字幕常把同一句重复两三个 cue，扩展上一段时间即可。
            segments[-1]["end"] = max(float(cast(Any, segments[-1]["end"])), end)
            continue
        segments.append({"start": start, "end": end, "text": text, "source": "cc"})
    return segments


def _download_cc_via_api(*, output_template: str, url: str, timeout: int) -> bool:
    """用 yt-dlp Python API 拉自动字幕。

    打包环境（PyInstaller one-file）下 sys.executable 是 sidecar 自身，
    `python -m yt_dlp` 子进程方式不可用，必须走模块内调用。
    返回 False 表示无包或下载失败，由调用方决定是否降级。
    """
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        return False

    opts: dict[str, object] = {
        "skip_download": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["all"],
        "subtitlesformat": "vtt",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "outtmpl": {"default": output_template},
        "socket_timeout": timeout,
    }
    try:
        with YoutubeDL(cast(Any, opts)) as ydl:
            ydl.download([url])
        return True
    except Exception as exc:  # noqa: BLE001 任何失败都降级 ASR，不中断预处理
        logger.warning("yt-dlp API 拉取字幕失败：%s", exc)
        return False


def _ytdlp_command(*, output_template: str, url: str) -> list[str] | None:
    """仅系统 PATH 中的 yt-dlp 二进制 fallback（无 yt_dlp 包的环境）。"""
    binary = shutil.which("yt-dlp")
    if not binary:
        return None

    command = [
        binary,
        "--no-playlist",
        "--skip-download",
        "--write-auto-subs",
        "--sub-langs",
        "all",
        "--sub-format",
        "vtt",
        "--no-progress",
        "-o",
        output_template,
    ]
    # 没有 ffmpeg 时仍可能拿到原生 vtt；拿不到会在解析阶段自然降级。
    with contextlib.suppress(FfmpegUnavailable):
        command += ["--ffmpeg-location", find_ffmpeg()]
    command += ["--", url]
    return command


def _collect_best(tmp_path: Path) -> list[dict[str, object]] | None:
    best: list[dict[str, object]] = []
    for vtt_file in tmp_path.glob("*.vtt"):
        try:
            parsed = parse_vtt(vtt_file.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if len(parsed) > len(best):
            best = parsed
    return best or None


def download_cc(video, *, timeout: int = CC_TIMEOUT) -> list[dict[str, object]] | None:
    """仅对 URL 来源尝试拉取自动字幕；本地文件或无 yt-dlp 时返回 None。"""
    source_type = str(getattr(video, "source_type", "") or "").lower()
    url = str(getattr(video, "source_url", "") or "").strip()
    if source_type in {"local", "file"} or not url.lower().startswith(("http://", "https://")):
        return None

    with tempfile.TemporaryDirectory(prefix="dramatools_cc_") as tmp:
        tmp_path = Path(tmp)
        template = str(tmp_path / "%(id)s.%(ext)s")

        tried_api = _download_cc_via_api(output_template=template, url=url, timeout=timeout)
        best = _collect_best(tmp_path)
        if best:
            return best
        if not tried_api:
            # 无 yt_dlp 包时退回系统二进制；子进程路径在打包环境不可用，但
            # 打包环境必然有包（spec 已收 hiddenimports），此分支只服务开发机。
            command = _ytdlp_command(output_template=template, url=url)
            if command is None:
                logger.info("yt-dlp 不可用，跳过 CC 探测")
                return None
            try:
                proc = run_hidden(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                logger.warning("CC 字幕下载超时（%ss）", timeout)
                return None
            except OSError as exc:
                logger.warning("CC 字幕下载无法启动：%s", exc)
                return None
            if proc.returncode != 0:
                logger.info("yt-dlp 未取到自动字幕，退出码 %s", proc.returncode)
                return None
            return _collect_best(tmp_path)
        logger.info("CC 字幕未取到，上游将回退 ASR")
        return None


def probe_cc(video, *, timeout: int = CC_TIMEOUT) -> list[dict[str, object]] | None:
    """CC 探测入口；本地素材按约定标记 cc=None。"""
    return download_cc(video, timeout=timeout)

"""ffmpeg 场景切分。

scdet 的 showinfo 输出在 stderr，这里解析 pts_time 作为切点；场景数目标
每集 3-8 个，因此需要合并过短场景并限制上限。任何切分失败都退化为整片
单场景，预处理其余步骤仍可继续。
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from app.core.subprocess_utils import run_hidden

FFMPEG_TIMEOUT = 300
DEFAULT_SCENE_THRESHOLD = 0.3
MIN_SCENE_SECONDS = 2.0
TARGET_MIN_SCENES = 3
TARGET_MAX_SCENES = 8

_PTS_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


class FfmpegUnavailable(RuntimeError):
    """系统 PATH 与随包目录都没有 ffmpeg。"""


class FfmpegError(RuntimeError):
    """ffmpeg 调用超时或无法启动。"""


def _binary_candidates() -> list[Path]:
    # PyInstaller one-file 把 datas 解包到 sys._MEIPASS；必须显式加入该根目录，
    # 否则打包后按源码路径 parents[3] 找不到随包 ffmpeg。
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(__file__).resolve().parents[3])
    if sys.platform.startswith("win"):
        relative = Path("binaries") / "win" / "ffmpeg.exe"
    elif sys.platform == "darwin":
        relative = Path("binaries") / "macos" / "ffmpeg"
    else:
        relative = Path("binaries") / "linux" / "ffmpeg"
    return [root / relative for root in roots]


def find_ffmpeg() -> str:
    """优先系统 PATH，其次随包 static 二进制；开发机两者皆可。"""
    override = os.environ.get("DT_FFMPEG", "").strip()
    if override:
        if Path(override).is_file():
            return override
        raise FfmpegUnavailable(f"DT_FFMPEG 指定的 ffmpeg 不存在：{override}")

    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in _binary_candidates():
        if candidate.is_file():
            return str(candidate)
    raise FfmpegUnavailable("未找到 ffmpeg，请安装 ffmpeg 或恢复随包二进制")


def run_ffmpeg(args: list[str], *, timeout: int = FFMPEG_TIMEOUT, action: str) -> subprocess.CompletedProcess:
    """统一封装 subprocess，避免把 TimeoutExpired 等裸异常抛给上层。"""
    try:
        return run_hidden(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FfmpegError(f"ffmpeg {action}超时（{timeout}s）") from exc
    except OSError as exc:
        raise FfmpegError(f"ffmpeg {action}无法启动：{exc}") from exc


def probe_duration(video_path: str | Path, *, ffmpeg: str | None = None, timeout: int = 60) -> float:
    """ffmpeg -i 的 stderr 会打印 Duration；视频源未提供时长时用它兜底。"""
    ffmpeg = ffmpeg or find_ffmpeg()
    proc = run_ffmpeg(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(video_path)],
        timeout=timeout,
        action="读取时长",
    )
    match = _DURATION_RE.search(proc.stderr or "")
    if not match:
        raise FfmpegError(f"无法从视频读取时长：{video_path}")
    hours, minutes, seconds = match.groups()
    return round(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 3)


def parse_scene_boundaries(showinfo_output: str, duration: float) -> list[float]:
    """解析 showinfo 的 pts_time，返回包含首尾的边界列表。"""
    if duration <= 0:
        return [0.0]
    points = {0.0, round(float(duration), 3)}
    for raw in _PTS_RE.findall(showinfo_output or ""):
        value = float(raw)
        # 距离片头/片尾过近的切点没有独立场景价值，直接丢弃。
        if 0.25 < value < duration - 0.25:
            points.add(round(value, 3))
    return sorted(points)


def _scene_dicts(boundaries: list[float]) -> list[dict[str, float]]:
    return [
        {"start": round(start, 3), "end": round(end, 3)}
        for start, end in itertools.pairwise(boundaries)
        if end > start
    ]


def _merge_pair(scenes: list[dict[str, float]], index: int) -> list[dict[str, float]]:
    """合并 index 与相邻的较短场景。"""
    left = scenes[index]
    right_index = index + 1 if index + 1 < len(scenes) else index - 1
    right = scenes[right_index]
    start = min(left["start"], right["start"])
    end = max(left["end"], right["end"])
    low, high = sorted((index, right_index))
    scenes[low : high + 1] = [{"start": start, "end": end}]
    return scenes


def _merge_short_scenes(scenes: list[dict[str, float]], min_seconds: float) -> list[dict[str, float]]:
    while len(scenes) > TARGET_MIN_SCENES:
        short = [
            i
            for i, scene in enumerate(scenes)
            if scene["end"] - scene["start"] < min_seconds
        ]
        if not short:
            break
        scenes = _merge_pair(scenes, short[0])
    return scenes


def _cap_scene_count(scenes: list[dict[str, float]], max_scenes: int) -> list[dict[str, float]]:
    while len(scenes) > max_scenes:
        durations = [scene["end"] - scene["start"] for scene in scenes]
        # 合并后总时长最短的相邻对，尽量少破坏真实切点。
        pair = min(range(len(scenes) - 1), key=lambda i: durations[i] + durations[i + 1])
        scenes = _merge_pair(scenes, pair)
    return scenes


def _split_longest(scenes: list[dict[str, float]], min_scenes: int) -> list[dict[str, float]]:
    """scdet 只给出 2 段时补切最长段，满足每集至少 3 个 L1 单元。"""
    while len(scenes) < min_scenes:
        index = max(range(len(scenes)), key=lambda i: scenes[i]["end"] - scenes[i]["start"])
        scene = scenes[index]
        if scene["end"] - scene["start"] < 2 * MIN_SCENE_SECONDS:
            break
        middle = round((scene["start"] + scene["end"]) / 2, 3)
        scenes[index : index + 1] = [
            {"start": scene["start"], "end": middle},
            {"start": middle, "end": scene["end"]},
        ]
    return scenes


def normalize_scenes(
    boundaries: list[float],
    duration: float,
    *,
    max_scenes: int = TARGET_MAX_SCENES,
    min_scenes: int = TARGET_MIN_SCENES,
) -> list[dict[str, float]]:
    """把原始边界归一化为 3-8 个连续场景。"""
    scenes = _scene_dicts(boundaries)
    if not scenes:
        return [{"start": 0.0, "end": round(float(duration), 3)}]
    scenes = _merge_short_scenes(scenes, MIN_SCENE_SECONDS)
    scenes = _cap_scene_count(scenes, max_scenes)
    scenes = _split_longest(scenes, min_scenes)
    return scenes


def detect_scenes(
    video_path: str | Path,
    duration: float | None = None,
    *,
    threshold: float = DEFAULT_SCENE_THRESHOLD,
    ffmpeg: str | None = None,
    timeout: int = FFMPEG_TIMEOUT,
) -> list[dict[str, float]]:
    """ffmpeg scdet 切分；失败或无边界时整片作为单场景。"""
    ffmpeg = ffmpeg or find_ffmpeg()
    if duration is None or duration <= 0:
        duration = probe_duration(video_path, ffmpeg=ffmpeg)
    duration = round(float(duration), 3)

    vf = f"select='gt(scene,{threshold})',showinfo"
    try:
        proc = run_ffmpeg(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-i",
                str(video_path),
                "-an",
                "-vf",
                vf,
                "-f",
                "null",
                "-",
            ],
            timeout=timeout,
            action="场景切分",
        )
    except FfmpegError:
        return [{"start": 0.0, "end": duration}]

    if proc.returncode != 0:
        return [{"start": 0.0, "end": duration}]

    boundaries = parse_scene_boundaries(proc.stderr or "", duration)
    if len(boundaries) <= 2:
        return [{"start": 0.0, "end": duration}]
    return normalize_scenes(boundaries, duration)

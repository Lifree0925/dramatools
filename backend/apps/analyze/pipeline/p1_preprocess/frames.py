"""场景抽帧：按场景规划首/中/尾帧并调用 ffmpeg 落盘。

低字幕剧的画面是主证据，因此每场景抽 5 帧；普通剧 4 帧，其中中点前后
两张近似「差异最大帧」，避免再跑一次帧差分析拖慢预处理。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, cast

from apps.analyze.pipeline.p1_preprocess.scenes import (
    FfmpegError,
    FfmpegUnavailable,
    find_ffmpeg,
)
from core.subprocess_utils import run_hidden

NORMAL_FRACTIONS = (0.0, 0.44, 0.56, 0.99)
LOW_SUBTITLE_FRACTIONS = (0.1, 0.3, 0.5, 0.7, 0.9)
FRAME_TIMEOUT = 120
# 容器时长常比最后可解码帧略长，尾帧必须提前一点，否则 ffmpeg 返回 0 却无输出。
FRAME_END_MARGIN = 0.25
# 短剧钩子集中在开场 3 秒，9 帧 3×3 联系表用一张图覆盖完整开场节奏。
HOOK_SHEET_SECONDS = 3.0
# showinfo 的 pts_time 输出在 stderr；只认这一种格式，其他日志行一律忽略。
_PTS_TIME_RE = re.compile(r"pts_time:([0-9.]+)")


def format_seconds(value: float) -> str:
    """文件名里的秒数保留毫秒，短场景也不会重名。"""
    text = f"{max(0.0, float(value)):.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _parse_showinfo_pts(text: str) -> list[float]:
    """从 showinfo 输出提取关键帧时间戳，去重排序后返回。"""

    moments: set[float] = set()
    for match in _PTS_TIME_RE.finditer(text or ""):
        try:
            moments.add(round(float(match.group(1)), 3))
        except ValueError:
            # [0-9.]+ 仍可能匹配 "1..2" 之类的脏文本，无法转成秒数就跳过。
            continue
    return sorted(moments)


def i_frame_timestamps(
    video_path: str | Path,
    ffmpeg: str | None = None,
    timeout: int = FRAME_TIMEOUT,
) -> list[float]:
    """只解码关键帧拿 GOP 骨架时间点；任何失败返回空列表由调用方回落。

    -skip_frame nokey 让 ffmpeg 跳过非关键帧解码，整集视频也能在秒级完成；
    关键帧天然落在镜头切换附近，比等分采样更贴近场景边界。
    """

    try:
        ffmpeg = ffmpeg or find_ffmpeg()
    except FfmpegUnavailable:
        return []
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "info",
        "-skip_frame",
        "nokey",
        "-i",
        str(video_path),
        "-vf",
        "showinfo",
        "-f",
        "null",
        "-",
    ]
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
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    return _parse_showinfo_pts(proc.stderr or "")


def _uniform_moment(start: float, end: float, fraction: float) -> float:
    """按比例取时刻并收敛到可解码范围；均匀回落与补帧共用同一套边界逻辑。"""

    moment = round(start + (end - start) * fraction, 3)
    if end - start > FRAME_END_MARGIN * 2:
        moment = min(moment, round(end - FRAME_END_MARGIN, 3))
    if moment >= end:
        moment = round(max(start, end - 0.05), 3)
    return moment


def _candidate_moments(
    candidates: list[float],
    fractions: tuple[float, ...],
    start: float,
    end: float,
) -> list[float]:
    """优先取 I 帧首尾，再按索引均匀补足目标帧数，不足时用均匀时刻补齐。"""

    target = len(fractions)
    selected = [candidates[0]]
    if len(candidates) > 1:
        selected.append(candidates[-1])
    middle = candidates[1:-1]
    need = target - len(selected)
    if need > 0 and middle:
        if need >= len(middle):
            selected.extend(middle)
        elif need == 1:
            selected.append(middle[len(middle) // 2])
        else:
            step = (len(middle) - 1) / (need - 1)
            selected.extend(middle[round(index * step)] for index in range(need))

    seen = {format_seconds(moment) for moment in selected}
    for fraction in fractions:
        if len(selected) >= target:
            break
        moment = _uniform_moment(start, end, fraction)
        seconds = format_seconds(moment)
        if seconds in seen:
            continue
        seen.add(seconds)
        selected.append(moment)
    return sorted(selected)


def plan_frames(
    scenes: list[dict[str, float]],
    *,
    episode: int = 1,
    low_subtitle: bool = False,
    start_index: int = 1,
    i_times: list[float] | None = None,
) -> list[dict[str, object]]:
    """返回逐帧计划；filename 即 episodes JSON 中引用的相对文件名。

    i_times 为整片 I 帧时刻：场景内有候选时优先用关键帧骨架，候选不足或
    没有候选时完全回落原有均匀采样，保证老视频/异常输出行为不变。
    """

    fractions = LOW_SUBTITLE_FRACTIONS if low_subtitle else NORMAL_FRACTIONS
    keyframes = sorted({round(float(value), 3) for value in i_times or []})
    plans: list[dict[str, object]] = []
    for offset, scene in enumerate(scenes):
        scene_number = start_index + offset
        start = float(scene["start"])
        end = float(scene["end"])
        candidates = [
            moment
            for moment in keyframes
            if start + 0.05 < moment < end - FRAME_END_MARGIN
        ]
        if candidates:
            moments = _candidate_moments(candidates, fractions, start, end)
        else:
            moments = []
            seen: set[str] = set()
            for fraction in fractions:
                moment = _uniform_moment(start, end, fraction)
                seconds = format_seconds(moment)
                if seconds in seen:
                    continue
                seen.add(seconds)
                moments.append(moment)
        for moment in moments:
            seconds = format_seconds(moment)
            plans.append(
                {
                    "scene_index": scene_number,
                    "scene_id": f"EP{episode}-S{scene_number}",
                    "time": moment,
                    "filename": f"ep{episode}_s{scene_number}_{seconds}.jpg",
                }
            )
    return plans


def plan_hook_sheet(
    scene0: dict[str, float], *, episode: int = 1
) -> dict[str, object] | None:
    """规划第一场景开场的 3×3 联系表；开场不足 1 秒时不值得单独拼图。"""

    try:
        start = float(scene0["start"])
        end = float(scene0["end"])
    except (KeyError, TypeError, ValueError):
        return None
    span = min(end - FRAME_END_MARGIN, start + HOOK_SHEET_SECONDS) - start
    if span < 1.0:
        return None
    return {
        "scene_id": str(scene0.get("id") or f"EP{episode}-S1"),
        "time": round(start, 3),
        "span": round(span, 3),
        "filename": f"ep{episode}_hook_sheet.jpg",
        "kind": "hook_sheet",
    }


def extract_hook_sheet(
    video_path: str | Path,
    plan: dict[str, object],
    output_dir: str | Path,
    *,
    ffmpeg: str | None = None,
    timeout: int = FRAME_TIMEOUT,
) -> tuple[bool, str]:
    """一次 ffmpeg 调用把开场若干帧拼成 3×3 联系表；失败只返回原因不抛出。"""

    try:
        ffmpeg = ffmpeg or find_ffmpeg()
    except FfmpegUnavailable as exc:
        return False, str(exc)

    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    output = target_dir / Path(str(plan["filename"])).name
    start = float(cast(Any, plan["time"]))
    # 外部只按场景起点传计划时也能工作；正常路径由 plan_hook_sheet 带 span。
    span = float(cast(Any, plan.get("span") or HOOK_SHEET_SECONDS))
    # 9 帧均匀铺满 span，select 兜底防止 fps 取整多出第 10 帧导致拼图输出多张。
    vf = (
        f"fps=9/{span:.3f},select='lt(n,9)',"
        "scale=320:180,tile=3x3:padding=2:color=black"
    )
    command = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(video_path),
        "-t",
        f"{span:.3f}",
        "-vf",
        vf,
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(output),
    ]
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
        return False, f"联系表抽帧超时（{timeout}s）"
    except OSError as exc:
        return False, f"ffmpeg 无法启动：{exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return False, detail[-1] if detail else f"exit {proc.returncode}"
    if not output.is_file() or output.stat().st_size == 0:
        return False, "联系表输出为空文件"
    return True, ""


def extract_frames(
    video_path: str | Path,
    plans: list[dict[str, object]],
    output_dir: str | Path,
    *,
    ffmpeg: str | None = None,
    timeout: int = FRAME_TIMEOUT,
) -> tuple[list[dict[str, object]], list[str]]:
    """按计划逐帧抽取，单帧失败只记警告，不影响其余场景。"""
    ffmpeg = ffmpeg or find_ffmpeg()
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    generated: list[dict[str, object]] = []
    warnings: list[str] = []
    for plan in plans:
        output = target_dir / str(plan["filename"])
        command = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            # 放在 -i 前做快速 seek，长视频逐帧抽也能保持秒级响应。
            "-ss",
            f"{float(cast(Any, plan['time'])):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output),
        ]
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
            warnings.append(f"抽帧超时：{plan['filename']}（{timeout}s）")
            continue
        except OSError as exc:
            raise FfmpegError(f"ffmpeg 抽帧无法启动：{exc}") from exc

        if proc.returncode == 0 and output.is_file() and output.stat().st_size > 0:
            generated.append(plan)
        else:
            detail = (proc.stderr or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit {proc.returncode}"
            warnings.append(f"抽帧失败：{plan['filename']}（{reason}）")
    return generated, warnings

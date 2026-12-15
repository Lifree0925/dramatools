"""P1 预处理编排入口。

流程：本地/URL 取 CC → 无 CC 走云端 ASR → 覆盖率质量门 → ffmpeg 场景切分
→ 每场景抽帧 → 写 episodes.json。ASR 缺 Key 属于可降级状态：仍然完成切分
和抽帧，产物带 asr_missing=true；API 层返回 200 由前端提示配置 ASR。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from apps.analyze.pipeline.p1_preprocess.asr import AsrConfigError, AsrError, transcribe
from apps.analyze.pipeline.p1_preprocess.cc_probe import probe_cc
from apps.analyze.pipeline.p1_preprocess.coverage import classify_coverage, coverage_ratio
from apps.analyze.pipeline.p1_preprocess.frames import (
    extract_frames,
    extract_hook_sheet,
    i_frame_timestamps,
    plan_frames,
    plan_hook_sheet,
)
from apps.analyze.pipeline.p1_preprocess.scenes import (
    FfmpegError,
    FfmpegUnavailable,
    detect_scenes,
    probe_duration,
)
from core.config import settings

logger = logging.getLogger(__name__)


class PreprocessError(RuntimeError):
    """预处理输入不满足时的友好错误。"""


def _resolve_video_path(video) -> Path:
    raw = getattr(video, "file_path", None) or getattr(video, "original_path", None)
    if not raw:
        raise PreprocessError("视频缺少本地文件路径，请先完成下载或手动导入")
    path = Path(str(raw))
    if not path.is_file():
        # Agent A 可能存相对 data_dir 的路径，兼容两种写法。
        candidate = settings.data_dir / path
        if candidate.is_file():
            path = candidate
    if not path.is_file():
        raise PreprocessError(f"视频文件不存在：{path}")
    return path


def _resolve_duration(video, path: Path) -> float:
    raw = getattr(video, "duration_s", None)
    try:
        duration = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    if duration > 0:
        return round(duration, 3)
    return probe_duration(path)


def _work_dir(video_id) -> Path:
    return settings.data_dir / "work" / str(video_id)


def _load_cached(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, path)


def _scene_subtitles(segments: list[dict], start: float, end: float, source: str) -> list[str]:
    texts: list[str] = []
    for segment in segments:
        if segment.get("source") != source:
            continue
        try:
            seg_start = float(segment["start"])
            seg_end = float(segment["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if seg_start < end and seg_end > start:
            text = str(segment.get("text") or "").strip()
            if text:
                texts.append(text)
    return texts


def preprocess_video(video, *, force: bool = False, db=None) -> dict:
    """对单集视频执行完整 P1，返回并落盘 episodes JSON。"""
    video_id = getattr(video, "id", None)
    if video_id is None:
        raise PreprocessError("视频记录缺少 id，无法建立工作目录")

    episodes_path = _work_dir(video_id) / "episodes.json"
    if not force:
        cached = _load_cached(episodes_path)
        if cached is not None:
            return cached

    path = _resolve_video_path(video)
    duration = _resolve_duration(video, path)
    if duration <= 0:
        raise PreprocessError("视频时长为 0，无法预处理")

    warnings: list[str] = []
    asr_missing = False

    cc_segments = probe_cc(video)
    subtitle_sources: list[str] = []
    if cc_segments:
        segments = cc_segments
        subtitle_sources = ["cc"]
    else:
        segments = []
        try:
            segments = transcribe(path, duration=duration, db=db)
            if segments:
                subtitle_sources = ["asr"]
        except AsrConfigError as exc:
            asr_missing = True
            warnings.append(str(exc))
        except AsrError as exc:
            # 调用失败与缺配置同语义：台词通道没产出，前端按无台词提示
            asr_missing = True
            warnings.append(f"ASR 转写失败，已按无台词继续：{exc}")

    ratio = coverage_ratio(segments, duration)
    coverage_level, low_subtitle = classify_coverage(ratio)

    try:
        scenes = detect_scenes(path, duration=duration)
    except FfmpegUnavailable:
        raise
    except FfmpegError as exc:
        warnings.append(f"场景切分异常，整片作为单场景：{exc}")
        scenes = [{"start": 0.0, "end": round(duration, 3)}]

    # I 帧骨架只是一层更贴近镜头切换的采样偏好；解析不到就回落均匀采样，
    # 不能因为 ffmpeg 输出格式差异阻断整条预处理。
    i_times = i_frame_timestamps(path)
    if not i_times:
        warnings.append("未探测到 I 帧，抽帧回落均匀采样")
    frame_plans = plan_frames(
        scenes, episode=1, low_subtitle=low_subtitle, i_times=i_times
    )
    work_dir = _work_dir(video_id)
    frames_dir = work_dir / "frames"
    try:
        generated, frame_warnings = extract_frames(path, frame_plans, frames_dir)
        warnings.extend(frame_warnings)
    except FfmpegUnavailable:
        raise
    except FfmpegError as exc:
        generated = []
        warnings.append(f"抽帧失败：{exc}")

    hook_plan = plan_hook_sheet(scenes[0], episode=1) if scenes else None
    hook_sheet = ""
    if hook_plan is not None:
        ok, reason = extract_hook_sheet(path, hook_plan, frames_dir)
        if ok:
            hook_sheet = str(hook_plan["filename"])
        else:
            warnings.append(f"开场联系表生成失败：{reason}")

    # 强制重跑时抽帧规格可能变化（如低字幕 5 帧改成 4 帧），清掉未引用的旧帧。
    referenced = {str(plan["filename"]) for plan in generated}
    if hook_sheet:
        referenced.add(hook_sheet)
    if frames_dir.is_dir():
        for stale in frames_dir.glob("*.jpg"):
            # anchor_* 是锚点裁剪图，不是抽帧产物；删除会让已落盘注册表
            # 指向的参照帧失效，而锚点缓存命中又不会重新生成。
            if stale.name in referenced or stale.name.startswith("anchor_"):
                continue
            stale.unlink(missing_ok=True)

    frames_by_scene: dict[str, list[str]] = {}
    for plan in generated:
        frames_by_scene.setdefault(str(plan["scene_id"]), []).append(str(plan["filename"]))
    # 联系表属于第一场景的证据，追加在现有帧之后，不改动既有帧的顺序与结构。
    if hook_sheet and hook_plan is not None:
        frames_by_scene.setdefault(str(hook_plan["scene_id"]), []).append(hook_sheet)

    asr_used = "asr" in subtitle_sources
    scene_payload = []
    for offset, scene in enumerate(scenes, start=1):
        scene_id = f"EP1-S{offset}"
        start = float(scene["start"])
        end = float(scene["end"])
        subtitle = _scene_subtitles(segments, start, end, "cc" if cc_segments else "asr")
        scene_payload.append(
            {
                "id": scene_id,
                "start": round(start, 3),
                "end": round(end, 3),
                "subtitle": subtitle,
                "asr_text": " ".join(subtitle) if asr_used else "",
                "frames": frames_by_scene.get(scene_id, []),
            }
        )

    result = {
        "ep": 1,
        "duration": round(duration, 3),
        "video_id": video_id,
        "coverage": round(ratio, 4),
        "coverage_level": coverage_level,
        "subtitle_sources": subtitle_sources,
        "asr_pending_review": asr_used,
        "low_subtitle": low_subtitle,
        "scenes": scene_payload,
        # 以下字段供 API 层与渲染层判断降级状态，不影响 6.2 schema 的必填键。
        "asr_missing": asr_missing,
        "warnings": warnings,
    }
    _write_json(episodes_path, result)
    return result

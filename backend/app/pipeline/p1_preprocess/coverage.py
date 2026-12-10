"""台词覆盖率质量门。

覆盖率按台词区间的并集计算：同一时间被 CC 与 ASR 同时覆盖时不能重复计时，
因此必须先合并重叠区间再除以视频总时长。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

Segment = dict[str, object]

HIGH_COVERAGE = 0.9
MID_COVERAGE = 0.6


def merge_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """合并重叠或首尾相接的区间。"""
    ordered = sorted((float(start), float(end)) for start, end in intervals if end > start)
    merged: list[tuple[float, float]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def covered_duration(segments: Iterable[Segment], duration: float) -> float:
    """返回被台词覆盖的总秒数（截断到视频时长内）。"""
    if duration <= 0:
        return 0.0
    intervals = []
    for segment in segments:
        try:
            start = max(0.0, float(cast(Any, segment["start"])))
            end = min(float(duration), float(cast(Any, segment["end"])))
        except (KeyError, TypeError, ValueError):
            continue
        if end > start:
            intervals.append((start, end))
    return sum(end - start for start, end in merge_intervals(intervals))


def coverage_ratio(segments: Iterable[Segment], duration: float) -> float:
    """台词覆盖时长 / 视频时长，范围 0-1。"""
    if duration <= 0:
        return 0.0
    segments = list(segments)
    return min(1.0, max(0.0, covered_duration(segments, duration) / duration))


def classify_coverage(ratio: float) -> tuple[str, bool]:
    """按开发文档 6.2 分档：>=90% 高、60-90% 中、<60% 低字幕剧。

    返回 (level, low_subtitle)；低字幕剧需要把 L1 画面证据升为主证据。
    """
    if ratio >= HIGH_COVERAGE:
        return "high", False
    if ratio >= MID_COVERAGE:
        return "mid", False
    return "low", True

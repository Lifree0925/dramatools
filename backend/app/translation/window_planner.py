"""翻译窗口规划（从 mangatrans window_planner.rs 逐行移植）。

切分优先级：窗口内跨场景连续累积（场景边界不切），仅在窗口已足够大时
才允许在章节边界切窗，另保留字符数软上限。outline 段只作为文档结构，
不进入翻译窗口。
"""

from typing import Any

# 参照默认 1800 的窗口过小：一部 10 万字剧本切成近百窗，模型每窗只能看到
# 两三句台词，跨台词人物语气与场景连贯性差。放大到 6000（约一集半的量），
# 输入仍远低于各提供商上下文上限，输出估算也远低于 8192 的请求上限。
DEFAULT_WINDOW_MAX_CHARS = 6000

# 章节软切阈值：窗口累积超过该值后，遇到新章节边界才切窗。
# 低于阈值时跨章节合并，避免短章节（本剧平均约 1200 字/章）碎片化。
# 取上限的 60%：约 3500 字/窗，7 万字剧本可压到 20 窗上下。
CHAPTER_SOFT_CUT_CHARS = DEFAULT_WINDOW_MAX_CHARS * 3 // 5

_UNSET = object()


def build_windows(
    segments: list[dict[str, Any]],
    window_max_chars: int = DEFAULT_WINDOW_MAX_CHARS,
) -> list[list[dict[str, Any]]]:
    """把有序源片段切成窗口；返回的窗口保持输入顺序。"""
    soft_cut = max(1, window_max_chars * 3 // 5)
    windows: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    last_chapter: str | object | None = _UNSET

    for seg in segments:
        if seg.get("segment_type") == "outline":
            continue
        seg_chars = len(seg.get("source_text") or "")

        # 场景边界不切；章节边界仅在窗口够大时软切
        chapter_id = seg.get("chapter_id")
        if (
            last_chapter is not _UNSET
            and last_chapter is not None
            and chapter_id is not None
            and chapter_id != last_chapter
            and current
            and size >= soft_cut
        ):
            windows.append(current)
            current = []
            size = 0

        if current and size + seg_chars > window_max_chars:
            windows.append(current)
            current = []
            size = 0

        current.append(seg)
        size += seg_chars
        last_chapter = chapter_id

    if current:
        windows.append(current)
    return windows

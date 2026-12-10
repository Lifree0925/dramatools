"""翻译窗口规划（从 mangatrans window_planner.rs 逐行移植）。

切分优先级：先按章节/场景边界硬切，再按源文字符数限制切分；outline 段
只作为文档结构，不进入翻译窗口。
"""

from typing import Any

# 参照 BackendConfig 的 MT_WINDOW_MAX_CHARS 默认 1800（下限是 window_min 1200）；
# 本模块允许调用方显式传入，默认值保持与参照配置一致。
DEFAULT_WINDOW_MAX_CHARS = 1800

_UNSET = object()


def build_windows(
    segments: list[dict[str, Any]],
    window_max_chars: int = DEFAULT_WINDOW_MAX_CHARS,
) -> list[list[dict[str, Any]]]:
    """把有序源片段切成窗口；返回的窗口保持输入顺序。"""
    windows: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    # Option<Option<String>> 的三态：未见过段 / 见过且为空 / 见过且有值
    last_chapter: str | object | None = _UNSET
    last_scene: str | object | None = _UNSET

    for seg in segments:
        if seg.get("segment_type") == "outline":
            continue
        seg_chars = len(seg.get("source_text") or "")
        hard_cut = False
        if last_chapter is not _UNSET and last_scene is not _UNSET:
            hard_cut = (
                (last_chapter is not None and last_chapter != seg.get("chapter_id"))
                or (last_scene is not None and last_scene != seg.get("scene_id"))
                or (last_chapter is None and seg.get("chapter_id") is not None and bool(current))
            )
        if hard_cut and current:
            windows.append(current)
            current = []
            size = 0
        if current and size + seg_chars > window_max_chars:
            windows.append(current)
            current = []
            size = 0
        current.append(seg)
        size += seg_chars
        last_chapter = seg.get("chapter_id")
        last_scene = seg.get("scene_id")

    if current:
        windows.append(current)
    return windows

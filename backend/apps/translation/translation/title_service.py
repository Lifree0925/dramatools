"""源文标题识别与保留（从 mangatrans title_service.rs 逐行移植）。

标题只从文档前部少量片段里提取：有章节行即视为已进入正文；标题行必须
足够短且不含场景提示，避免把正文或人物表当成片名。
"""

import re
from dataclasses import dataclass
from typing import Any

CHAPTER_RE = re.compile(r"(?i)^(?:第\s*[0-9一二三四五六七八九十百]+\s*[集話话回章]|Chapter\s+\d+)")
SCENE_RE = re.compile(r"(?i)^\d+\s*[-–]\s*\d+|^(?:INT\.|EXT\.|内景|外景|场景|镜头|第\s*\d+\s*场)")
META_RE = re.compile(r"^\s*(?:编剧|作者|原著|类型|集数|出品|导演|主演|人物|角色|简介|摘要)\s*[：:]")
MARKUP_RE = re.compile(r"^\s*#{1,6}\s*")
SCENE_HINT_RE = re.compile(r"[·・]|内景|外景|室内|室外|日内|夜内|日外|夜外|清晨|黄昏|深夜|午夜")
EN_LINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\s'’&.,:!?()\[\]\-–—]*$")
EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
EN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’&.,!?:\- ]{1,120}")
CJK_RUN_RE = re.compile(r"[一-鿿][一-鿿0-9：:·…—–\- ]{1,80}")
CJK_CHAR_RE = re.compile(r"[一-鿿]")

FRONT_MATTER_MARKERS = ("故事大纲", "人物小传", "Story Outline", "Character Bios")


@dataclass
class SourceTitle:
    english_title: str
    chinese_title: str | None
    segment_ids: list[str]


def _rust_lines(text: str) -> list[str]:
    # 参照用 str::lines：只按 \n 切分并去掉行尾 \r，不识别 Python splitlines
    # 额外支持的 \v/\f/Unicode 行分隔符；空文本不产生行。
    if not text:
        return []
    parts = text.split("\n")
    if text.endswith("\n"):
        parts.pop()
    return [part.removesuffix("\r") for part in parts]


def clean_line(value: str) -> str:
    stripped = MARKUP_RE.sub("", value.strip())
    return stripped.strip(" \t\"'“”‘’《》")


def clean_lines(text: str) -> list[str]:
    return [line for line in map(clean_line, _rust_lines(text)) if line]


def english_title(text: str) -> str | None:
    for line in clean_lines(text):
        if (
            len(line) > 160
            or META_RE.search(line)
            or SCENE_RE.search(line)
            or CHAPTER_RE.search(line)
        ):
            continue
        if EN_LINE_RE.search(line):
            total_word_chars = sum(len(match.group(0)) for match in EN_WORD_RE.finditer(line))
            if total_word_chars >= 2:
                return line.strip(" -.,:!?")
        for match in EN_RUN_RE.finditer(line):
            candidate = match.group(0).strip(" -.,:!?()[]")
            word_count = len(EN_WORD_RE.findall(candidate))
            if word_count >= 2:
                return candidate
    return None


def chinese_title(text: str) -> str | None:
    for line in clean_lines(text):
        if (
            META_RE.search(line)
            or CHAPTER_RE.search(line)
            or SCENE_HINT_RE.search(line)
            or line in FRONT_MATTER_MARKERS
        ):
            continue
        for match in CJK_RUN_RE.finditer(line):
            candidate = match.group(0).strip(" ：:·…—–-")
            if len(CJK_CHAR_RE.findall(candidate)) >= 2:
                return candidate
    return None


def detect_source_title(segments: list[dict[str, Any]]) -> SourceTitle | None:
    ordered = sorted(segments, key=lambda seg: seg.get("segment_no", 0))
    title_ids: list[str] = []
    for seg in ordered:
        segment_no = seg.get("segment_no", 0)
        if segment_no > 8:
            break
        if seg.get("segment_type") == "dialogue":
            break
        source_text = seg.get("source_text") or ""
        if not source_text.strip():
            continue
        lines = clean_lines(source_text)
        if any(CHAPTER_RE.search(line) for line in lines):
            break
        has_front_matter = any(marker in source_text for marker in FRONT_MATTER_MARKERS)
        if (len(lines) > 4 or any(len(line) > 160 for line in lines)) and not has_front_matter:
            continue
        if any(SCENE_HINT_RE.search(line) for line in lines):
            continue
        english = english_title(source_text)
        if english is None:
            continue
        title_ids.append(seg["id"])
        return SourceTitle(
            english_title=english,
            chinese_title=chinese_title(source_text),
            segment_ids=title_ids,
        )
    return None


def preserved_title_for_segment(
    segment_no: int,
    segment_type: str,
    source_text: str,
    max_segment_no: int,
) -> str | None:
    """标题片段返回英文原标题；调用方据此确定性覆盖模型译文。"""
    if segment_no > max_segment_no or segment_type == "dialogue":
        return None
    lines = clean_lines(source_text)
    if not lines or len(lines) > 4 or any(len(line) > 160 for line in lines):
        return None
    if any(CHAPTER_RE.search(line) or SCENE_HINT_RE.search(line) for line in lines):
        return None
    return english_title(source_text)

"""剧本行分类与分段解析器。

从 mangatrans 的 script_parser.rs 逐行移植，行为与偏移语义保持一致：
所有偏移都是 Unicode 标量（Python 码点）计数。
"""

import re
from dataclasses import dataclass, field

PARSER_VERSION = "1.3.0"

RULE_CHAPTER = "chapter_title"
RULE_SCENE_BRACKET = "scene_bracket"
RULE_SCENE_LOC = "scene_location"
RULE_SCENE_SEP = "scene_separator"
RULE_CAST_LIST = "cast_list"
RULE_OUTLINE = "outline"
RULE_DIALOGUE = "dialogue"
RULE_PAREN = "parenthetical"
RULE_NARRATIVE = "narrative"
RULE_OTHER = "other"

# 数字类保持 \d：Rust regex crate 的 \d 默认即 Unicode 十进制数字语义，
# 与 Python re 的 \d 一致，全角数字（第１集）也要按章节标题识别。
CHAPTER_RE = re.compile(
    r"(?i)^(?:#{0,6}\s*第\s*[\d一二三四五六七八九十百千零两]+\s*[集章回幕].*"
    r"|Chapter\s+\d+.*)$"
)
SCENE_BRACKET_RE = re.compile(r"^[【〔\[](.{1,80})[】〕\]]$")
SCENE_HINT_RE = re.compile(
    r"[·・]|内景|外景|室内|室外|日内|夜内|日外|夜外|清晨|黄昏|深夜|午夜|白天|夜晚"
    r"|场景|地点|摄影棚|外场"
)
SCENE_LOC_RE = re.compile(
    r"^(?:内景|外景|日内|夜内|日外|夜外|场景|镜头|第\d+场|第[\u4e00-\u9fa5]+场)[：:\s]"
)
SCENE_NUMBERED_RE = re.compile(r"^\d{1,4}\s*[-–—－]\s*\d{1,4}\s+\S.*$")
SCENE_SEP_RE = re.compile(r"^[-—–]{3,}\s*$")
DIALOGUE_RE = re.compile(
    r"""^([^\s：:（）()【】\[.\]"'’“”]{1,24})\s*(?:（[^）]{1,40}）)?[：:](\s*.*)$"""
)
PAREN_RE = re.compile(r"^（[^）]{1,200}）\s*$")
CAST_LIST_RE = re.compile(r"^(?:人物|角色|出场人物|登场人物|主要人物)\s*[：:]")
OUTLINE_START_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:故事大纲|剧情大纲|大纲|故事梗概|剧情梗概|人物小传"
    r"|人物介绍|角色介绍|角色名单)(?:\s*[：:].*)?\s*$"
)
OUTLINE_END_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:正文|剧本正文|故事正文)(?:\s*[：:].*)?\s*$"
)
PUNCT_ONLY_RE = re.compile(r"^[。．.！!？?…]{1,4}$")
JUNK_RE = re.compile(
    r"^(?:vi:[\s\S]*|[a-z]{2,3}:[^\s:]{2,}.*|https?://.*|\d{1,5})$"
)


@dataclass
class SegmentBlock:
    seg_type: str
    text: str
    start: int  # 字符偏移
    end: int
    rule_id: str
    speaker: str | None
    chapter_no: int
    scene_no: int


@dataclass
class ChapterBlock:
    no: int
    title: str
    start: int
    end: int
    rule_id: str


@dataclass
class SceneBlock:
    chapter_no: int
    no: int
    heading: str | None
    start: int
    end: int


@dataclass
class ParseReport:
    total_chars: int = 0
    covered_chars: int = 0
    uncovered_chars: int = 0
    chapter_count: int = 0
    scene_count: int = 0
    dialogue_count: int = 0
    narrative_count: int = 0
    heading_count: int = 0
    other_count: int = 0
    anomalies: list[str] = field(default_factory=list)
    parser_version: str = ""
    coverage_ok: bool = False


@dataclass
class ParseResult:
    chapters: list[ChapterBlock]
    scenes: list[SceneBlock]
    segments: list[SegmentBlock]
    report: ParseReport


def classify_line(line: str) -> tuple[str, str, str | None]:
    stripped = line.strip()
    if not stripped:
        return "blank", "", None
    if PUNCT_ONLY_RE.search(stripped):
        return "punct_only", "punct_only", None
    if JUNK_RE.search(stripped):
        return "junk", "junk", None
    if stripped.startswith("△"):
        return "narrative", RULE_NARRATIVE, None
    if CAST_LIST_RE.search(stripped):
        return "narrative", RULE_CAST_LIST, None
    if CHAPTER_RE.search(stripped):
        return "heading", RULE_CHAPTER, None
    bracket = SCENE_BRACKET_RE.search(stripped)
    if bracket:
        inner = bracket.group(1) or ""
        # 括号里带冒号更像动作/对白提示，只有命中场景词才当场景头
        if "：" in stripped or ":" in stripped or not SCENE_HINT_RE.search(inner):
            return "narrative", RULE_PAREN, None
        return "heading", RULE_SCENE_BRACKET, None
    if (SCENE_LOC_RE.search(stripped) or SCENE_NUMBERED_RE.search(stripped)) and len(stripped) <= 80:
        return "heading", RULE_SCENE_LOC, None
    if SCENE_SEP_RE.search(stripped):
        return "heading", RULE_SCENE_SEP, None
    dialogue = DIALOGUE_RE.search(stripped)
    if dialogue:
        speaker = dialogue.group(1)
        tail = dialogue.group(2) or ""
        if tail.strip():
            return "dialogue", RULE_DIALOGUE, speaker
        return "other", RULE_OTHER, speaker
    if PAREN_RE.search(stripped):
        return "narrative", RULE_PAREN, None
    return "narrative", RULE_NARRATIVE, None


def first_content_line(text: str) -> str:
    # 参照用 str::lines()，只认 \n 行界；splitlines() 还会在 \x85/\v/\f 处切开，
    # 规范化后的文本虽然只有 \n，这里仍按 \n 切以保持同一语义。
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def mark_outline_segments(segments: list[SegmentBlock]) -> None:
    active = False
    for seg in segments:
        first_line = first_content_line(seg.text)
        if not active:
            if OUTLINE_START_RE.search(first_line):
                active = True
                seg.seg_type = "outline"
                seg.rule_id = RULE_OUTLINE
                seg.speaker = None
            continue
        if OUTLINE_END_RE.search(first_line) or seg.seg_type == "heading":
            active = False
            continue
        seg.seg_type = "outline"
        seg.rule_id = RULE_OUTLINE
        seg.speaker = None


def split_lines_keepends(text: str) -> list[str]:
    """按 \n 切分并保留行尾换行，等价于 Rust 的 split_inclusive('\n')。

    不能用 str.splitlines(keepends=True)：它把 \x85、\v、\f、\x1c 等也当行界，
    会产生参照不存在的行切分，进而破坏偏移与覆盖校验。
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def parse_script(text: str) -> ParseResult:
    lines = split_lines_keepends(text)
    if not lines:
        return ParseResult(
            chapters=[],
            scenes=[],
            segments=[],
            report=ParseReport(parser_version=PARSER_VERSION, coverage_ok=True),
        )

    total_chars = len(text)
    chapters: list[ChapterBlock] = []
    scenes: list[SceneBlock] = []
    segments: list[SegmentBlock] = []
    anomalies: list[str] = []

    chapter_no = 0
    scene_no = 0
    pos = 0
    has_explicit_chapter = any(CHAPTER_RE.search(line.strip()) for line in lines)

    buf = ""
    buf_start = 0
    outline_active = False
    outline_buf = ""
    outline_start = 0

    def flush_narrative(end: int) -> None:
        nonlocal buf
        if buf:
            segments.append(
                SegmentBlock(
                    seg_type="narrative",
                    text=buf,
                    start=buf_start,
                    end=end,
                    rule_id=RULE_NARRATIVE,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            buf = ""

    def flush_outline(end: int) -> None:
        nonlocal outline_buf
        if outline_buf:
            segments.append(
                SegmentBlock(
                    seg_type="outline",
                    text=outline_buf,
                    start=outline_start,
                    end=end,
                    rule_id=RULE_OUTLINE,
                    speaker=None,
                    chapter_no=0,
                    scene_no=0,
                )
            )
            outline_buf = ""

    def ensure_chapter() -> None:
        # 没有显式章节时先建一个空标题的第 1 章；之后遇到首个显式章节
        # 会把这一章弹掉并把已产出片段的归属改到真正的第 1 章
        nonlocal chapter_no
        if chapter_no == 0 and not has_explicit_chapter:
            chapter_no = 1
            chapters.append(
                ChapterBlock(no=1, title="", start=0, end=0, rule_id=RULE_OTHER)
            )

    for raw_line in lines:
        line_chars = len(raw_line)
        line = raw_line.removesuffix("\n")
        content = line.strip()
        ltype, rule, speaker = classify_line(line)

        if outline_active:
            if ltype == "blank":
                outline_buf += raw_line
                pos += line_chars
                continue
            if OUTLINE_END_RE.search(content) or ltype == "heading":
                flush_outline(pos)
                outline_active = False
            else:
                outline_buf += raw_line
                pos += line_chars
                continue

        if OUTLINE_START_RE.search(content):
            flush_narrative(pos)
            ensure_chapter()
            outline_active = True
            outline_start = pos
            outline_buf += raw_line
            pos += line_chars
            continue

        if ltype == "blank":
            flush_narrative(pos)
            if segments:
                segments[-1].end = pos + line_chars
                segments[-1].text += raw_line
            else:
                if not buf:
                    buf_start = pos
                buf += raw_line
            pos += line_chars
            continue

        if ltype in ("punct_only", "junk"):
            # 标点/垃圾行并入上一个片段，不能单独成段，否则会破坏覆盖
            if segments:
                segments[-1].end = pos + line_chars
                segments[-1].text += raw_line
            else:
                if not buf:
                    buf_start = pos
                buf += raw_line
            pos += line_chars
            continue

        if ltype == "heading" and rule == RULE_CHAPTER:
            flush_narrative(pos)
            if (
                len(chapters) == 1
                and chapters[0].rule_id == RULE_OTHER
                and not chapters[0].title.strip()
            ):
                chapters.pop()
                for seg in segments:
                    seg.chapter_no = 1
                chapter_no = 0
            chapter_no += 1
            scene_no = 0
            chapters.append(
                ChapterBlock(
                    no=chapter_no,
                    title=content,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                )
            )
            segments.append(
                SegmentBlock(
                    seg_type="heading",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            pos += line_chars
            continue

        if ltype == "heading" and rule in (RULE_SCENE_BRACKET, RULE_SCENE_LOC):
            flush_narrative(pos)
            ensure_chapter()
            scene_no += 1
            scenes.append(
                SceneBlock(
                    chapter_no=chapter_no,
                    no=scene_no,
                    heading=content,
                    start=pos,
                    end=pos + line_chars,
                )
            )
            segments.append(
                SegmentBlock(
                    seg_type="heading",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            pos += line_chars
            continue

        if ltype == "heading" and rule == RULE_SCENE_SEP:
            flush_narrative(pos)
            ensure_chapter()
            scene_no += 1
            scenes.append(
                SceneBlock(
                    chapter_no=chapter_no,
                    no=scene_no,
                    heading=None,
                    start=pos,
                    end=pos + line_chars,
                )
            )
            segments.append(
                SegmentBlock(
                    seg_type="heading",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            pos += line_chars
            continue

        if ltype == "dialogue":
            flush_narrative(pos)
            ensure_chapter()
            segments.append(
                SegmentBlock(
                    seg_type="dialogue",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=speaker,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            pos += line_chars
            continue

        if ltype == "narrative" and rule == RULE_CAST_LIST:
            flush_narrative(pos)
            ensure_chapter()
            segments.append(
                SegmentBlock(
                    seg_type="narrative",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            pos += line_chars
            continue

        if ltype == "other":
            flush_narrative(pos)
            ensure_chapter()
            segments.append(
                SegmentBlock(
                    seg_type="other",
                    text=raw_line,
                    start=pos,
                    end=pos + line_chars,
                    rule_id=rule,
                    speaker=None,
                    chapter_no=chapter_no,
                    scene_no=scene_no,
                )
            )
            preview = content[:30]
            anomalies.append(f"偏移 {pos}：无法套用格式的行（已保留原文）：{preview}")
            pos += line_chars
            continue

        # narrative
        ensure_chapter()
        if not buf:
            buf_start = pos
        buf += raw_line
        pos += line_chars

    flush_narrative(pos)
    flush_outline(pos)
    mark_outline_segments(segments)

    for i in range(len(chapters)):
        chapters[i].end = chapters[i + 1].start if i + 1 < len(chapters) else total_chars
    for i in range(len(scenes)):
        ch_no = scenes[i].chapter_no
        ch_end = next((c.end for c in chapters if c.no == ch_no), total_chars)
        nxt = scenes[i + 1].start if i + 1 < len(scenes) else total_chars
        scenes[i].end = min(ch_end, nxt)

    covered = 0
    prev_end = 0
    ok = True
    for seg in segments:
        if seg.start != prev_end:
            ok = False
            anomalies.append(f"覆盖缺口：期望 {prev_end}，实际 {seg.start}")
        prev_end = seg.end
        covered += max(seg.end - seg.start, 0)
    if prev_end != total_chars:
        ok = False
        anomalies.append(f"覆盖缺口：末尾期望 {total_chars}，实际 {prev_end}")

    report = ParseReport(
        total_chars=total_chars,
        covered_chars=covered,
        uncovered_chars=max(total_chars - covered, 0),
        chapter_count=len(chapters),
        scene_count=len(scenes),
        dialogue_count=sum(1 for s in segments if s.seg_type == "dialogue"),
        narrative_count=sum(1 for s in segments if s.seg_type == "narrative"),
        heading_count=sum(1 for s in segments if s.seg_type == "heading"),
        other_count=sum(1 for s in segments if s.seg_type == "other"),
        anomalies=anomalies,
        parser_version=PARSER_VERSION,
        coverage_ok=ok,
    )
    return ParseResult(chapters=chapters, scenes=scenes, segments=segments, report=report)

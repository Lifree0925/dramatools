"""导出：按《剧本交付模板.md》生成交付版（从 mangatrans exporter.rs 逐行移植）。

交付模板约定：顶部英文剧名 + 《中文剧名》；集标题；场景行保留中文；
人物行角色名英文化；动作/音效保留中文原文；旁白/画外音等叙述输出英文；
台词：英文角色名（中文语气说明）：英文台词；结尾（剧终）。

与参照的差异（均为本阶段缺表/模块所致）：
- QA 质量模块（qa.rs）尚未移植，qa_issues 表也不存在，export_project 跳过
  refresh_forced_term_issues，report 中的问题统计恒为 0。
- approved_address_forms 在本项目位于 driver.py（参照位于 translation_batch.rs）。
"""

import base64
import io
import re
import zipfile
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.translation.models.translation_output import Translation
from apps.translation.models.translation_project import (
    Chapter,
    Scene,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.driver import approved_address_forms
from apps.translation.translation.title_service import SourceTitle, detect_source_title
from apps.translation.translation.translation_batch import (
    apply_known_honorifics,
    apply_source_honorifics,
    honorific_family_map,
)
from core.text import sanitize_filename

FORMATS: tuple[str, ...] = ("md", "txt", "docx")

# 原文台词行："角色（中文语气说明）：台词"
DIALOGUE_SRC_RE = re.compile(
    r"^\s*([^（(：:]+?)\s*[（(]([^）)]*)[）)]\s*[:：]\s*(.*)$"
)
# 译文台词行：与 translation 的锚点校验共用同一规则
DIALOGUE_EN_RE = re.compile(
    r"^\s*(?:\*\*|__)?\s*([A-Za-z][A-Za-z0-9 .'’&/+_#-]*?)\s*"
    r"(?:\s*\([^)]*\))*\s*(?:\*\*|__)?\s*(?::|：|—|–|\s-\s)\s*(.+)$"
)
CHAPTER_HEADING_RE = re.compile(r"^第\s*[0-9一二三四五六七八九十百]+\s*[集話话回章]")
SCENE_HEADING_RE = re.compile(r"^\d+\s*[-–]\s*\d+\s*\S")
CAST_HEADING_RE = re.compile(r"^\s*(?:人物列表|人物)\s*[：:]")

_EN_CAST_HEADING_RE = re.compile(r"^\s*(?:Characters|Cast)\s*[：:]", re.IGNORECASE)
_ROLE_SUFFIX_RE = re.compile(r"[（(][^）)]*[）)]\s*$")
_CAST_SPLIT_RE = re.compile(r"[、，,]")
_NARRATION_RE = re.compile(
    r"^\s*(?:△\s*)?(?:旁白|画外音|电视画外音|广播|字幕|系统提示音|提示音|播报|新闻播报|"
    r"VO(?:ICE[- ]?OVER)?|V\.O\.|O\.S\.|OS)\s*(?:[（(][^）)]*[）)])?\s*"
    r"[^：:\n]{0,20}[：:]",
    re.IGNORECASE,
)
_BRACKETED_NARRATION_RE = re.compile(
    r"^[【（(]\s*(?:旁白|画外音|电视画外音|广播|字幕|系统提示音|提示音|播报|新闻播报|"
    r"VO(?:ICE[- ]?OVER)?|V\.O\.|O\.S\.|OS)",
    re.IGNORECASE,
)

# 与参照 br#"..."# 的字节内容逐字一致；最小 OOXML 只保留 document.xml 必需部件
_CONTENT_TYPES_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" '
    b'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    b'<Default Extension="xml" ContentType="application/xml"/>'
    b'<Override PartName="/word/document.xml" '
    b'ContentType="application/vnd.openxmlformats-officedocument.'
    b'wordprocessingml.document.main+xml"/></Types>'
)
_RELS_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    b'relationships"><Relationship Id="rId1" '
    b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
    b'officeDocument" Target="word/document.xml"/></Relationships>'
)
_DOCUMENT_PREFIX = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/'
    '2006/main"><w:body>'
)
_DOCX_STAMP = (1980, 1, 1, 0, 0, 0)
_MAX_ORDER = (1 << 64) - 1


@dataclass
class SegmentRow:
    id: str
    project_id: str
    source_document_id: str
    chapter_id: str | None
    scene_id: str | None
    segment_no: int
    segment_type: str
    speaker_name: str | None
    source_text: str
    source_start: int
    source_end: int
    source_hash: str


@dataclass
class ChapterRow:
    chapter_no: int
    heading: str | None


@dataclass
class SceneRow:
    heading: str | None


@dataclass
class Loaded:
    segs: list[SegmentRow]
    chapters: dict[str, ChapterRow]
    scenes: dict[str, SceneRow]
    trans: dict[str, str]
    issues: list[tuple[str | None, str]]


def current_polished(db: Session, segment_ids: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    rows = db.execute(
        select(Translation.segment_id, Translation.target_text)
        .where(Translation.stage == "polished")
        .order_by(Translation.version.desc())
    ).all()
    wanted = set(segment_ids)
    for segment_id, target_text in rows:
        if segment_id in wanted and segment_id not in result:
            result[segment_id] = target_text
    return result


def load(db: Session, project_id: str) -> Loaded:
    # 只导出当前活动版本文档的片段：重新导入新版剧本后旧版片段仍在库中，
    # 按 project 全量查会把新旧版本的段落按 segment_no 混排进交付文件。
    active_doc_id = db.scalar(
        select(TranslationProject.active_source_document_id).where(
            TranslationProject.id == project_id
        )
    )
    if not (isinstance(active_doc_id, str) and active_doc_id):
        # 项目从未导入过文档：无活动版本可导出，与章节/场景一并返回空
        return Loaded(segs=[], chapters={}, scenes={}, trans={}, issues=[])
    segment_query = select(SourceSegment).where(
        SourceSegment.project_id == project_id,
        SourceSegment.source_document_id == active_doc_id,
    )
    segment_rows = db.scalars(segment_query.order_by(SourceSegment.segment_no)).all()
    segs = [
        SegmentRow(
            id=row.id,
            project_id=row.project_id,
            source_document_id=row.source_document_id,
            chapter_id=row.chapter_id,
            scene_id=row.scene_id,
            segment_no=row.segment_no,
            segment_type=row.segment_type,
            speaker_name=row.speaker_name,
            source_text=row.source_text,
            source_start=row.source_start,
            source_end=row.source_end,
            source_hash=row.source_hash,
        )
        for row in segment_rows
    ]
    chapters = {
        row.id: ChapterRow(chapter_no=row.chapter_no, heading=row.title)
        for row in db.execute(
            select(Chapter.id, Chapter.chapter_no, Chapter.title).where(
                Chapter.project_id == project_id,
                Chapter.source_document_id == active_doc_id,
            )
        ).all()
    }
    scenes = {
        row.id: SceneRow(heading=row.heading)
        for row in db.execute(
            select(Scene.id, Scene.heading).where(
                Scene.project_id == project_id,
                Scene.source_document_id == active_doc_id,
            )
        ).all()
    }
    trans = current_polished(db, [s.id for s in segs])
    # 参照从 qa_issues 读取当前译文的 open 问题；QA 模块未移植且无该表，
    # 保持空列表，report 的问题统计恒为 0。
    issues: list[tuple[str | None, str]] = []
    return Loaded(
        segs=segs, chapters=chapters, scenes=scenes, trans=trans, issues=issues
    )


def report(loaded: Loaded) -> dict[str, Any]:
    translatable = sum(1 for s in loaded.segs if s.segment_type != "outline")
    untranslated = sum(
        1
        for s in loaded.segs
        if s.segment_type != "outline" and s.id not in loaded.trans
    )
    high_critical = sum(
        1 for _, severity in loaded.issues if severity in ("high", "critical")
    )
    return {
        "segments": len(loaded.segs),
        "translatable_segments": translatable,
        "outline_segments": len(loaded.segs) - translatable,
        "untranslated": untranslated,
        "issues_total": len(loaded.issues),
        "high_critical_issues": high_critical,
    }


def split_cast_names(line: str) -> list[str]:
    index = line.find("：")
    if index >= 0:
        body = line[index + 1 :]
    else:
        index = line.find(":")
        body = line[index + 1 :] if index >= 0 else line
    return [name.strip() for name in _CAST_SPLIT_RE.split(body) if name.strip()]


def build_role_map(
    segs: list[SegmentRow], trans: dict[str, str]
) -> dict[str, str]:
    """中文原文角色名 → 稳定英文角色名：多数票优先，同票取最早出现者。"""
    counts: dict[str, dict[str, int]] = {}
    first_seen: dict[tuple[str, str], int] = {}

    def add(src_role: str, en_role: str, order: int) -> None:
        src_role = src_role.strip()
        en_role = en_role.strip()
        if not src_role or not en_role or src_role == en_role:
            return
        # 全大写且纯英文的源角色名恢复 Title Case（避免误伤缩写）
        if (
            len(en_role) > 2
            and all(c.isascii() and c.isalpha() and c.isupper() for c in en_role)
            and src_role.isascii()
            and all(
                c.isascii() and c.isalpha() for c in src_role.replace(" ", "")
            )
        ):
            en_role = title_case(en_role)
        variants = counts.setdefault(src_role, {})
        variants[en_role] = variants.get(en_role, 0) + 1
        first_seen.setdefault((src_role, en_role), order)

    order = 0
    for segment in segs:
        target_text = trans.get(segment.id)
        if target_text is None:
            continue
        src_lines = lines(segment.source_text)
        tgt_lines = lines(target_text)
        if segment.segment_type == "dialogue":
            for src_line, tgt_line in zip(src_lines, tgt_lines, strict=False):
                src_match = DIALOGUE_SRC_RE.search(src_line)
                en_match = DIALOGUE_EN_RE.search(tgt_line)
                if src_match is not None and en_match is not None:
                    add(src_match.group(1), en_match.group(1), order)
                order += 1
            continue
        # 人物行：源/译同名列表按顺序对齐
        if CAST_HEADING_RE.search(segment.source_text.strip()):
            src_line = next(
                (line for line in src_lines if CAST_HEADING_RE.search(line)), ""
            )
            tgt_line = next(
                (line for line in tgt_lines if _EN_CAST_HEADING_RE.search(line)), ""
            )
            if src_line and tgt_line:
                src_names = split_cast_names(src_line)
                tgt_names = split_cast_names(tgt_line)
                if len(src_names) == len(tgt_names):
                    for src_name, en_name in zip(
                        src_names, tgt_names, strict=False
                    ):
                        add(src_name, en_name, order)
                        order += 1

    role_map: dict[str, str] = {}
    for src_role, variants in counts.items():
        best: tuple[str, int, int] | None = None
        for en_role, count in variants.items():
            order_v = first_seen.get((src_role, en_role), _MAX_ORDER)
            if (
                best is None
                or count > best[1]
                or (count == best[1] and order_v < best[2])
            ):
                best = (en_role, count, order_v)
        if best is not None:
            role_map[src_role] = best[0]
    return role_map


def title_case(s: str) -> str:
    return " ".join(
        word[0].upper() + word[1:].lower() for word in s.split() if word
    )


def lines(text: str) -> list[str]:
    return [
        line.strip() for line in text.split("\n") if line.strip()
    ]


def role_lookup(name: str, role_map: dict[str, str]) -> str:
    name = name.strip()
    if not name:
        return name
    if name in role_map:
        return role_map[name]
    base = _ROLE_SUFFIX_RE.sub("", name, count=1).strip()
    return role_map.get(base, name)


def is_narration_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if stripped == "（剧终）" or stripped == "(剧终)":
        return False
    if CAST_HEADING_RE.search(stripped):
        return False
    if SCENE_HEADING_RE.search(stripped):
        return False
    if stripped.startswith(("△", "【", "（", "(")):
        narration = _NARRATION_RE.search(stripped) is not None
        bracketed = _BRACKETED_NARRATION_RE.search(stripped) is not None
        return narration or bracketed
    return True


def render_narrative_lines(src_text: str, tgt_text: str) -> list[str]:
    """按行合成叙述段：旁白类使用译文，动作/音效类保留中文原文。"""
    src_lines = lines(src_text)
    tgt_lines = lines(tgt_text)
    out: list[str] = []
    for index, src_line in enumerate(src_lines):
        if (
            is_narration_line(src_line)
            and index < len(tgt_lines)
            and tgt_lines[index]
        ):
            out.append(tgt_lines[index])
        else:
            out.append(src_line)
    # 保留多余译文行，避免数据修复后静默丢弃
    out.extend(tgt_lines[len(src_lines) :])
    return out


def render_cast_line(line: str, role_map: dict[str, str]) -> str:
    """人物行：角色名逐个替换为英文（标签统一为「人物：」）。"""
    if not CAST_HEADING_RE.search(line):
        return line.strip()
    names = split_cast_names(line)
    rendered = [role_lookup(name, role_map) for name in names]
    return "人物：" + "、".join(rendered)


def render_dialogue(
    src_text: str,
    tgt_text: str,
    role_map: dict[str, str] | None = None,
) -> list[str]:
    """台词合成：英文角色名（中文语气说明）：英文台词；原文行与译文行逐行对齐。"""
    src_lines = lines(src_text)
    tgt_lines = lines(tgt_text)
    out: list[str] = []
    for index, src_line in enumerate(src_lines):
        if index >= len(tgt_lines):
            out.append(src_line)
            continue
        tgt_line = tgt_lines[index]
        src_match = DIALOGUE_SRC_RE.search(src_line)
        if src_match is None:
            out.append(tgt_line)
            continue
        direction = (src_match.group(2) or "").strip()
        en_match = DIALOGUE_EN_RE.search(tgt_line)
        if en_match is not None:
            en_role = en_match.group(1).strip()
            en_line = en_match.group(2).strip()
            if role_map is not None:
                en_role = role_lookup(src_match.group(1).strip(), role_map)
            if direction:
                out.append(f"{en_role}（{direction}）：{en_line}")
            else:
                out.append(f"{en_role}：{en_line}")
        else:
            out.append(tgt_line)
    out.extend(tgt_lines[len(src_lines) :])
    return out


def export_markdown(
    project_name: str,
    segs: list[SegmentRow],
    trans: dict[str, str],
    bilingual: bool,
) -> str:
    out: list[str] = [f"# {project_name}"]
    for segment in segs:
        text = trans.get(segment.id, "")
        segment_type = segment.segment_type
        if segment_type == "outline":
            out.append(f"\n{segment.source_text.strip()}")
        elif segment_type == "heading":
            out.append(f"\n## {segment.source_text.strip()}")
        elif segment_type == "dialogue":
            speaker = segment.speaker_name or ""
            if bilingual:
                out.append(
                    f"\n**{speaker}**（原文）：{segment.source_text.strip()}"
                )
                out.append(f"**{speaker}**：{text}")
            else:
                out.append(f"\n**{speaker}**：{text}")
        elif bilingual:
            out.append(f"\n{segment.source_text.strip()}\n{text}")
        else:
            out.append(f"\n{text}")
    return "\n".join(out) + "\n"


def export_txt(
    project_name: str,
    segs: list[SegmentRow],
    trans: dict[str, str],
    bilingual: bool,
) -> str:
    out: list[str] = [project_name, "=" * 40]
    for segment in segs:
        text = trans.get(segment.id, "")
        segment_type = segment.segment_type
        if segment_type == "outline":
            out.append(segment.source_text.strip())
        elif segment_type == "heading":
            out.append(f"\n{segment.source_text.strip()}\n")
        elif segment_type == "dialogue":
            speaker = segment.speaker_name or ""
            if bilingual:
                out.append(
                    f"{speaker}（原文）：{segment.source_text.strip()}"
                )
                out.append(f"{speaker}: {text}")
            else:
                out.append(f"{speaker}: {text}")
        elif bilingual:
            out.append(segment.source_text.strip())
            out.append(text)
        else:
            out.append(text)
    return "\n".join(out) + "\n"


def export_delivery_markdown(
    project_name: str,
    loaded: Loaded,
    title_en: str | None,
    doc_title: str | None,
    source_title: SourceTitle | None,
    honorifics: dict[str, str],
    approved_addresses: dict[str, str],
) -> str:
    """交付模板正文。"""
    role_map = build_role_map(loaded.segs, loaded.trans)
    out: list[str] = []
    if title_en is not None and title_en.strip():
        english_title = title_en.strip()
    elif source_title is not None:
        english_title = source_title.english_title
    else:
        english_title = project_name
    if source_title is not None and source_title.chinese_title is not None:
        chinese_title = source_title.chinese_title
    elif doc_title is not None and doc_title.strip():
        chinese_title = doc_title.strip()
    else:
        chinese_title = project_name
    out.append(english_title)
    out.append(f"《{chinese_title}》")
    out.append("")
    title_segment_ids = (
        set(source_title.segment_ids) if source_title is not None else set()
    )

    last_chapter_id: str | None = None
    last_scene_id: str | None = None
    for segment in loaded.segs:
        if segment.id in title_segment_ids:
            continue
        if segment.chapter_id != last_chapter_id:
            chapter = (
                loaded.chapters.get(segment.chapter_id)
                if segment.chapter_id is not None
                else None
            )
            if out and out[-1] != "":
                out.append("")
            out.append(f"第{chapter.chapter_no if chapter is not None else 0}集")
            out.append("")
            last_chapter_id = segment.chapter_id
            last_scene_id = None
        if segment.scene_id != last_scene_id:
            if segment.scene_id is not None:
                scene = loaded.scenes.get(segment.scene_id)
                if scene is not None and scene.heading is not None:
                    out.append(scene.heading.strip())
            last_scene_id = segment.scene_id

        text = loaded.trans.get(segment.id, "").strip()
        if text and honorifics:
            text = apply_known_honorifics(text, honorifics)
            text = apply_source_honorifics(
                text,
                segment.source_text,
                honorifics,
                approved_addresses,
            )

        source_body = segment.source_text.strip()
        if segment.segment_type == "outline":
            out.append(source_body)
            continue
        if CAST_HEADING_RE.search(source_body):
            out.append(render_cast_line(source_body, role_map))
            continue
        if segment.segment_type == "heading":
            is_scene_heading = False
            if segment.scene_id is not None:
                scene = loaded.scenes.get(segment.scene_id)
                if scene is not None and scene.heading is not None:
                    is_scene_heading = scene.heading.strip() == source_body
            if (
                CHAPTER_HEADING_RE.search(source_body)
                or SCENE_HEADING_RE.search(source_body)
                or is_scene_heading
            ):
                continue  # 章/场景行已由上方结构输出
            out.append(source_body)
        elif segment.segment_type == "dialogue":
            out.extend(
                render_dialogue(
                    segment.source_text, text, role_map
                )
            )
        else:
            out.extend(
                render_narrative_lines(segment.source_text, text)
            )
    last_text = out[-1].strip() if out else ""
    if "剧终" not in last_text:
        out.append("")
        out.append("（剧终）")
    return "\n".join(out) + "\n"


def xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_docx(lines: list[str], bold_first_line: bool) -> bytes:
    """最小 OOXML docx 生成：逐行段落（可选粗体/斜体 run）。

    不用 python-docx：它会注入 styles.xml 等额外部件与文档属性，产出的包与
    参照的最小 OOXML 不再一致；这里按参照手工拼 document.xml 并用标准库
    zipfile 写出同样的三个部件。
    """
    document_parts: list[str] = [_DOCUMENT_PREFIX]
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        escaped = xml_escape(line)
        if index == 0 and bold_first_line:
            document_parts.append(
                "<w:p><w:pPr><w:rPr><w:b/></w:rPr></w:pPr>"
                "<w:r><w:rPr><w:b/></w:rPr>"
                f'<w:t xml:space="preserve">{escaped}</w:t></w:r></w:p>'
            )
        else:
            document_parts.append(
                f'<w:p><w:r><w:t xml:space="preserve">{escaped}</w:t></w:r></w:p>'
            )
    document_parts.append("</w:body></w:document>")
    document_xml = "".join(document_parts).encode("utf-8")

    buffer = io.BytesIO()
    # 固定 1980-01-01 时间戳，与 zip crate 默认值对齐，同一输入产物稳定
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_DEFLATED
    ) as archive:
        for name, data in (
            ("[Content_Types].xml", _CONTENT_TYPES_XML),
            ("_rels/.rels", _RELS_XML),
            ("word/document.xml", document_xml),
        ):
            info = zipfile.ZipInfo(name, date_time=_DOCX_STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def _segment_for_title(segment: SegmentRow) -> dict[str, Any]:
    return {
        "id": segment.id,
        "segment_no": segment.segment_no,
        "segment_type": segment.segment_type,
        "source_text": segment.source_text,
    }


def export_project(
    db: Session,
    project_id: str,
    bilingual: bool,
    fmt: str,
    title_en: str | None = None,
    doc_title: str | None = None,
    delivery: bool = False,
) -> dict[str, Any]:
    """导出剧本。delivery=True：交付版；delivery=False：常规导出。"""
    # 参照先调用 qa::refresh_forced_term_issues 刷新强制术语问题；QA 质量模块
    # 未移植且无 qa_issues 表，这里跳过，report 不包含该刷新结果。
    loaded = load(db, project_id)
    report_data = report(loaded)
    project = db.get(TranslationProject, project_id)
    project_name = project.name if project is not None else "剧本"
    source_title = detect_source_title(
        [_segment_for_title(segment) for segment in loaded.segs]
    )
    fmt = fmt if fmt in FORMATS else "md"

    if delivery:
        try:
            honorifics = honorific_family_map(db, project_id)
        except Exception:  # noqa: BLE001 - 对齐参照 unwrap_or_default：失败降级为空表
            honorifics = {}
        try:
            approved_addresses = approved_address_forms(db, project_id)
        except Exception:  # noqa: BLE001 - 同上
            approved_addresses = {}
        body = export_delivery_markdown(
            project_name,
            loaded,
            title_en,
            doc_title,
            source_title,
            honorifics,
            approved_addresses,
        )
        if (
            source_title is not None
            and source_title.chinese_title is not None
        ):
            name = source_title.chinese_title
        elif doc_title is not None and doc_title.strip():
            name = doc_title.strip()
        else:
            name = project_name
        if not name.strip():
            name = "剧本"
        name = sanitize_filename(name, "翻译导出")
        if fmt == "docx":
            body_lines = body.split("\n")
            data = build_docx(body_lines, False)
            return {
                "filename": f"{name}.docx",
                "format": "docx",
                "content": None,
                "content_base64": base64.b64encode(data).decode("ascii"),
                "report": report_data,
            }
        return {
            "filename": f"{name}.{fmt}",
            "format": fmt,
            "content": body,
            "content_base64": None,
            "report": report_data,
        }

    suffix = "bilingual" if bilingual else "english"
    safe_project_name = sanitize_filename(project_name, "翻译导出")
    if fmt == "docx":
        body = export_markdown(
            project_name, loaded.segs, loaded.trans, bilingual
        )
        body_lines = body.split("\n")
        data = build_docx(body_lines, True)
        return {
            "filename": f"{safe_project_name}-{suffix}.docx",
            "format": "docx",
            "content": None,
            "content_base64": base64.b64encode(data).decode("ascii"),
            "report": report_data,
        }
    if fmt == "txt":
        body = export_txt(project_name, loaded.segs, loaded.trans, bilingual)
    else:
        body = export_markdown(
            project_name, loaded.segs, loaded.trans, bilingual
        )
    return {
        "filename": f"{safe_project_name}-{suffix}.{fmt}",
        "format": fmt,
        "content": body,
        "content_base64": None,
        "report": report_data,
    }

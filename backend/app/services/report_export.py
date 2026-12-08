"""拆解报告导出：Markdown 原文转 txt / docx，并编码为可下载的 base64。"""

from __future__ import annotations

import base64
import io
import re

from docx import Document
from docx.document import Document as DocumentObject

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_HEADING_LINE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_BULLET_LINE = re.compile(r"^[-*+]\s+(.+)$")
_NUMBERED_LINE = re.compile(r"^\d+[.)]\s+(.+)$")
_TABLE_DIVIDER_CELL = re.compile(r":?-{3,}:?")


def _strip_inline(text: str) -> str:
    # 报告只用加粗与行内代码；保留记号会让纯文本和 Word 里出现多余符号
    return text.replace("**", "").replace("`", "")


def sanitize_report_filename(title: str) -> str:
    """按 Windows 文件名规则清洗剧名，空标题回退为「拆解报告」。"""
    cleaned = "".join(" " if ord(char) < 32 else char for char in title or "")
    cleaned = _INVALID_FILENAME_CHARS.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"[. ]+$", "", cleaned)
    cleaned = cleaned[:120].strip()
    return cleaned or "拆解报告"


def _table_cells(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _is_table_divider(line: str) -> bool:
    cells = _table_cells(line)
    return bool(cells) and all(_TABLE_DIVIDER_CELL.fullmatch(cell) for cell in cells)


def markdown_to_plain_text(markdown: str) -> str:
    """去 Markdown 记号但保留原文行数，便于用户按原报告行距阅读。"""
    lines: list[str] = []
    in_fence = False
    for raw in markdown.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            lines.append("")
            continue
        if stripped.startswith("|"):
            if _is_table_divider(stripped):
                continue
            cells = [_strip_inline(cell) for cell in _table_cells(stripped)]
            lines.append("\t".join(cells))
            continue
        heading = _HEADING_LINE.match(stripped)
        if heading:
            lines.append(_strip_inline(heading.group(2)))
            continue
        bullet = _BULLET_LINE.match(stripped)
        if bullet:
            lines.append(f"- {_strip_inline(bullet.group(1))}")
            continue
        numbered = _NUMBERED_LINE.match(stripped)
        if numbered:
            lines.append(f"- {_strip_inline(numbered.group(1))}")
            continue
        lines.append(_strip_inline(stripped))
    return "\n".join(lines)


def _add_docx_table(document: DocumentObject, rows: list[list[str]]) -> None:
    if not rows:
        return
    width = max(len(row) for row in rows)
    table = document.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    for row_index, row in enumerate(rows):
        for column_index in range(width):
            value = row[column_index] if column_index < len(row) else ""
            table.cell(row_index, column_index).text = _strip_inline(value)


def markdown_to_docx(markdown: str) -> bytes:
    document = Document()
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith("```"):
            # dt-chart 是前端图表的数据块，Word 没有对应载体，整块跳过
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                index += 1
            index += 1
            continue
        if not stripped:
            index += 1
            continue
        if stripped.startswith("|"):
            rows: list[list[str]] = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                row = lines[index].strip()
                if not _is_table_divider(row):
                    rows.append(_table_cells(row))
                index += 1
            _add_docx_table(document, rows)
            continue
        heading = _HEADING_LINE.match(stripped)
        if heading:
            document.add_heading(
                _strip_inline(heading.group(2)),
                level=min(len(heading.group(1)), 3),
            )
            index += 1
            continue
        bullet = _BULLET_LINE.match(stripped)
        if bullet:
            document.add_paragraph(
                _strip_inline(bullet.group(1)), style="List Bullet"
            )
            index += 1
            continue
        numbered = _NUMBERED_LINE.match(stripped)
        if numbered:
            document.add_paragraph(
                _strip_inline(numbered.group(1)), style="List Number"
            )
            index += 1
            continue
        document.add_paragraph(_strip_inline(stripped))
        index += 1

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def build_report_export(title: str, markdown: str, fmt: str) -> dict[str, str]:
    if fmt == "md":
        content = markdown.encode("utf-8")
    elif fmt == "txt":
        content = markdown_to_plain_text(markdown).encode("utf-8")
    elif fmt == "docx":
        content = markdown_to_docx(markdown)
    else:
        raise ValueError(f"不支持的导出格式：{fmt}")
    return {
        "filename": f"{sanitize_report_filename(title)}.{fmt}",
        "content_base64": base64.b64encode(content).decode("ascii"),
    }

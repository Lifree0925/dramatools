# ruff: noqa: S101
# 测试文件用 assert 表达断言，项目未给 tests 目录豁免该规则
"""导入器测试：编码探测、换行规范化与 DOCX 正文提取。"""

import io
import zipfile

import pytest

from app.translation.importer import (
    decode_text_bytes,
    extract_docx_text,
    normalize_text,
)


def test_decode_utf8_without_bom() -> None:
    assert decode_text_bytes("你好，剧本".encode()) == "你好，剧本"


def test_decode_utf8_with_bom() -> None:
    assert decode_text_bytes(b"\xef\xbb\xbf" + "你好".encode()) == "你好"


def test_decode_utf16le_with_bom() -> None:
    assert decode_text_bytes(b"\xff\xfe" + "你好".encode("utf-16-le")) == "你好"


def test_decode_utf16be_with_bom() -> None:
    assert decode_text_bytes(b"\xfe\xff" + "你好".encode("utf-16-be")) == "你好"


def test_decode_gb18030_bytes() -> None:
    assert decode_text_bytes("中文测试".encode("gb18030")) == "中文测试"


def test_decode_invalid_bytes_falls_back_without_error() -> None:
    assert decode_text_bytes(b"\xff\xff\xff") == "���"


def test_normalize_crlf_and_lone_cr() -> None:
    assert normalize_text("a\r\nb\rc\n") == "a\nb\nc\n"


# 覆盖参照 extract_docx_text 关注的节点：w:p / w:t / w:br / w:tab / w:delText
# 以及 XML 实体；段落之间和 body 内的格式化空白不属于正文。
DOCUMENT_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>Hello &amp; World</w:t></w:r><w:r><w:br/><w:t>Second line</w:t></w:r></w:p>
    <w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t></w:r></w:p>
    <w:p><w:del><w:r><w:delText>Deleted</w:delText></w:r></w:del><w:r><w:t>Kept</w:t></w:r></w:p>
    <w:p/>
  </w:body>
</w:document>
"""


def _build_docx(document_xml: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", document_xml)
    return buffer.getvalue()


def test_extract_docx_text() -> None:
    text = extract_docx_text(_build_docx(DOCUMENT_XML))
    assert text == "Hello & World\nSecond line\nA\tB\nDeletedKept\n"


def test_extract_docx_missing_document_xml() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/styles.xml", "<styles/>")
    with pytest.raises(ValueError, match="DOCX 缺少正文内容："):
        extract_docx_text(buffer.getvalue())


def test_extract_docx_invalid_xml() -> None:
    with pytest.raises(ValueError, match="DOCX XML 解析失败："):
        extract_docx_text(_build_docx("<w:document"))

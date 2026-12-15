"""源文档导入：哈希、换行规范化、编码探测、DOCX 正文提取与落盘入库。

P2.1 只移植了文本处理部分；P2.3h 按参照 importer.rs 补回
``import_document_bytes``，把原文件与规范化文本写入项目 sources 目录并
插入 source_documents 行。
"""

import hashlib
import io
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.translation.models.translation_project import SourceDocument, TranslationProject
from apps.translation.translation.project_service import ensure_project_root

_SUPPORTED_FORMATS = ("txt", "md", "docx")

_BOM_UTF8 = b"\xef\xbb\xbf"
_BOM_UTF16_LE = b"\xff\xfe"
_BOM_UTF16_BE = b"\xfe\xff"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def decode_text_bytes(data: bytes) -> str:
    if data.startswith(_BOM_UTF8):
        return data[3:].decode("utf-8", errors="replace")
    if data.startswith(_BOM_UTF16_LE):
        return data[2:].decode("utf-16-le", errors="replace")
    if data.startswith(_BOM_UTF16_BE):
        return data[2:].decode("utf-16-be", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # encoding_rs 的 GB18030 与 Python 的 gb18030 在个别字节映射上不同
        # （如 0x80：encoding_rs 映射为 €，Python 判非法）；剧本中文文本不涉及，
        # 保持与参照相同的「严格 UTF-8 → 严格 GB18030 → UTF-8 replace」顺序即可。
        try:
            return data.decode("gb18030")
        except UnicodeDecodeError:
            return data.decode("utf-8", errors="replace")


def _local_name(tag: str) -> str:
    # ElementTree 的标签带 {namespace} 前缀；参照按 local name 匹配，忽略前缀
    return tag.rsplit("}", 1)[-1]


def extract_docx_text(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError(f"DOCX 文件解析失败：{exc}") from exc
    try:
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError as exc:
            raise ValueError(f"DOCX 缺少正文内容：{exc}") from exc
        except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
            raise ValueError(f"读取 DOCX 正文失败：{exc}") from exc
    finally:
        archive.close()

    paragraphs: list[str] = []
    current_para: str | None = None
    try:
        # 输入是用户本机导入的 DOCX，ET 默认不解析外部实体；任务要求只用标准库，
        # 与参照用 quick-xml 解析同类本地文件保持一致
        for event, elem in ET.iterparse(  # noqa: S314
            io.BytesIO(xml_bytes), events=("start", "end")
        ):
            name = _local_name(elem.tag)
            if event == "start":
                if name == "p":
                    current_para = ""
                elif name in ("br", "cr"):
                    if current_para is not None:
                        current_para += "\n"
                elif name == "tab" and current_para is not None:
                    current_para += "\t"
            elif name == "p":
                if current_para is not None:
                    paragraphs.append(current_para)
                    current_para = None
            elif name in ("t", "delText") and current_para is not None:
                # 参照在 w:t/w:delText 的文本事件里追加内容；ET 要等元素结束才
                # 拿到完整文本。itertext 不含元素自身 tail，与参照忽略 tail 一致。
                current_para += "".join(elem.itertext())
    except ET.ParseError as exc:
        raise ValueError(f"DOCX XML 解析失败：{exc}") from exc
    return "\n".join(paragraphs)


def _safe_filename(filename: str) -> str:
    """只取纯文件名，防 ../ 与 Windows 盘符路径穿越。"""
    safe_name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("非法文件名")
    return safe_name


def import_document_bytes(
    db: Session,
    project: TranslationProject,
    raw_bytes: bytes,
    filename: str,
) -> SourceDocument:
    """保存原文件与规范化文本，并写入 source_documents。

    版本号按该文档历史 MAX+1 递增，不覆盖旧版本；解析产物入库由
    parse_service.parse_and_persist 在 API 层同步执行。
    """
    safe_name = _safe_filename(filename)
    fmt = safe_name.rsplit(".", 1)[-1].lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(f"不支持的格式：{fmt}，仅支持 TXT/MD/DOCX")

    doc_dir = ensure_project_root(project) / "sources"
    max_version = db.scalar(
        select(func.max(SourceDocument.version)).where(SourceDocument.project_id == project.id)
    )
    next_version = int(max_version or 0) + 1

    saved_raw = doc_dir / f"v{next_version}_{safe_name}"
    try:
        saved_raw.write_bytes(raw_bytes)
    except OSError as exc:
        raise OSError(f"保存原文件失败：{exc}") from exc

    extracted = extract_docx_text(raw_bytes) if fmt == "docx" else decode_text_bytes(raw_bytes)
    normalized = normalize_text(extracted)
    norm_path = doc_dir / f"v{next_version}_normalized.txt"
    try:
        norm_path.write_text(normalized, encoding="utf-8")
    except OSError as exc:
        raise OSError(f"保存规范化文本失败：{exc}") from exc

    document = SourceDocument(
        id=str(uuid.uuid4()),
        project_id=project.id,
        version=next_version,
        filename=safe_name,
        format=fmt,
        raw_path=str(saved_raw),
        normalized_text_path=str(norm_path),
        content_hash=sha256(normalized),
        status="active",
        imported_at=datetime.now(UTC),
    )
    try:
        db.add(document)
        db.commit()
        db.refresh(document)
    except SQLAlchemyError:
        db.rollback()
        raise
    return document


def read_normalized_text(document: SourceDocument) -> str:
    """读取规范化原文；错误文案与参照 read_normalized_path 一致。"""
    try:
        return Path(document.normalized_text_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"读取规范化原文失败：{exc}") from exc

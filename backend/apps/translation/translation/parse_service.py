"""解析结果落库与解析报告重建。

从 mangatrans 的 parse_service.rs 移植。参照里 qa_issues、
scene_context_cards、story_facts、character_states、chapter_storylines
这些表本阶段尚未建立，对应的级联删除暂缺；等这些表接入后再补回。
"""

import uuid
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from apps.translation.models.translation_output import Translation
from apps.translation.models.translation_project import (
    Chapter,
    Scene,
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.importer import sha256
from apps.translation.translation.parser import (
    PARSER_VERSION,
    ParseReport,
    ParseResult,
    parse_script,
)


def parse_and_persist(
    db: Session, project_id: str, doc_id: str, text: str
) -> ParseResult:
    result = parse_script(text)

    segment_ids = select(SourceSegment.id).where(
        SourceSegment.source_document_id == doc_id
    )
    try:
        # 删除顺序按外键依赖：译文 → 源片段 → 场景 → 章节
        db.execute(delete(Translation).where(Translation.segment_id.in_(segment_ids)))
        db.execute(
            delete(SourceSegment).where(SourceSegment.source_document_id == doc_id)
        )
        db.execute(delete(Scene).where(Scene.source_document_id == doc_id))
        db.execute(delete(Chapter).where(Chapter.source_document_id == doc_id))

        chapters = [
            Chapter(
                id=str(uuid.uuid4()),
                project_id=project_id,
                source_document_id=doc_id,
                chapter_no=block.no,
                title=block.title or None,
                source_start=block.start,
                source_end=block.end,
            )
            for block in result.chapters
        ]
        db.add_all(chapters)
        # 场景有 chapter_id 外键，先 flush 保证章节行已写入
        db.flush()
        chapter_map = {block.chapter_no: block.id for block in chapters}

        scenes: list[Scene] = []
        scene_map: dict[tuple[int, int], str] = {}
        for block in result.scenes:
            chapter_id = chapter_map.get(block.chapter_no)
            if chapter_id is None:
                raise RuntimeError(f"场景所属章节缺失：chapter_no={block.chapter_no}")
            scene_id = str(uuid.uuid4())
            scenes.append(
                Scene(
                    id=scene_id,
                    project_id=project_id,
                    source_document_id=doc_id,
                    chapter_id=chapter_id,
                    scene_no=block.no,
                    heading=block.heading,
                    location=None,
                    time_label=None,
                    source_start=block.start,
                    source_end=block.end,
                )
            )
            scene_map[(block.chapter_no, block.no)] = scene_id
        db.add_all(scenes)
        db.flush()

        now = datetime.now(UTC)
        segments = [
            SourceSegment(
                id=str(uuid.uuid4()),
                project_id=project_id,
                source_document_id=doc_id,
                chapter_id=chapter_map.get(block.chapter_no),
                scene_id=scene_map.get((block.chapter_no, block.scene_no)),
                segment_no=index,
                segment_type=block.seg_type,
                speaker_name=block.speaker,
                source_text=block.text,
                source_start=block.start,
                source_end=block.end,
                source_hash=sha256(block.text),
                created_at=now,
            )
            for index, block in enumerate(result.segments, start=1)
        ]
        db.add_all(segments)
        db.flush()
        db.commit()
    except Exception:  # 参照事务对象析构即回滚，这里显式回滚保持同样语义
        db.rollback()
        raise
    return result


def build_parse_report(db: Session, project_id: str) -> ParseReport:
    active_doc_id = db.scalar(
        select(TranslationProject.active_source_document_id).where(
            TranslationProject.id == project_id
        )
    )
    if not active_doc_id:
        raise RuntimeError("尚未解析")
    document = db.get(SourceDocument, active_doc_id)
    if document is None:
        # 正常流程 active 指针必指向已导入文档；参照此处由查询失败直接报错
        raise RuntimeError("尚未解析")

    try:
        text = Path(document.normalized_text_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"读取规范化原文失败：{exc}") from exc
    total_chars = len(text)

    rows = db.execute(
        select(
            SourceSegment.segment_no,
            SourceSegment.segment_type,
            SourceSegment.source_start,
            SourceSegment.source_end,
        )
        .where(SourceSegment.source_document_id == active_doc_id)
        .order_by(SourceSegment.segment_no)
    ).all()

    covered = 0
    prev = 0
    anomalies: list[str] = []
    dialogue_count = 0
    narrative_count = 0
    heading_count = 0
    other_count = 0

    for _no, segment_type, start, end in rows:
        seg_start = max(start, 0)
        seg_end = max(end, 0)
        if seg_start != prev:
            anomalies.append(f"覆盖缺口：期望 {prev}，实际 {seg_start}")
        prev = seg_end
        covered += max(seg_end - seg_start, 0)
        if segment_type == "dialogue":
            dialogue_count += 1
        elif segment_type == "narrative":
            narrative_count += 1
        elif segment_type == "heading":
            heading_count += 1
        elif segment_type == "other":
            other_count += 1

    if prev != total_chars:
        anomalies.append(f"覆盖缺口：末尾期望 {total_chars}，实际 {prev}")

    chapter_count = (
        db.scalar(
            select(func.count())
            .select_from(Chapter)
            .where(Chapter.source_document_id == active_doc_id)
        )
        or 0
    )
    scene_count = (
        db.scalar(
            select(func.count())
            .select_from(Scene)
            .where(Scene.source_document_id == active_doc_id)
        )
        or 0
    )

    return ParseReport(
        total_chars=total_chars,
        covered_chars=covered,
        uncovered_chars=max(total_chars - covered, 0),
        chapter_count=chapter_count,
        scene_count=scene_count,
        dialogue_count=dialogue_count,
        narrative_count=narrative_count,
        heading_count=heading_count,
        other_count=other_count,
        anomalies=anomalies,
        parser_version=PARSER_VERSION,
        coverage_ok=not anomalies,
    )

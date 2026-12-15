# 测试文件用 assert 表达断言，项目未给 tests 目录豁免该规则
"""P2.3g 导出器测试：移植 mangatrans exporter.rs tests 模块的 5 个用例。"""

import base64
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from apps.translation.models.translation_output import Translation
from apps.translation.models.translation_project import (
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.context_cache import invalidate_project_knowledge
from apps.translation.translation.exporter import (
    export_project,
    is_narration_line,
    render_cast_line,
    render_dialogue,
)
from core.database import Base, make_engine


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[Session]:
    engine = make_engine(f"sqlite:///{tmp_path / 'translation_exporter.db'}")
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        invalidate_project_knowledge(None)


def seed(db: Session) -> str:
    project = TranslationProject(
        name="示例剧本", source_language="zh", target_language="en"
    )
    db.add(project)
    db.flush()
    document = SourceDocument(
        project_id=project.id,
        version=1,
        filename="a.docx",
        format="docx",
        raw_path="",
        normalized_text_path="",
        content_hash="h",
        status="imported",
    )
    db.add(document)
    db.flush()
    project.active_source_document_id = document.id
    seg1 = SourceSegment(
        project_id=project.id,
        source_document_id=document.id,
        segment_no=1,
        segment_type="dialogue",
        speaker_name="林小满",
        source_text="林小满（坚定）：我们走。",
        source_start=0,
        source_end=10,
        source_hash="h1",
    )
    seg2 = SourceSegment(
        project_id=project.id,
        source_document_id=document.id,
        segment_no=2,
        segment_type="narrative",
        source_text="△ 她走向门口。",
        source_start=10,
        source_end=20,
        source_hash="h2",
    )
    db.add_all([seg1, seg2])
    db.flush()
    db.add_all(
        [
            Translation(
                segment_id=seg1.id,
                version=1,
                stage="polished",
                target_text="XIAOMAN (firm): Let's go.",
                review_status="approved",
                freshness_status="current",
            ),
            Translation(
                segment_id=seg2.id,
                version=1,
                stage="polished",
                target_text="She walked to the door.",
                review_status="approved",
                freshness_status="current",
            ),
        ]
    )
    db.commit()
    return project.id


def test_delivery_export_markdown(db: Session) -> None:
    project_id = seed(db)
    result = export_project(db, project_id, True, "md", None, None, True)
    assert result["format"] == "md"
    content = result["content"]
    # 交付版：台词英文角色名 + 中文语气说明
    assert "XIAOMAN（坚定）：Let's go." in content
    # 动作行保留中文
    assert "△ 她走向门口。" in content
    # 结尾标记
    assert "（剧终）" in content
    # 报告无未译段
    assert result["report"]["untranslated"] == 0


def test_export_excludes_old_document_version_segments(db: Session) -> None:
    """重新导入新版剧本后，导出只包含 active 版本文档的片段。

    回归：exporter.load 曾按 project_id 全量查询片段，旧版本文档的
    段落会按 segment_no 混排进交付文件（幽灵段落）。
    """
    project = TranslationProject(name="示例剧本")
    db.add(project)
    db.flush()

    doc_v1 = SourceDocument(
        project_id=project.id,
        version=1,
        filename="v1.docx",
        format="docx",
        raw_path="",
        normalized_text_path="",
        content_hash="h1",
        status="imported",
    )
    db.add(doc_v1)
    db.flush()
    old_seg = SourceSegment(
        project_id=project.id,
        source_document_id=doc_v1.id,
        segment_no=1,
        segment_type="dialogue",
        speaker_name="旧角色",
        source_text="旧版台词。",
        source_start=0,
        source_end=5,
        source_hash="old",
    )
    db.add(old_seg)
    db.flush()
    db.add(
        Translation(
            segment_id=old_seg.id,
            version=1,
            stage="polished",
            target_text="OLD LINE.",
            review_status="approved",
            freshness_status="current",
        )
    )

    doc_v2 = SourceDocument(
        project_id=project.id,
        version=2,
        filename="v2.docx",
        format="docx",
        raw_path="",
        normalized_text_path="",
        content_hash="h2",
        status="imported",
    )
    db.add(doc_v2)
    db.flush()
    new_seg = SourceSegment(
        project_id=project.id,
        source_document_id=doc_v2.id,
        segment_no=1,
        segment_type="dialogue",
        speaker_name="新角色",
        source_text="新版台词。",
        source_start=0,
        source_end=5,
        source_hash="new",
    )
    db.add(new_seg)
    db.flush()
    db.add(
        Translation(
            segment_id=new_seg.id,
            version=1,
            stage="polished",
            target_text="NEW LINE.",
            review_status="approved",
            freshness_status="current",
        )
    )
    project.active_source_document_id = doc_v2.id
    db.commit()

    result = export_project(db, project.id, True, "md", None, None, True)
    assert "NEW LINE." in result["content"]
    assert "OLD LINE." not in result["content"]
    assert "旧版台词" not in result["content"]


def test_export_docx_base64(db: Session) -> None:
    project_id = seed(db)
    result = export_project(db, project_id, False, "docx", None, None, False)
    assert result["format"] == "docx"
    data = base64.b64decode(result["content_base64"])
    # zip 魔数
    assert data[:4] == b"PK\x03\x04"
    assert len(data) > 500


def test_render_dialogue_role_map() -> None:
    role_map = {"林小满": "Xiaoman"}
    out = render_dialogue(
        "林小满（坚定）：我们走。",
        "XIAOMAN (firm): Let's go.",
        role_map,
    )
    assert out == ["Xiaoman（坚定）：Let's go."]


def test_narrative_line_classification() -> None:
    assert is_narration_line("旁白：他离开了。")
    assert is_narration_line("画外音：你好。")
    assert not is_narration_line("△ 她走向门口。")
    assert not is_narration_line("【音效：敲门声】")
    assert not is_narration_line("（剧终）")
    assert is_narration_line("普通叙述行。")


def test_cast_line_render() -> None:
    role_map = {"林小满": "Xiaoman", "陆沉": "Lucen"}
    out = render_cast_line("人物：林小满、陆沉", role_map)
    assert out == "人物：Xiaoman、Lucen"

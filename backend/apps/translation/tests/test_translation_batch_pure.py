# 测试文件用 assert 表达断言，项目未给 tests 目录豁免该规则
"""翻译批处理测试：移植 context_cache.rs 与 translation_batch.rs 的可测用例。

translation_batch.rs 的 mark_stale_for_style_guide 随风格基线延后（函数未移植）；
窗口规划、标题保留、forced terms、speaker map、落库等纯函数/DB 函数补充了
参照未覆盖但本阶段必须固化的用例。
"""

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.translation.translation.context_builder import ContextResult, build_context
from apps.translation.translation.context_cache import (
    get_project_knowledge,
    invalidate_project_knowledge,
)
from apps.translation.translation.term_match import normalize
from apps.translation.translation.title_service import (
    detect_source_title,
    preserved_title_for_segment,
)
from apps.translation.translation.translation import TranslationEntryModel
from apps.translation.translation.translation_batch import (
    InsertTranslationArgs,
    apply_known_honorifics,
    apply_source_honorifics,
    expand_translation_task,
    forced_terms_for_text,
    honorific_family_map,
    insert_translation_row,
    mark_stale_for_knowledge,
    merge_split_contexts,
    persist_stage,
    sha256,
    speaker_map_for_project,
    window_forced_terms,
    window_material_internal,
)
from apps.translation.translation.window_planner import build_windows
from core.database import Base, make_engine
from core.models import (
    KnowledgeAlias,
    KnowledgeItem,
    SourceDocument,
    SourceSegment,
    Task,
    TaskItem,
    Translation,
    TranslationProject,
)


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[Session]:
    engine = make_engine(f"sqlite:///{tmp_path / 'translation_batch.db'}")
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        invalidate_project_knowledge(None)


def create_project(db: Session) -> str:
    project = TranslationProject(name="t")
    db.add(project)
    db.flush()
    db.commit()
    return project.id


def seed(db: Session) -> tuple[str, str, int]:
    """项目 + 文档 + 5 个源片段 + 翻译任务。"""
    project = TranslationProject(name="t")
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
    for no in range(5):
        db.add(
            SourceSegment(
                project_id=project.id,
                source_document_id=document.id,
                segment_no=no,
                segment_type="dialogue",
                source_text=f"第{no}句原文。",
                source_start=no * 10,
                source_end=no * 10,
                source_hash="sh",
            )
        )
    task = Task(task_type="translation", status="pending")
    db.add(task)
    db.flush()
    db.commit()
    return project.id, document.id, task.id


def segment(
    segment_id: str,
    chapter_id: str | None = None,
    scene_id: str | None = None,
    text: str = "",
    segment_type: str = "dialogue",
) -> dict:
    return {
        "id": segment_id,
        "chapter_id": chapter_id,
        "scene_id": scene_id,
        "segment_type": segment_type,
        "source_text": text,
    }


def test_get_project_knowledge_cached(db: Session) -> None:
    project_id = create_project(db)
    knowledge_id = str(uuid.uuid4())
    db.add(
        KnowledgeItem(
            id=knowledge_id,
            project_id=project_id,
            item_type="term",
            canonical_key="狼王",
            data_json={"translation": "Wolf King"},
            status="approved",
        )
    )
    db.flush()
    db.add(
        KnowledgeAlias(
            id=str(uuid.uuid4()),
            knowledge_id=knowledge_id,
            alias="狼族之王",
            status="candidate",
        )
    )
    db.commit()

    items = get_project_knowledge(db, project_id)
    assert len(items) == 1
    assert items[0]["item_type"] == "term"
    assert items[0]["aliases"] == ["狼族之王"]
    assert items[0]["data"]["translation"] == "Wolf King"

    # 缓存命中（重复调用返回相同内容）
    items2 = get_project_knowledge(db, project_id)
    assert items == items2


def test_invalidate(db: Session) -> None:
    project_id = create_project(db)
    assert get_project_knowledge(db, project_id) == []

    # 新增一条知识后签名变化，能读到
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="character",
            canonical_key="林小满",
            data_json={},
            status="auto_approved",
        )
    )
    db.commit()
    items = get_project_knowledge(db, project_id)
    assert len(items) == 1

    invalidate_project_knowledge(None)
    invalidate_project_knowledge(project_id)


def test_expand_translation_task(db: Session) -> None:
    _project_id, document_id, task_id = seed(db)
    count = expand_translation_task(db, task_id, document_id)
    assert count >= 1

    draft_count = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(TaskItem.task_id == task_id, TaskItem.phase == "draft")
    )
    assert draft_count == count

    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task_id))
    assert item is not None
    assert item.window_id == "WIN_0000"
    segment_ids = db.scalars(
        select(SourceSegment.id)
        .where(SourceSegment.source_document_id == document_id)
        .order_by(SourceSegment.segment_no)
    ).all()
    assert item.window_segments_json == segment_ids
    assert item.status == "pending"
    assert item.attempts == 0


def test_expand_translation_task_subset(db: Session) -> None:
    _project_id, document_id, _task_id = seed(db)
    task = Task(task_type="translation", status="pending")
    db.add(task)
    db.flush()
    first_id = db.scalar(
        select(SourceSegment.id).where(SourceSegment.source_document_id == document_id)
    )
    assert first_id is not None
    assert expand_translation_task(db, task.id, document_id, [first_id]) == 1
    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task.id))
    assert item is not None
    assert item.window_segments_json == [first_id]


def test_build_windows_boundaries() -> None:
    # outline 段不进入窗口
    assert build_windows([segment("outline", segment_type="outline")]) == []

    # 章节边界仅在窗口够大（soft_cut=60）时软切；小窗口跨章节合并
    chaptered = [
        segment("a", text="aa"),
        segment("b", chapter_id="c1", text="bb"),
        segment("c", chapter_id="c1", text="cc"),
    ]
    assert [[item["id"] for item in window] for window in build_windows(chaptered, 100)] == [
        ["a", "b", "c"],
    ]

    # 场景变化不切窗，跨场景连续累积
    scenes = [
        segment("a", chapter_id="c1", scene_id="s1", text="aa"),
        segment("b", chapter_id="c1", scene_id="s2", text="bb"),
    ]
    assert [[item["id"] for item in window] for window in build_windows(scenes, 100)] == [
        ["a", "b"],
    ]

    # 尺寸切分：超过上限前先落窗
    sized = [segment("a", text="aaa"), segment("b", text="bbb")]
    assert [[item["id"] for item in window] for window in build_windows(sized, 5)] == [["a"], ["b"]]
    assert [[item["id"] for item in window] for window in build_windows(sized, 6)] == [["a", "b"]]

    # 中间 outline 不影响窗口连续性
    mixed = [
        segment("a", text="aa"),
        segment("outline", text="大纲", segment_type="outline"),
        segment("b", text="bb"),
    ]
    assert [[item["id"] for item in window] for window in build_windows(mixed, 100)] == [["a", "b"]]


def test_preserved_title_for_segment() -> None:
    assert (
        preserved_title_for_segment(1, "narrative", "The Alpha's Revenge", 3)
        == "The Alpha's Revenge"
    )
    # 章节行不是片名
    assert preserved_title_for_segment(1, "narrative", "第1集 初遇", 3) is None
    # 场景行不是片名
    assert preserved_title_for_segment(1, "narrative", "1-2 咖啡厅 白天", 3) is None
    # 超出前 3 段或对白段不保留
    assert preserved_title_for_segment(4, "narrative", "The Alpha's Revenge", 3) is None
    assert preserved_title_for_segment(1, "dialogue", "The Alpha's Revenge", 3) is None


def test_detect_source_title() -> None:
    detected = detect_source_title(
        [
            {
                "id": "s1",
                "segment_no": 1,
                "segment_type": "narrative",
                "source_text": "The Alpha's Revenge\n《中文标题》",
            }
        ]
    )
    assert detected is not None
    assert detected.english_title == "The Alpha's Revenge"
    assert detected.chinese_title == "中文标题"
    assert detected.segment_ids == ["s1"]


def test_apply_known_honorifics() -> None:
    mapping = {"damian": "Sterling"}
    out = apply_known_honorifics("Mr. Damian arrives. Mrs. Victoria waits.", mapping)
    assert out == "Mr. Sterling arrives. Mrs. Victoria waits."
    # 未知名字不动
    assert apply_known_honorifics("Mr. Unknown arrives.", mapping) == ("Mr. Unknown arrives.")


def test_apply_source_honorifics() -> None:
    mapping = {"cross": "Sterling", "damian": "Sterling"}
    # 同句多人按顺序对齐
    out = apply_source_honorifics(
        "Mr. Cross, Mr. Damian",
        "Cross先生，Damian先生",
        mapping,
        None,
    )
    assert out == "Mr. Sterling, Mr. Sterling"


def test_honorific_family_map(db: Session) -> None:
    project_id = create_project(db)
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="character",
            canonical_key="达米安",
            data_json={"translation": "Damian Sterling"},
            status="approved",
        )
    )
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="character",
            canonical_key="海伦",
            data_json={
                "translation": "Helen",
                "relationships": "Damian's mother",
            },
            status="approved",
        )
    )
    db.commit()

    mapping = honorific_family_map(db, project_id)
    assert mapping["damian"] == "Sterling"
    # 单名人物从显式直系关系推导家族姓氏
    assert mapping["helen"] == "Sterling"


def test_forced_terms_and_speaker_map(db: Session) -> None:
    project_id = create_project(db)
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="term",
            canonical_key="斯特林",
            data_json={
                "term_kind": "proper_name",
                "translation": "Sterling",
            },
            status="approved",
        )
    )
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="character",
            canonical_key="达米安",
            data_json={"translation": "Damian Sterling"},
            status="approved",
        )
    )
    db.commit()

    specs = forced_terms_for_text(db, project_id, "斯特林走了进来")
    assert specs["斯特林"]["en"] == "Sterling"
    assert specs["斯特林"]["force"] is True

    window = [{"source_text": "斯特林"}, {"source_text": "走了进来"}]
    assert window_forced_terms(db, project_id, window) == specs

    speakers = speaker_map_for_project(db, project_id)
    assert speakers[normalize("达米安")] == "Damian Sterling"


def test_merge_split_contexts() -> None:
    left = build_context(
        [
            {
                "segment_id": "s1",
                "segment_type": "dialogue",
                "speaker_name": "甲",
                "source_text": "你好。",
            }
        ],
        None,
        [],
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        6000,
        0,
        False,
        True,
    )
    right = build_context(
        [
            {
                "segment_id": "s2",
                "segment_type": "dialogue",
                "speaker_name": "乙",
                "source_text": "再见。",
            }
        ],
        None,
        [],
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        6000,
        0,
        False,
        True,
    )
    merged = merge_split_contexts([left, right])
    assert merged.report["split_window"] == 2
    assert "s1" in merged.prompt_text
    assert "s2" in merged.prompt_text
    assert merged.total_tokens == left.total_tokens + right.total_tokens


def test_insert_translation_row_versions(db: Session) -> None:
    _project_id, _document_id, _task_id = seed(db)
    source = db.scalar(select(SourceSegment).order_by(SourceSegment.segment_no))
    assert source is not None

    base = InsertTranslationArgs(
        segment_id=source.id,
        stage="draft",
        target_text="Hello.",
        review_status="unreviewed",
        freshness_status="current",
        notes_json='["draft-note"]',
        ambiguity_json="[]",
        model_name="m",
        provider_id="default",
        prompt_version="v7",
        context_snapshot_json='{"knowledge_ids":["k1"]}',
        source_hash="sh",
    )
    first_id, first_version = insert_translation_row(db, base)
    second_id, second_version = insert_translation_row(
        db,
        InsertTranslationArgs(
            segment_id=source.id,
            stage="polished",
            target_text="Hello!",
            review_status="unreviewed",
            freshness_status="current",
            notes_json="[]",
            ambiguity_json='["ambiguous"]',
            model_name="m",
            provider_id="default",
            prompt_version="v7",
            context_snapshot_json='{"knowledge_ids":["k1"]}',
            source_hash="sh",
        ),
    )
    db.commit()

    rows = db.scalars(
        select(Translation).where(Translation.segment_id == source.id).order_by(Translation.version)
    ).all()
    assert first_id != second_id
    assert (first_version, second_version) == (1, 2)
    assert [(row.version, row.target_text) for row in rows] == [
        (1, "Hello."),
        (2, "Hello!"),
    ]
    assert rows[0].notes_json == ["draft-note"]
    assert rows[1].ambiguity_json == ["ambiguous"]
    assert rows[0].context_snapshot_json == {"knowledge_ids": ["k1"]}
    assert rows[0].freshness_status == "current"


def test_persist_stage_preserves_source_title(db: Session) -> None:
    _project_id, _document_id, _task_id = seed(db)
    source = db.scalar(select(SourceSegment).order_by(SourceSegment.segment_no))
    assert source is not None
    window = [
        {
            "id": source.id,
            "segment_no": 1,
            "segment_type": "narrative",
            "source_text": "The Alpha's Revenge",
        }
    ]
    context = ContextResult(
        prompt_text="", report={}, snapshot={"knowledge_ids": []}, total_tokens=0
    )
    entries = [TranslationEntryModel(segment_id=source.id, target_text="模型生成的标题")]
    persist_stage(db, window, entries, "polished", context, "m")

    row = db.scalar(select(Translation).where(Translation.segment_id == source.id))
    assert row is not None
    assert row.target_text == "The Alpha's Revenge"
    assert row.notes_json == ["source-title-preserved"]
    assert row.source_hash == sha256("The Alpha's Revenge")
    assert row.stage == "polished"
    assert row.model_name == "m"
    assert row.prompt_version == "v7"


def test_mark_stale_for_knowledge(db: Session) -> None:
    _project_id, _document_id, _task_id = seed(db)
    sources = db.scalars(select(SourceSegment).order_by(SourceSegment.segment_no)).all()
    for index, source in enumerate(sources[:2], start=1):
        insert_translation_row(
            db,
            InsertTranslationArgs(
                segment_id=source.id,
                stage="polished",
                target_text="Hello.",
                review_status="unreviewed",
                freshness_status="current",
                notes_json="[]",
                ambiguity_json="[]",
                model_name="m",
                provider_id="default",
                prompt_version="v7",
                context_snapshot_json=f'{{"knowledge_ids":["k{index}"]}}',
                source_hash="sh",
            ),
        )
    db.commit()

    assert mark_stale_for_knowledge(db, "k1") == 1
    statuses = dict(db.execute(select(Translation.segment_id, Translation.freshness_status)).all())
    assert statuses[sources[0].id] == "stale"
    assert statuses[sources[1].id] == "current"
    # 已 stale 的行不再重复计数
    assert mark_stale_for_knowledge(db, "k1") == 0


def test_window_material_internal_minimal(db: Session) -> None:
    project_id = create_project(db)
    db.add(
        KnowledgeItem(
            project_id=project_id,
            item_type="character",
            canonical_key="达米安",
            data_json={"translation": "Damian"},
            status="approved",
        )
    )
    db.commit()
    window = [
        {
            "id": "s1",
            "segment_no": 1,
            "segment_type": "dialogue",
            "speaker_name": "达米安",
            "source_text": "达米安：你好。",
            "chapter_id": None,
        }
    ]
    seg_dicts, context, style_guide = window_material_internal(
        db, project_id, window, None, 0, False, True
    )
    assert seg_dicts[0]["segment_id"] == "1"
    assert seg_dicts[0]["segment_uuid"] == "s1"
    assert seg_dicts[0]["line_count_optional"] is False
    assert seg_dicts[0]["speaker_name"] == "达米安"
    assert style_guide is None
    assert "SOURCE SEGMENTS" in context.prompt_text
    assert "你好。" in context.prompt_text

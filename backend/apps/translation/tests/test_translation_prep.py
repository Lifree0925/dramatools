"""预生成（角色声音卡/章节剧情卡/术语候选）与相邻窗口上下文测试。"""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeItem
from apps.translation.models.translation_output import TaskItem, Translation
from apps.translation.models.translation_project import (
    Chapter,
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.context_cache import invalidate_project_knowledge
from apps.translation.translation.driver import _adjacent_window_texts
from apps.translation.translation.llm_adapter import TranslationLLMError
from apps.translation.translation.prep import (
    PREP_LLM_TIMEOUT,
    PrepCharacter,
    PrepOutput,
    PrepStoryline,
    PrepTerm,
    StorylineBatch,
    build_prep_input,
    has_prep_data,
    run_prep,
)
from apps.translation.translation.translation_batch import (
    mark_stale_for_knowledge,
    window_material_internal,
)
from core.database import Base, make_engine
from core.models.settings import ModelSettings
from core.models.task import Task


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[Session]:
    engine = make_engine(f"sqlite:///{tmp_path / 'prep.db'}")
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        invalidate_project_knowledge(None)


def _mk_segment(
    db: Session,
    document: SourceDocument,
    no: int,
    text: str,
    *,
    segment_type: str = "dialogue",
    speaker: str | None = "Claire",
    chapter_id: str | None = None,
) -> SourceSegment:
    segment = SourceSegment(
        id=str(uuid.uuid4()),
        project_id=document.project_id,
        source_document_id=document.id,
        chapter_id=chapter_id,
        segment_no=no,
        segment_type=segment_type,
        speaker_name=speaker,
        source_text=text,
        source_start=no,
        source_end=no,
        source_hash=text,
    )
    db.add(segment)
    return segment


def _seed_project(db: Session) -> tuple[TranslationProject, SourceDocument, Chapter]:
    project = TranslationProject(name="p")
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
    chapter = Chapter(
        id=str(uuid.uuid4()),
        project_id=project.id,
        source_document_id=document.id,
        chapter_no=1,
        title="第1集",
        source_start=0,
        source_end=100,
    )
    db.add(chapter)
    _mk_segment(db, document, 1, "Claire（声音冷硬）：Vincent，你是我的未婚夫！", chapter_id=chapter.id)
    _mk_segment(db, document, 2, "黑石古堡的传说流传了数百年。", segment_type="narrative", speaker=None)
    _mk_segment(db, document, 3, "Drake（语气冷漠）：Enough. She keeps the room.", speaker="Drake", chapter_id=chapter.id)
    _mk_segment(db, document, 4, "Claire（低声）：黑石古堡真的存在？", chapter_id=chapter.id)
    _mk_segment(db, document, 5, "Sebastian（轻笑）：黑石古堡欢迎你。", speaker="Sebastian", chapter_id=chapter.id)
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://example.test/v1",
            default_model_name="fake-model",
        )
    )
    db.commit()
    return project, document, chapter


class FakeChat:
    """按 stage 分派主调用（PrepOutput）与剧情卡批调用（StorylineBatch）。"""

    def __init__(
        self,
        output: PrepOutput,
        storylines: list[PrepStoryline] | None = None,
        fail_stages: set[str] | None = None,
    ) -> None:
        self.output = output
        # 剧情卡批默认复用主线输出的剧情卡；传 [] 可模拟该批无产出
        self.storylines = storylines if storylines is not None else list(output.storylines)
        self.fail_stages = fail_stages or set()
        self.stages: list[str] = []
        self.timeouts: list[float | None] = []

    def chat(
        self,
        messages: list[dict],
        schema: type[BaseModel],
        *,
        temperature: float,
        thinking: str | None,
        reasoning_effort: str | None,
        max_tokens: int | None,
        stage: str,
        timeout: float | None = None,
    ) -> Any:
        self.stages.append(stage)
        self.timeouts.append(timeout)
        if stage in self.fail_stages:
            raise TranslationLLMError("模拟批调用失败", False, "provider_error")
        if stage == "prep":
            assert schema is PrepOutput
            return self.output
        assert stage == "prep_storyline"
        assert schema is StorylineBatch
        return StorylineBatch(storylines=self.storylines)


def _prep_output() -> PrepOutput:
    return PrepOutput(
        characters=[
            PrepCharacter(
                name="Claire",
                translation="Claire",
                personality="Proud and resolute.",
                speech_style="Cold short sentences when angry.",
                emotional_range="Contempt via clipped retorts.",
            ),
            PrepCharacter(
                name="Drake",
                translation="Drake",
                personality="Aloof dragon.",
                speech_style="Terse commands.",
                emotional_range="Flat, emotionless orders.",
            ),
        ],
        storylines=[
            PrepStoryline(
                chapter_no=1,
                summary="Claire被赶出庄园，入住黑石古堡。",
                key_events=["Vanessa与Vincent伪造遗嘱夺产", "Claire入住古堡"],
                prior_deps=["Claire是Van Everhart继承人"],
                foreshadowing=["Drake与Claire先祖有契约"],
                character_states={"Claire": "身无分文，寻找住处"},
            )
        ],
        terms=[PrepTerm(term="黑石古堡", en="Blackstone Castle", kind="place")],
    )


def test_build_prep_input_contains_all_blocks(db: Session) -> None:
    _seed_project(db)
    document = db.scalars(select(SourceDocument)).one()
    text = build_prep_input(db, document.id)
    assert "[CHARACTER LINE SAMPLES]" in text
    assert "### Claire" in text and "### Drake" in text
    assert "[CHAPTER LIST]" in text and "1. 第1集" in text
    assert "[TERM CANDIDATES]" in text and "黑石古堡" in text


def test_run_prep_persists_and_is_idempotent(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    fake = FakeChat(_prep_output())
    report = run_prep(db, project.id, document.id, fake, "fake-model")  # type: ignore[arg-type]
    assert report == {"voices": 2, "storylines": 1, "terms": 1, "skipped": False}
    # 剧情卡只走分批路径（主线输出的 storyline 不采用）
    assert fake.stages == ["prep", "prep_storyline"]
    # prep 用独立短超时，不继承窗口翻译的 300s
    assert fake.timeouts == [PREP_LLM_TIMEOUT, PREP_LLM_TIMEOUT]

    items = db.scalars(
        select(KnowledgeItem).where(KnowledgeItem.project_id == project.id)
    ).all()
    by_type: dict[str, list[KnowledgeItem]] = {}
    for item in items:
        by_type.setdefault(item.item_type, []).append(item)
    voices = {item.canonical_key: item for item in by_type.get("character", [])}
    assert set(voices) == {"Claire", "Drake"}
    assert voices["Claire"].status == "auto_approved"
    assert voices["Claire"].data_json["speech_style"] == "Cold short sentences when angry."
    storylines = by_type.get("storyline", [])
    assert len(storylines) == 1
    assert storylines[0].data_json["chapter_no"] == 1
    assert storylines[0].data_json["summary"].startswith("Claire")
    terms = by_type.get("term", [])
    assert len(terms) == 1
    assert terms[0].status == "candidate"
    # 候选落 translation/term_kind 键：与消费方（build_term_records/
    # classify_term/term_lock）读取键一致，模型建议不再被静默丢弃
    assert terms[0].data_json["translation"] == "Blackstone Castle"
    assert terms[0].data_json["term_kind"] == "place"
    assert "en" not in terms[0].data_json and "kind" not in terms[0].data_json

    assert has_prep_data(db, project.id) is True
    again = run_prep(db, project.id, document.id, fake, "fake-model")  # type: ignore[arg-type]
    assert again == {"skipped": True}


def test_prep_skips_user_approved_entries(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    approved = KnowledgeItem(
        project_id=project.id,
        item_type="character",
        canonical_key="Claire",
        data_json={
            "translation": "Claire",
            "personality": "User-confirmed personality.",
            "speech_style": "User-confirmed style.",
        },
        status="approved",
        source="manual",
    )
    db.add(approved)
    db.commit()

    report = run_prep(db, project.id, document.id, FakeChat(_prep_output()), "fake-model")  # type: ignore[arg-type]
    # Claire 已确认被跳过，只落 Drake；内容与 source 都不许被改写
    assert report == {"voices": 1, "storylines": 1, "terms": 1, "skipped": False}
    db.refresh(approved)
    assert approved.status == "approved"
    assert approved.source == "manual"
    assert approved.data_json["personality"] == "User-confirmed personality."
    assert approved.data_json["speech_style"] == "User-confirmed style."
    drake = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.canonical_key == "Drake",
        )
    ).one()
    assert drake.status == "auto_approved"
    assert drake.source == "prep"
    assert drake.data_json["speech_style"] == "Terse commands."


def test_storyline_injected_into_window_context(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    run_prep(db, project.id, document.id, FakeChat(_prep_output()), "fake-model")  # type: ignore[arg-type]
    segment_rows = db.scalars(
        select(SourceSegment).where(SourceSegment.project_id == project.id)
    ).all()
    window = [
        {
            "id": segment.id,
            "project_id": project.id,
            "chapter_id": segment.chapter_id,
            "segment_no": segment.segment_no,
            "segment_type": segment.segment_type,
            "speaker_name": segment.speaker_name,
            "source_text": segment.source_text,
            "source_hash": segment.source_hash,
        }
        for segment in segment_rows
    ]
    _seg_dicts, context, _style = window_material_internal(
        db, project.id, window, None, 0, False, False
    )
    assert "CHAPTER STORYLINE" in context.prompt_text
    assert "Claire被赶出庄园" in context.prompt_text
    # 声音卡只进 polish（draft_only=False）
    assert "SPEAKER VOICE" in context.prompt_text
    assert "Cold short sentences" in context.prompt_text


def test_prep_storyline_batch_failure_keeps_voice_and_terms(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    fake = FakeChat(_prep_output(), fail_stages={"prep_storyline"})
    report = run_prep(db, project.id, document.id, fake, "fake-model")  # type: ignore[arg-type]
    # 剧情卡批失败只丢剧情卡：声音卡与术语候选照常落库，不再整体抛异常
    assert report == {"voices": 2, "storylines": 0, "terms": 1, "skipped": False}
    items = db.scalars(
        select(KnowledgeItem).where(KnowledgeItem.project_id == project.id)
    ).all()
    by_type = {item.item_type for item in items}
    assert "character" in by_type and "term" in by_type
    assert "storyline" not in by_type


def test_prep_ignores_main_call_storylines(db: Session) -> None:
    # 主线输入含全剧跨章台词抽样，其 storyline 输出可能泄入后文信息；
    # 剧情卡必须只来自分批路径（输入仅章节标题 + 大纲）
    project, document, _chapter = _seed_project(db)
    output = _prep_output()
    output.storylines = [
        PrepStoryline(
            chapter_no=1,
            summary="跨章台词泄入的剧透摘要",
            key_events=[],
            prior_deps=[],
            foreshadowing=[],
            character_states={},
        )
    ]
    fake = FakeChat(output, storylines=[])  # 分批路径无产出
    report = run_prep(db, project.id, document.id, fake, "fake-model")  # type: ignore[arg-type]
    assert report["storylines"] == 0
    storyline_rows = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "storyline",
        )
    ).all()
    assert storyline_rows == []


def test_prep_check_running_interrupts_and_keeps_main_output(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    events: list[tuple[str, ...]] = []

    def check_running() -> None:
        events.append(("check",))
        raise RuntimeError("任务已取消")

    fake = FakeChat(_prep_output())
    with pytest.raises(RuntimeError, match="任务已取消"):
        run_prep(db, project.id, document.id, fake, "fake-model", check_running=check_running)  # type: ignore[arg-type]
    # 检查发生在批调用之前
    assert events == [("check",)]
    assert fake.stages == ["prep"]
    # 主调用产出的声音卡/术语在批循环前已 commit，取消不丢失
    kept = {
        item.item_type
        for item in db.scalars(
            select(KnowledgeItem).where(KnowledgeItem.project_id == project.id)
        )
    }
    assert "character" in kept and "term" in kept


def test_window_reference_skips_stale_translations(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    segments = db.scalars(
        select(SourceSegment).where(SourceSegment.project_id == project.id).order_by(SourceSegment.segment_no)
    ).all()
    first_ids = [segments[0].id, segments[1].id]
    second_ids = [segments[2].id]
    task = Task(
        task_type="translation",
        status="running",
        stage="analyzing",
        config_snapshot_json={"source_document_id": document.id},
    )
    db.add(task)
    db.flush()
    for index, ids in enumerate([first_ids, second_ids]):
        db.add(
            TaskItem(
                id=str(uuid.uuid4()),
                task_id=task.id,
                segment_id=ids[0],
                window_id=f"WIN_{index:04d}",
                status="succeeded" if index == 0 else "pending",
                phase="polish",
                attempts=1,
                window_segments_json=ids,
            )
        )
    # 知识编辑把更高版本 v2 标记 stale；参考块必须跳过 stale 取回 v1，
    # 否则旧译文经版本降序优先被注入
    for segment_id, text, version, freshness in [
        (segments[0].id, "CURRENT-OLD-TEXT", 1, "current"),
        (segments[0].id, "STALE-NEWER-TEXT", 2, "stale"),
        (segments[1].id, "CURRENT-NARRATION", 1, "current"),
    ]:
        db.add(
            Translation(
                segment_id=segment_id,
                version=version,
                stage="polished",
                target_text=text,
                review_status="unreviewed",
                freshness_status=freshness,
                source_hash=segments[0].source_hash,
            )
        )
    db.commit()

    prev, _ = _adjacent_window_texts(db, task.id, "WIN_0001", "polished")
    assert "CURRENT-OLD-TEXT" in prev
    assert "CURRENT-NARRATION" in prev
    assert "STALE-NEWER-TEXT" not in prev


def test_storyline_id_links_to_mark_stale(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    run_prep(db, project.id, document.id, FakeChat(_prep_output()), "fake-model")  # type: ignore[arg-type]
    storyline_item = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "storyline",
        )
    ).one()
    segment_rows = db.scalars(
        select(SourceSegment).where(SourceSegment.project_id == project.id)
    ).all()
    window = [
        {
            "id": segment.id,
            "project_id": project.id,
            "chapter_id": segment.chapter_id,
            "segment_no": segment.segment_no,
            "segment_type": segment.segment_type,
            "speaker_name": segment.speaker_name,
            "source_text": segment.source_text,
            "source_hash": segment.source_hash,
        }
        for segment in segment_rows
    ]
    _seg_dicts, context, _style = window_material_internal(
        db, project.id, window, None, 0, False, False
    )
    # 剧情卡 id 并入快照 knowledge_ids：编辑剧情卡能命中 mark_stale_for_knowledge
    assert context.snapshot["storyline_id"] == storyline_item.id
    assert storyline_item.id in context.snapshot["knowledge_ids"]

    db.add(
        Translation(
            segment_id=segment_rows[0].id,
            version=1,
            stage="draft",
            target_text="Translated.",
            review_status="unreviewed",
            freshness_status="current",
            source_hash=segment_rows[0].source_hash,
            context_snapshot_json=json.dumps(context.snapshot),
        )
    )
    db.commit()
    assert mark_stale_for_knowledge(db, storyline_item.id) == 1


def test_adjacent_window_texts_uses_stage_translations(db: Session) -> None:
    project, document, _chapter = _seed_project(db)
    segments = db.scalars(
        select(SourceSegment).where(SourceSegment.project_id == project.id).order_by(SourceSegment.segment_no)
    ).all()
    first_ids = [segments[0].id, segments[1].id]
    second_ids = [segments[2].id]
    task = Task(
        task_type="translation",
        status="running",
        stage="analyzing",
        config_snapshot_json={"source_document_id": document.id},
    )
    db.add(task)
    db.flush()
    for index, ids in enumerate([first_ids, second_ids]):
        db.add(
            TaskItem(
                id=str(uuid.uuid4()),
                task_id=task.id,
                segment_id=ids[0],
                window_id=f"WIN_{index:04d}",
                status="succeeded" if index == 0 else "pending",
                phase="polish",
                attempts=1,
                window_segments_json=ids,
            )
        )
    for segment_id, text in [
        (segments[0].id, "Claire (coldly): Vincent, you're my fiancé!"),
        (segments[1].id, "The legend of Blackstone Castle spans centuries."),
        (segments[2].id, "Drake (flatly): Enough. She keeps the room."),
    ]:
        db.add(
            Translation(
                segment_id=segment_id,
                version=1,
                stage="polished",
                target_text=text,
                review_status="unreviewed",
                freshness_status="current",
                source_hash=segments[0].source_hash,
            )
        )
    db.commit()

    prev, next_ = _adjacent_window_texts(db, task.id, "WIN_0001", "polished")
    assert "Vincent, you're my fiancé!" in prev
    assert "Blackstone Castle" in prev
    assert "WIN_0000" not in prev
    # 末窗无后窗
    assert next_ == ""
    # 首窗无前文，后窗为源文
    first_prev, first_next = _adjacent_window_texts(db, task.id, "WIN_0000", "polished")
    assert first_prev == ""
    assert "Drake（语气冷漠）" in first_next
    # 无译文阶段降级为空
    empty_prev, _ = _adjacent_window_texts(db, task.id, "WIN_0001", "draft")
    assert empty_prev == ""

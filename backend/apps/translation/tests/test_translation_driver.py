"""P2.3f 术语定名与翻译任务驱动测试。

移植 term_lock.rs 的 3 个用例，并覆盖 worker.rs 中与翻译驱动相关的重试、
取消与续跑语义；端到端用例验证 draft+polished 落库、任务状态与进度明细。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeItem
from apps.translation.models.translation_output import TaskItem, Translation
from apps.translation.models.translation_project import (
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation import driver
from apps.translation.translation.context_cache import invalidate_project_knowledge
from apps.translation.translation.importer import sha256
from apps.translation.translation.llm_adapter import TranslationLLMError
from apps.translation.translation.prompts import TERM_LOCK_SYSTEM
from apps.translation.translation.term_lock import (
    TermsLockOutput,
    has_pending_untranslated_terms,
    lock_untranslated_terms,
)
from apps.translation.translation.translation import (
    CarryOverModel,
    DraftOutputModel,
    PolishOutputModel,
    TranslationEntryModel,
)
from core.database import Base, make_engine
from core.llm.errors import ConfigurationError
from core.models.settings import ModelSettings
from core.models.task import Task

Terms = list[tuple[str, str, dict[str, Any]]]


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[Session]:
    engine = make_engine(f"sqlite:///{tmp_path / 'translation_driver.db'}")
    Base.metadata.create_all(engine)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        invalidate_project_knowledge(None)


def _seed(
    db: Session,
    texts: list[str],
    *,
    chapter_ids: list[str] | None = None,
    terms: Terms | None = None,
    task_status: str = "running",
) -> tuple[TranslationProject, SourceDocument, Task, list[SourceSegment]]:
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
    segments: list[SourceSegment] = []
    for index, text in enumerate(texts, start=1):
        chapter_id = chapter_ids[index - 1] if chapter_ids is not None else None
        segment = SourceSegment(
            id=str(uuid.uuid4()),
            project_id=project.id,
            source_document_id=document.id,
            chapter_id=chapter_id,
            segment_no=index,
            segment_type="dialogue",
            source_text=text,
            source_start=index * 10,
            source_end=index * 10,
            source_hash=sha256(text),
        )
        db.add(segment)
        segments.append(segment)
    for canonical_key, status, data in terms or []:
        db.add(
            KnowledgeItem(
                id=str(uuid.uuid4()),
                project_id=project.id,
                item_type="term",
                canonical_key=canonical_key,
                data_json=data,
                status=status,
            )
        )
    # 预生成标记：让 run_prep 幂等跳过，避免 FakeChat 消耗一次调用配额
    db.add(
        KnowledgeItem(
            id=str(uuid.uuid4()),
            project_id=project.id,
            item_type="character",
            canonical_key="_prep_marker",
            data_json={},
            status="auto_approved",
            source="prep",
        )
    )
    db.add(
        ModelSettings(
            id=1,
            default_base_url="https://example.test/v1",
            default_model_name="fake-model",
        )
    )
    task = Task(
        task_type="translation",
        status=task_status,
        stage="preprocessing",
        config_snapshot_json={"source_document_id": document.id},
    )
    db.add(task)
    db.commit()
    return project, document, task, segments


class FakeChat:
    """按 stage 返回预设模型结果的同步 chat；记录调用顺序供断言。"""

    def __init__(self, segment_ids: list[str] | None = None) -> None:
        self.segment_ids = list(segment_ids or [])
        self.calls: list[dict[str, Any]] = []
        self.handler: Callable[[str, list[dict], type[BaseModel]], Any] | None = None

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
    ) -> Any:
        self.calls.append(
            {
                "messages": messages,
                "schema": schema,
                "stage": stage,
                "thinking": thinking,
                "temperature": temperature,
            }
        )
        assert self.handler is not None
        return self.handler(stage, messages, schema)

    def segments_in(self, messages: list[dict]) -> list[tuple[str, str]]:
        text = "\n".join(
            message.get("content", "")
            for message in messages
            if isinstance(message.get("content"), str)
        )
        found: list[tuple[str, str]] = []
        for segment_id in self.segment_ids:
            marker = f"[{segment_id}] "
            start = text.find(marker)
            if start == -1:
                continue
            start += len(marker)
            end = text.find("[", start)
            source = text[start:end] if end != -1 else text[start:]
            found.append((segment_id, source.strip()))
        return found


def _draft_response(fake: FakeChat, messages: list[dict]) -> DraftOutputModel:
    pairs = fake.segments_in(messages)
    assert pairs
    return DraftOutputModel(
        window_id="WIN_FAKE",
        translations=[
            TranslationEntryModel(segment_id=segment_id, target_text=f"EN:{source}")
            for segment_id, source in pairs
        ],
        carry_over=CarryOverModel(ongoing_state=f"draft:{pairs[0][1]}"),
    )


def _polish_response(fake: FakeChat, messages: list[dict]) -> PolishOutputModel:
    pairs = fake.segments_in(messages)
    assert pairs
    return PolishOutputModel(
        window_id="WIN_FAKE",
        translations=[
            TranslationEntryModel(segment_id=segment_id, target_text=f"POLISHED:{source}")
            for segment_id, source in pairs
        ],
        carry_over=CarryOverModel(ongoing_state=f"polished:{pairs[0][1]}"),
    )


def _seed_windows(
    db: Session,
    task: Task,
    segments: list[SourceSegment],
    windows: list[list[int]],
) -> list[TaskItem]:
    """手工造窗口任务项：窗口规划改软切后，小样本不再自动切成多窗。"""
    items: list[TaskItem] = []
    for index, idxs in enumerate(windows):
        item = TaskItem(
            task_id=task.id,
            segment_id=segments[idxs[0]].id,
            window_id=f"WIN_{index:04d}",
            window_segments_json=[segments[i].id for i in idxs],
        )
        db.add(item)
        items.append(item)
    db.commit()
    return items


def _install_chat(
    monkeypatch: pytest.MonkeyPatch,
    segments: list[SourceSegment],
    handler: Callable[[FakeChat, str, list[dict], type[BaseModel]], Any] | None = None,
    term_map: dict[str, str] | None = None,
) -> FakeChat:
    # prompt 按窗口内序号呈现段（落库前才映射回 uuid），fake 按序号找标记
    fake = FakeChat([str(index + 1) for index in range(len(segments))])

    def default_handler(stage: str, messages: list[dict], schema: type[BaseModel]) -> Any:
        if stage == "draft":
            return _draft_response(fake, messages)
        if stage == "polish":
            return _polish_response(fake, messages)
        if stage == "term_lock":
            return TermsLockOutput(terms=dict(term_map or {}))
        raise AssertionError(f"unexpected stage: {stage}")

    fake.handler = (
        (lambda stage, messages, schema: handler(fake, stage, messages, schema))
        if handler is not None
        else default_handler
    )
    # driver 从任务快照构造 TranslationChat；patch 构造器本身拦截
    monkeypatch.setattr(driver, "TranslationChat", lambda cfg: fake)
    return fake


def _run(db: Session, task_id: int) -> list[tuple[str, int | None]]:
    stage_calls: list[tuple[str, int | None]] = []

    def update_stage(stage: str, progress: int | None) -> None:
        stage_calls.append((stage, progress))
        values: dict[str, Any] = {"stage": stage, "updated_at": func.now()}
        if progress is not None:
            values["progress"] = progress
        db.execute(
            update(Task)
            .where(Task.id == task_id, Task.status != "canceled")
            .values(**values)
        )
        db.commit()

    driver.run_translation_task(db, task_id, update_stage)
    return stage_calls


def _lock_chat(response: Any) -> FakeChat:
    fake = FakeChat()
    fake.handler = lambda stage, messages, schema: response
    return fake


# ---------- term_lock.rs 移植 ----------


def test_lock_untranslated_terms(db: Session) -> None:
    project, document, _task, segments = _seed(
        db,
        ["狼后望着月亮。", "狼后说：够了。"],
        terms=[
            ("狼后", "approved", {"term_kind": "title"}),
            ("猎魔人", "auto_approved", {"translation": "Hunter"}),
        ],
    )
    db.add(
        Translation(
            segment_id=segments[0].id,
            version=1,
            stage="draft",
            target_text="The wolf queen looked at the moon.",
        )
    )
    db.commit()

    assert has_pending_untranslated_terms(db, project.id)

    fake = _lock_chat(TermsLockOutput(terms={"狼后": "Luna Queen"}))
    locked = lock_untranslated_terms(db, project.id, document.id, fake, "fake-model")
    assert locked == 1
    assert not has_pending_untranslated_terms(db, project.id)
    assert fake.calls[0]["stage"] == "term_lock"
    assert fake.calls[0]["messages"][0]["content"] == TERM_LOCK_SYSTEM

    db.expire_all()
    wolf = db.scalar(
        select(KnowledgeItem).where(KnowledgeItem.canonical_key == "狼后")
    )
    assert wolf is not None
    assert wolf.data_json["translation"] == "Luna Queen"
    assert wolf.data_json["term_kind"] == "title"
    assert wolf.data_json["enforcement"] == "exact"
    assert wolf.version == 2
    # 已有译名的术语未被覆盖
    hunter = db.scalar(
        select(KnowledgeItem).where(KnowledgeItem.canonical_key == "猎魔人")
    )
    assert hunter is not None
    assert hunter.data_json["translation"] == "Hunter"


def test_lock_without_samples_skips(db: Session) -> None:
    project, _document, _task, _segments = _seed(
        db, ["狼后望着月亮。"], terms=[("狼后", "approved", {})]
    )
    fake = FakeChat()
    fake.handler = lambda stage, messages, schema: (_ for _ in ()).throw(
        AssertionError("LLM 不应被调用")
    )
    # 文档里没有待定术语样本时不会调用 LLM
    locked = lock_untranslated_terms(db, project.id, "other-document", fake, "fake")
    assert locked == 0
    assert fake.calls == []


def test_bad_llm_json_not_blocking(db: Session) -> None:
    project, document, _task, _segments = _seed(
        db, ["狼后望着月亮。"], terms=[("狼后", "approved", {})]
    )
    fake = _lock_chat({"unexpected": True})
    locked = lock_untranslated_terms(db, project.id, document.id, fake, "fake")
    assert locked == 0
    assert has_pending_untranslated_terms(db, project.id)


def test_context_length_not_blocking(db: Session) -> None:
    """术语锁定请求超限时跳过锁定继续流程，而不是整任务失败死循环。

    回归：context_length 不在非阻塞码内时，待定术语过多会让锁定请求
    超限 → 任务 failed → 重试时 gate 重跑同样请求必然再失败。
    """
    project, document, _task, _segments = _seed(
        db, ["狼后望着月亮。"], terms=[("狼后", "approved", {})]
    )
    fake = FakeChat()

    def handler(stage, messages, schema):
        raise TranslationLLMError("上下文超限", False, "context_length")

    fake.handler = handler
    locked = lock_untranslated_terms(db, project.id, document.id, fake, "fake")
    assert locked == 0
    assert has_pending_untranslated_terms(db, project.id)


# ---------- worker.rs 相关语义 ----------


def test_recover_running_items(db: Session) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])
    item = TaskItem(
        task_id=task.id,
        segment_id=segments[0].id,
        window_id="WIN_0000",
        status="running",
        phase="draft",
        attempts=1,
        window_segments_json=[segments[0].id],
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )
    db.add(item)
    db.commit()

    assert driver.recover_running_items(db, task.id) == 1
    db.expire_all()
    row = db.get(TaskItem, item.id)
    assert row is not None
    assert (row.status, row.finished_at) == ("pending", None)
    # 已回收后再次执行不重复计数
    assert driver.recover_running_items(db, task.id) == 0


def test_mark_failed_retry_then_fail(db: Session) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])
    item = TaskItem(
        task_id=task.id,
        segment_id=segments[0].id,
        window_id="WIN_0000",
        status="pending",
        phase="draft",
        attempts=0,
        window_segments_json=[segments[0].id],
    )
    db.add(item)
    db.commit()

    for expected_attempts, expected_status in ((1, "retrying"), (2, "retrying"), (3, "failed")):
        claimed = driver._claim_next_item(db, task.id, "draft")
        assert claimed is not None
        assert claimed.attempts == expected_attempts
        driver._mark_failed(db, task.id, item.id, "timeout", True)
        db.expire_all()
        row = db.get(TaskItem, item.id)
        assert row is not None
        assert row.status == expected_status
    assert driver._progress_of(db, task.id)["failed"] == 1


def test_draft_retryable_error_exhausts_attempts(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def handler(fake, stage, messages, schema):
        raise TranslationLLMError("模拟超时", True, "timeout")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    assert len(fake.calls) == 3
    db.expire_all()
    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task.id))
    assert item is not None
    assert item.status == "failed"
    assert item.attempts == 3
    assert item.error_code == "timeout"
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"
    assert task_row.stage == "failed"
    assert task_row.error == "有执行节点失败，请重试失败节点。"


def test_non_retryable_draft_error_fails_immediately(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def handler(fake, stage, messages, schema):
        raise TranslationLLMError("上下文超限", False, "context_length")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    assert len(fake.calls) == 1
    db.expire_all()
    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task.id))
    assert item is not None
    assert item.status == "failed"
    assert item.attempts == 1
    assert item.error_code == "context_length"
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"


def test_polish_validation_failure_retries_then_fails(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """polish 校验失败与 draft 对齐按可重排处理：3 次尝试耗尽后才 failed。

    回归：曾按非重排处理，模型输出波动导致的一次校验失败会让窗口
    直接永久失败，任务重试后再失败，没有任何恢复机会。
    """
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def handler(fake, stage, messages, schema):
        if stage == "draft":
            return _draft_response(fake, messages)
        if stage == "polish":
            return PolishOutputModel(window_id="WIN_FAKE", translations=[])
        raise AssertionError(f"unexpected stage: {stage}")

    _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    db.expire_all()
    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task.id))
    assert item is not None
    assert item.status == "failed"
    # attempts 为 item 级配额：draft 成功占 1 次，polish 重试 2 次后达 3 次上限
    assert item.attempts == 3
    assert item.error_code == "window_validation"
    draft_count = db.scalar(
        select(func.count())
        .select_from(Translation)
        .where(Translation.stage == "draft")
    )
    assert draft_count == 1
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"
    assert task_row.error == "有执行节点失败，请重试失败节点。"


def test_canceled_task_stops_driver(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def handler(fake, stage, messages, schema):
        if stage == "draft":
            db.execute(update(Task).where(Task.id == task.id).values(status="canceled"))
            db.commit()
            return _draft_response(fake, messages)
        raise AssertionError("取消后不应继续调用模型")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    assert len(fake.calls) == 1
    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "canceled"
    assert task_row.stage != "done"
    item = db.scalar(select(TaskItem).where(TaskItem.task_id == task.id))
    assert item is not None
    # Draft 已成功，窗口转入 polish；取消后不再继续润色
    assert (item.phase, item.status) == ("polish", "pending")


# ---------- 端到端 ----------


def test_end_to_end_draft_polish_terms_and_progress(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = ["狼后登场。", "狼后发怒。", "猎魔人出现。", "结局。"]
    _project, _document, task, segments = _seed(
        db,
        texts,
        chapter_ids=["c1", "c1", "c2", "c2"],
        terms=[("狼后", "approved", {})],
    )
    fake = _install_chat(monkeypatch, segments, term_map={"狼后": "Luna Queen"})
    _run(db, task.id)

    # 先完成全部 Draft，再锁术语，最后逐窗 Polish
    # （窗口规划软切后小样本并为单窗）
    assert [call["stage"] for call in fake.calls] == [
        "draft",
        "term_lock",
        "polish",
    ]

    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert (task_row.status, task_row.stage, task_row.progress) == ("done", "done", 100)
    assert task_row.error is None

    items = db.scalars(
        select(TaskItem).where(TaskItem.task_id == task.id).order_by(TaskItem.window_id)
    ).all()
    assert [(item.window_id, item.phase, item.status, item.attempts) for item in items] == [
        ("WIN_0000", "polish", "succeeded", 2),
    ]

    for segment in segments:
        rows = db.scalars(
            select(Translation)
            .where(Translation.segment_id == segment.id)
            .order_by(Translation.version)
        ).all()
        assert [row.stage for row in rows] == ["draft", "polished"]
        assert rows[0].target_text == f"EN:{segment.source_text}"
        assert rows[1].target_text == f"POLISHED:{segment.source_text}"

    progress = task_row.progress_detail_json
    assert progress["phase"] == "polish"
    assert progress["draft_done"] == 1
    assert set(progress["draft_carry"]) == {"WIN_0000"}
    assert progress["terms_locked"] == {"locked": 1}
    assert (progress["done"], progress["total"]) == (1, 1)
    assert progress["carry_over"]["ongoing_state"] == "polished:狼后登场。"

    # 单窗润色不带前窗 carry（窗口规划软切后小样本并为单窗）
    polish_calls = [call for call in fake.calls if call["stage"] == "polish"]
    first_context = polish_calls[0]["messages"][-1]["content"]
    assert "CARRY-OVER STATE" not in first_context

    wolf = db.scalar(select(KnowledgeItem).where(KnowledgeItem.canonical_key == "狼后"))
    assert wolf is not None
    assert wolf.data_json["translation"] == "Luna Queen"


def test_resume_from_persisted_progress(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, segments = _seed(
        db, ["第一句。", "第二句。"], chapter_ids=["c1", "c2"]
    )
    first_item, second_item = _seed_windows(db, task, segments, [[0], [1]])

    # 第一窗已完整跑完：draft/polished 已落库、item 已成功
    first_segment = segments[0]
    db.add(
        Translation(
            segment_id=first_segment.id,
            version=1,
            stage="draft",
            target_text="EN-OLD",
            freshness_status="current",
            source_hash=first_segment.source_hash,
        )
    )
    db.add(
        Translation(
            segment_id=first_segment.id,
            version=2,
            stage="polished",
            target_text="POLISHED-OLD",
            freshness_status="current",
            source_hash=first_segment.source_hash,
        )
    )
    first_item.phase = "polish"
    first_item.status = "succeeded"
    first_item.attempts = 1
    second_item.status = "pending"
    second_item.phase = "draft"
    task.progress_detail_json = {
        "terms_locked": {"locked": 0, "pipeline": True},
        "carry_over": {
            "forms_of_address": [],
            "ongoing_state": "resume-carry",
            "open_threads": [],
            "active_expressions": [],
        },
        "done": 1,
        "total": 2,
        "phase": "polish",
    }
    db.commit()

    def handler(fake, stage, messages, schema):
        if stage == "term_lock":
            raise AssertionError("术语已锁定，不应重复定名")
        if stage == "draft":
            return _draft_response(fake, messages)
        if stage == "polish":
            return _polish_response(fake, messages)
        raise AssertionError(f"unexpected stage: {stage}")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    assert [call["stage"] for call in fake.calls] == ["draft", "polish"]
    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "done"
    progress = task_row.progress_detail_json
    assert (progress["done"], progress["total"]) == (2, 2)
    assert progress["carry_over"]["ongoing_state"] == "polished:第二句。"

    first_rows = db.scalars(
        select(Translation)
        .where(Translation.segment_id == first_segment.id)
        .order_by(Translation.version)
    ).all()
    assert [row.target_text for row in first_rows] == ["EN-OLD", "POLISHED-OLD"]
    second_rows = db.scalars(
        select(Translation).where(Translation.segment_id == segments[1].id)
    ).all()
    assert sorted(row.stage for row in second_rows) == ["draft", "polished"]
    assert "resume-carry" in fake.calls[1]["messages"][-1]["content"]


class _FakeVoiceResult:
    character_count = 2
    card_count = 2
    batch_count = 1
    model_name = "fake"
    config_source = "task"


def test_voice_cards_generated_inside_translation_pipeline(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一键翻译管线自动生成声音卡：无已有卡片时生成一次，任务正常完成。"""
    _project, _document, task, segments = _seed(db, ["第一句。"])
    calls: dict[str, int] = {"generate": 0}

    def fake_list(_db, _project_id):
        return []

    def fake_generate(_db, _project_id, **kwargs):
        calls["generate"] += 1
        return _FakeVoiceResult()

    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.list_voice_cards", fake_list
    )
    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.generate_voice_cards", fake_generate
    )
    _install_chat(monkeypatch, segments)
    _run(db, task.id)

    assert calls["generate"] == 1
    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None and task_row.status == "done"


def test_voice_cards_skipped_when_present(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有声音卡时管线不重复生成。"""
    _project, _document, task, segments = _seed(db, ["第一句。"])
    calls: dict[str, int] = {"generate": 0}

    def fake_list(_db, _project_id):
        return [{"id": "v1"}]

    def fake_generate(_db, _project_id, **kwargs):
        calls["generate"] += 1
        return _FakeVoiceResult()

    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.list_voice_cards", fake_list
    )
    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.generate_voice_cards", fake_generate
    )
    _install_chat(monkeypatch, segments)
    _run(db, task.id)

    assert calls["generate"] == 0
    task_row = db.get(Task, task.id)
    assert task_row is not None and task_row.status == "done"


def test_voice_cards_failure_degrades_gracefully(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """声音卡生成失败不阻塞翻译：降级为无声音卡翻译，任务仍完成。"""
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def fake_list(_db, _project_id):
        return []

    def fake_generate(_db, _project_id, **kwargs):
        raise RuntimeError("voice card boom")

    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.list_voice_cards", fake_list
    )
    monkeypatch.setattr(
        "apps.translation.translation.voice_cards.generate_voice_cards", fake_generate
    )
    _install_chat(monkeypatch, segments)
    _run(db, task.id)

    task_row = db.get(Task, task.id)
    assert task_row is not None and task_row.status == "done"


def test_missing_model_config_fails_task_with_setup_hint(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, segments = _seed(db, ["第一句。"])

    def handler(fake, stage, messages, schema):
        raise ConfigurationError("模型配置缺失")

    _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"
    assert task_row.error == "请先在设置页配置模型服务"


def test_missing_source_document_fails_task(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project, _document, task, _segments = _seed(db, ["第一句。"])
    task.config_snapshot_json = {}
    db.commit()
    _install_chat(monkeypatch, [])
    _run(db, task.id)

    db.expire_all()
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"
    assert task_row.stage == "failed"
    assert "source_document_id" in (task_row.error or "")


def test_polish_waits_and_task_fails_when_draft_failed(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """draft 永久失败后润色断链退回待重试，任务应收敛 failed 而非 running 空转。

    回归：断链检查曾用 TaskItem.id（随机 uuid）比较窗口序，是否退回 pending
    全凭 uuid 大小（约 50%），退回后任务因 active 判定永不收敛，被 Worker
    反复领取空转；未退回时润色还会在 carry 断链下继续执行。
    """
    _project, _document, task, segments = _seed(
        db,
        ["第一句。", "第二句。", "第三句。", "第四句。"],
        chapter_ids=["c1", "c1", "c2", "c2"],
    )
    _seed_windows(db, task, segments, [[0, 1], [2, 3]])

    def handler(fake, stage, messages, schema):
        if stage == "draft":
            # 仅窗口 1（第一次 draft 调用）失败；窗口 2 正常产出并转入 polish
            if len(fake.calls) == 1:
                raise TranslationLLMError("上下文超限", False, "context_length")
            return _draft_response(fake, messages)
        raise AssertionError("前序窗口失败时润色应被断链拦截")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    # 窗口 2 的 polish 项存在但从未执行：断链检查直接退回待重试
    assert [call["stage"] for call in fake.calls] == ["draft", "draft"]
    db.expire_all()
    items = db.scalars(
        select(TaskItem).where(TaskItem.task_id == task.id).order_by(TaskItem.window_id)
    ).all()
    assert {(i.window_id, i.phase, i.status) for i in items} == {
        ("WIN_0000", "draft", "failed"),
        ("WIN_0001", "polish", "pending"),
    }
    polish_item = next(i for i in items if i.phase == "polish")
    # 仅保留 draft 领取的 1 次；断链退回时 polish 领取的自增已回退
    assert polish_item.attempts == 1
    task_row = db.get(Task, task.id)
    assert task_row is not None
    assert task_row.status == "failed"
    assert task_row.error == "有执行节点失败，请重试失败节点。"


def test_retry_reverts_stale_polish_window_to_draft(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """draft 被知识编辑置 stale 的窗口，重试必须回退 draft 重跑而不是死循环。

    回归：retry 若只把 failed 项重置 pending，polish 会再次 draft_missing
    永久失败（_latest_window_draft 要求 freshness=current），任务陷入
    失败-重试循环且没有任何恢复出口。
    """
    from apps.translation.api.translation import retry_task

    _project, _document, task, segments = _seed(
        db,
        ["第一句。", "第二句。", "第三句。", "第四句。"],
        chapter_ids=["c1", "c1", "c2", "c2"],
    )
    _seed_windows(db, task, segments, [[0, 1], [2, 3]])
    polish_calls = {"count": 0}

    def handler(fake, stage, messages, schema):
        if stage == "draft":
            return _draft_response(fake, messages)
        if stage == "polish":
            polish_calls["count"] += 1
            if polish_calls["count"] == 2:
                # 窗口 1 润色以 draft_missing 永久失败（与 stale 场景同错误码）
                raise TranslationLLMError(
                    "draft 缺失，窗口需重新执行 draft 阶段", False, "draft_missing"
                )
            return _polish_response(fake, messages)
        raise AssertionError(f"unexpected stage: {stage}")

    fake = _install_chat(monkeypatch, segments, handler)
    _run(db, task.id)

    db.expire_all()
    items = db.scalars(
        select(TaskItem).where(TaskItem.task_id == task.id).order_by(TaskItem.window_id)
    ).all()
    assert {(i.window_id, i.phase, i.status) for i in items} == {
        ("WIN_0000", "polish", "succeeded"),
        ("WIN_0001", "polish", "failed"),
    }
    task_row = db.get(Task, task.id)
    assert task_row is not None and task_row.status == "failed"

    # 模拟失败后用户编辑知识：窗口 1 的 draft 被标记 stale
    win1_item = next(i for i in items if i.window_id == "WIN_0001")
    win1_ids = win1_item.window_segments_json or []
    db.execute(
        update(Translation)
        .where(Translation.segment_id.in_(win1_ids), Translation.stage == "draft")
        .values(freshness_status="stale")
    )
    db.commit()

    retry_task(str(task.id), db=db)
    db.expire_all()
    win1 = db.execute(
        select(TaskItem).where(TaskItem.id == win1_item.id)
    ).scalar_one()
    # 窗口 draft 不可用：phase 回退 draft，重跑后才可能 polish 成功
    assert win1.phase == "draft"
    assert win1.status == "pending"

    db.execute(update(Task).where(Task.id == task.id).values(status="running"))
    db.commit()
    _run(db, task.id)

    db.expire_all()
    win1 = db.execute(
        select(TaskItem).where(TaskItem.id == win1_item.id)
    ).scalar_one()
    assert win1.status == "succeeded"
    task_row = db.get(Task, task.id)
    assert task_row is not None and task_row.status == "done"
    # 初始 2 次 draft + 回退后重跑 1 次
    assert sum(1 for call in fake.calls if call["stage"] == "draft") == 3

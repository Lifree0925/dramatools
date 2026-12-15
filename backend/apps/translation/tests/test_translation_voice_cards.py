"""角色声音卡：材料抽样、生成替换、窗口注入与 API 契约。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.translation.api import translation as translation_api
from apps.translation.models.translation_knowledge import KnowledgeAlias, KnowledgeItem
from apps.translation.models.translation_project import (
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.context_builder import DEFAULT_BUDGET, build_context
from apps.translation.translation.context_cache import invalidate_project_knowledge
from apps.translation.translation.llm_adapter import TranslationLLMError
from apps.translation.translation.voice_cards import (
    VoiceCardDraft,
    VoiceCardGenerationError,
    VoiceCardsOutput,
    VoiceEmotionalRange,
    VoiceRewriteExample,
    collect_voice_materials,
    generate_voice_cards,
)
from core.database import Base, get_db, make_engine
from core.llm.resolve import EndpointConfig
from core.models.task import Task


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'voice-cards.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()
    invalidate_project_knowledge(None)


@pytest.fixture()
def db(engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        yield session


def _seed(db: Session) -> tuple[TranslationProject, SourceDocument]:
    project = TranslationProject(name="声音卡测试")
    db.add(project)
    db.flush()
    document = SourceDocument(
        project_id=project.id,
        version=1,
        filename="script.txt",
        format="txt",
        raw_path="",
        normalized_text_path="",
        content_hash="hash",
        status="imported",
    )
    db.add(document)
    db.flush()
    project.active_source_document_id = document.id
    db.add(
        SourceSegment(
            project_id=project.id,
            source_document_id=document.id,
            segment_no=0,
            segment_type="outline",
            source_text="人物小传：林小雨外冷内热；陈默寡言但执拗。",
            source_start=0,
            source_end=1,
            source_hash="outline",
        )
    )
    db.commit()
    return project, document


def _add_line(
    db: Session,
    project: TranslationProject,
    document: SourceDocument,
    no: int,
    speaker: str,
    text: str,
) -> None:
    db.add(
        SourceSegment(
            project_id=project.id,
            source_document_id=document.id,
            segment_no=no,
            segment_type="dialogue",
            speaker_name=speaker,
            source_text=text,
            source_start=no,
            source_end=no,
            source_hash=f"hash-{no}",
        )
    )


def _add_profile(
    db: Session,
    project_id: str,
    name: str,
    *,
    aliases: list[str] | None = None,
    translation: str = "",
) -> KnowledgeItem:
    item = KnowledgeItem(
        project_id=project_id,
        item_type="character",
        canonical_key=name,
        data_json={
            "translation": translation,
            "personality": "Guarded but decisive.",
            "speech_style": "Uses compact, direct lines.",
        },
        status="approved",
    )
    db.add(item)
    db.flush()
    for alias in aliases or []:
        db.add(
            KnowledgeAlias(
                knowledge_id=item.id,
                alias=alias,
                alias_type="variant",
                status="approved",
            )
        )
    db.commit()
    return item


def _card(name: str, style: str = "Short, clipped sentences.") -> VoiceCardDraft:
    return VoiceCardDraft(
        name=name,
        speaking_style=style,
        emotional_range=VoiceEmotionalRange(
            anger="Drops articles and shortens sentences.",
            mockery="Uses dry rhetorical questions.",
            tenderness="Softens volume but keeps direct wording.",
            fear="Repeats short fragments.",
        ),
        address_habits="Uses given names; never uses titles.",
        language_taboos=["Formal subordinate clauses"],
        rewrite_examples=[
            VoiceRewriteExample(
                neutral_line="Please leave now.",
                in_voice_line="Go. Now.",
            ),
            VoiceRewriteExample(
                neutral_line="I am not afraid.",
                in_voice_line="Afraid? Not me.",
            ),
        ],
    )


class FakeChat:
    def __init__(
        self,
        output: VoiceCardsOutput | None = None,
        error: TranslationLLMError | None = None,
        *,
        cards_fn: Callable[[str], list[VoiceCardDraft]] | None = None,
    ) -> None:
        self.output = output
        self.error = error
        # cards_fn 按当批输入文本返回角色卡，用于校验批切分而非全量吐卡
        self.cards_fn = cards_fn
        self.stages: list[str] = []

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
        self.stages.append(stage)
        assert schema is VoiceCardsOutput
        if self.error is not None:
            raise self.error
        if self.cards_fn is not None:
            user = next(
                (
                    message.get("content")
                    for message in messages
                    if message.get("role") == "user"
                    and isinstance(message.get("content"), str)
                ),
                "",
            )
            return VoiceCardsOutput(cards=self.cards_fn(user))
        assert self.output is not None
        return self.output


def test_voice_material_sampling_covers_emotion_diversity(db: Session) -> None:
    project, document = _seed(db)
    _add_profile(db, project.id, "林小雨", translation="Lin")
    cues = ["冷笑", "怒吼", "温柔", "恐惧"]
    for index in range(1, 26):
        cue = cues[index % len(cues)]
        _add_line(db, project, document, index, "林小雨", f"林小雨（{cue}）：这是第{index}句。")
    db.commit()

    materials = collect_voice_materials(db, project.id)
    role = next(row for row in materials.roles if row.name == "林小雨")
    assert len(role.samples) == 20
    selected_cues = " ".join(sample.cue for sample in role.samples)
    assert "冷笑" in selected_cues
    assert "怒吼" in selected_cues
    assert "温柔" in selected_cues
    assert "恐惧" in selected_cues
    assert "[SOURCE OUTLINE]" not in materials.outline
    assert "人物小传" in materials.outline


def test_generate_voice_cards_replaces_old_cards(db: Session) -> None:
    project, document = _seed(db)
    _add_profile(db, project.id, "林小雨", aliases=["小雨"], translation="Lin")
    _add_profile(db, project.id, "陈默", translation="Chen")
    _add_line(db, project, document, 1, "林小雨", "林小雨（冷笑）：你也配？")
    _add_line(db, project, document, 2, "陈默", "陈默：我只问一次。")
    old = KnowledgeItem(
        project_id=project.id,
        item_type="voice",
        canonical_key="林小雨",
        data_json={"speaking_style": "old"},
        status="approved",
        source="voice_card",
    )
    db.add(old)
    db.flush()
    old_id = old.id
    db.add(
        KnowledgeAlias(
            knowledge_id=old_id,
            alias="小雨",
            alias_type="speaker_form",
            status="approved",
        )
    )
    db.commit()

    fake = FakeChat(VoiceCardsOutput(cards=[_card("林小雨"), _card("陈默")]))
    result = generate_voice_cards(
        db,
        project.id,
        chat=fake,  # type: ignore[arg-type]
        model_name="mock-model",
    )

    assert result.character_count == 2
    assert result.card_count == 2
    assert fake.stages == ["voice_cards"]
    rows = db.scalars(
        select(KnowledgeItem)
        .where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "voice",
        )
        .order_by(KnowledgeItem.canonical_key)
    ).all()
    assert [row.canonical_key for row in rows] == ["林小雨", "陈默"]
    assert old_id not in {row.id for row in rows}
    lin = next(row for row in rows if row.canonical_key == "林小雨")
    assert lin.status == "approved"
    assert lin.source == "voice_card"
    assert lin.data_json["english_name"] == "Lin"
    assert lin.data_json["sample_count"] == 1
    aliases = db.scalars(
        select(KnowledgeAlias.alias).where(KnowledgeAlias.knowledge_id == lin.id)
    ).all()
    assert aliases == ["小雨"]

    second = FakeChat(
        VoiceCardsOutput(cards=[_card("林小雨", "Even shorter."), _card("陈默")])
    )
    generate_voice_cards(
        db,
        project.id,
        chat=second,  # type: ignore[arg-type]
        model_name="mock-model",
    )
    rows_again = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "voice",
        )
    ).all()
    assert len(rows_again) == 2
    updated = next(row for row in rows_again if row.canonical_key == "林小雨")
    assert updated.data_json["speaking_style"] == "Even shorter."


def _required_roles(user: str) -> list[str]:
    """从渲染后的输入文本提取 [ROLES REQUIRED] 段，即当批请求的角色。"""
    block = user.split("[ROLES REQUIRED]\n", 1)[1]
    return [line[2:].strip() for line in block.splitlines() if line.startswith("- ")]


def test_generate_voice_cards_batches_large_cast(db: Session) -> None:
    project, document = _seed(db)
    names = [f"角色{index}" for index in range(1, 10)]
    for index, name in enumerate(names, start=1):
        _add_line(db, project, document, index, name, f"{name}：这是第{index}句。")
    db.commit()

    # 每批只返回当批请求的角色卡：若 render 输入把全量角色串进某一批，
    # seen_batches 与期望切分不符，用例即失败（原实现每批吐全量卡会假绿）
    seen_batches: list[list[str]] = []

    def cards_fn(user: str) -> list[VoiceCardDraft]:
        roles = _required_roles(user)
        seen_batches.append(roles)
        return [_card(name) for name in roles]

    fake = FakeChat(cards_fn=cards_fn)
    result = generate_voice_cards(
        db,
        project.id,
        chat=fake,  # type: ignore[arg-type]
        model_name="mock-model",
    )
    assert seen_batches == [names[:8], names[8:]]
    assert fake.stages == ["voice_cards", "voice_cards"]
    assert result.batch_count == 2
    assert result.card_count == 9


def test_generate_voice_cards_can_use_task_snapshot(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.translation.translation import voice_cards as voice_cards_module

    project, document = _seed(db)
    _add_line(db, project, document, 1, "林小雨", "林小雨：别走。")
    task = Task(
        task_type="translation",
        status="done",
        config_snapshot_json={
            "source_document_id": document.id,
            "base_url": "https://snapshot.example/v1",
            "api_key": "",
            "model_name": "snapshot-model",
        },
    )
    db.add(task)
    db.commit()
    fake = FakeChat(VoiceCardsOutput(cards=[_card("林小雨")]))
    seen: list[EndpointConfig] = []

    def _chat(config: EndpointConfig) -> FakeChat:
        seen.append(config)
        return fake

    monkeypatch.setattr(voice_cards_module, "TranslationChat", _chat)
    result = generate_voice_cards(db, project.id, task_id=task.id)
    assert result.model_name == "snapshot-model"
    assert result.config_source == "task_snapshot"
    assert seen[0].model_name == "snapshot-model"


def test_generation_failure_keeps_previous_cards(db: Session) -> None:
    project, document = _seed(db)
    _add_line(db, project, document, 1, "林小雨", "林小雨：别走。")
    old = KnowledgeItem(
        project_id=project.id,
        item_type="voice",
        canonical_key="林小雨",
        data_json={"speaking_style": "old but valid"},
        status="approved",
        source="voice_card",
    )
    db.add(old)
    db.commit()

    fake = FakeChat(
        error=TranslationLLMError("模型超时", True, "provider_error")
    )
    with pytest.raises(VoiceCardGenerationError) as caught:
        generate_voice_cards(
            db,
            project.id,
            chat=fake,  # type: ignore[arg-type]
            model_name="mock-model",
        )
    assert caught.value.retryable is True
    current = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "voice",
        )
    ).all()
    assert len(current) == 1
    assert current[0].id == old.id
    assert current[0].data_json["speaking_style"] == "old but valid"


def test_generation_write_failure_keeps_previous_cards(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, document = _seed(db)
    _add_line(db, project, document, 1, "林小雨", "林小雨：别走。")
    old = KnowledgeItem(
        project_id=project.id,
        item_type="voice",
        canonical_key="林小雨",
        data_json={"speaking_style": "old but valid"},
        status="approved",
        source="voice_card",
    )
    db.add(old)
    db.commit()

    def boom() -> None:
        raise SQLAlchemyError("simulated write failure")

    # 替换事务的 commit 抛错：验证 except 分支回滚后旧卡仍完整保留
    monkeypatch.setattr(db, "commit", boom)
    fake = FakeChat(VoiceCardsOutput(cards=[_card("林小雨")]))
    with pytest.raises(VoiceCardGenerationError) as caught:
        generate_voice_cards(
            db,
            project.id,
            chat=fake,  # type: ignore[arg-type]
            model_name="mock-model",
        )
    assert caught.value.code == "storage_error"
    rows = db.scalars(
        select(KnowledgeItem).where(
            KnowledgeItem.project_id == project.id,
            KnowledgeItem.item_type == "voice",
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].id == old.id
    assert rows[0].data_json["speaking_style"] == "old but valid"


def _voice_entry(
    item_id: str,
    speaker: str,
    aliases: list[str],
    style: str,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "item_type": "voice",
        "canonical_key": speaker,
        "aliases": aliases,
        "data": {
            "speaking_style": style,
            "emotional_range": {"anger": "Clipped commands."},
            "address_habits": "Uses given names only.",
            "language_taboos": ["Formal hedging"],
            "rewrite_examples": [],
        },
    }


def test_context_injects_only_window_speaker_voice_cards() -> None:
    knowledge = [
        _voice_entry("v1", "林小雨", ["小雨"], "Cold, clipped sentences."),
        _voice_entry("v2", "陈默", [], "Very formal and verbose."),
    ]
    result = build_context(
        [
            {
                "segment_id": "s1",
                "segment_no": 1,
                "segment_type": "dialogue",
                "speaker_name": "小雨",
                "source_text": "小雨（低声）：别走。",
            }
        ],
        None,
        knowledge,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        False,
        False,
    )
    assert "SPEAKER VOICE CARDS" in result.prompt_text
    assert "Cold, clipped sentences." in result.prompt_text
    assert "Very formal and verbose." not in result.prompt_text
    assert result.report["matched_voice_cards"] == ["林小雨"]
    assert result.report["matched_terms"] == []
    assert "FORCED TERMS" not in result.prompt_text
    assert "v1" in result.snapshot["knowledge_ids"]
    assert "v2" not in result.snapshot["knowledge_ids"]


def _window_segments() -> list[dict[str, Any]]:
    return [
        {
            "segment_id": "s1",
            "segment_no": 1,
            "segment_type": "dialogue",
            "speaker_name": "林小雨",
            "source_text": "林小雨（低声）：别走。",
        }
    ]


def test_voice_card_lean_keeps_only_speaking_style() -> None:
    knowledge = [_voice_entry("v1", "林小雨", ["小雨"], "Cold, clipped sentences.")]
    result = build_context(
        _window_segments(),
        None,
        knowledge,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        True,  # lean
        False,
    )
    assert "SPEAKER VOICE CARDS" in result.prompt_text
    assert "Cold, clipped sentences." in result.prompt_text
    # lean 只保留 speaking_style：情绪、称谓与改写示例都不应注入
    assert "Clipped commands." not in result.prompt_text
    assert "Uses given names only." not in result.prompt_text
    assert "Formal hedging" not in result.prompt_text
    assert result.report["matched_voice_cards"] == ["林小雨"]


def test_voice_card_skipped_in_draft_only_mode() -> None:
    knowledge = [_voice_entry("v1", "林小雨", ["小雨"], "Cold, clipped sentences.")]
    result = build_context(
        _window_segments(),
        None,
        knowledge,
        None,
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        DEFAULT_BUDGET,
        0,
        False,
        True,  # draft_only
    )
    assert "SPEAKER VOICE CARDS" not in result.prompt_text
    assert "Cold, clipped sentences." not in result.prompt_text
    assert result.report["matched_voice_cards"] == []


def _api_client(engine, monkeypatch: pytest.MonkeyPatch, fake: FakeChat) -> TestClient:
    from apps.translation.translation import voice_cards as voice_cards_module

    app = FastAPI()
    app.include_router(translation_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    monkeypatch.setattr(
        voice_cards_module,
        "_resolve_generation_endpoint",
        lambda *_args, **_kwargs: (
            EndpointConfig(
                base_url="https://example.test/v1",
                api_key="test",
                model_name="mock-model",
            ),
            "mock-model",
            "project_default",
        ),
    )
    monkeypatch.setattr(voice_cards_module, "TranslationChat", lambda _cfg: fake)
    return TestClient(app)


def test_voice_card_api_generate_and_list(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine, expire_on_commit=False) as db:
        project, document = _seed(db)
        _add_profile(db, project.id, "林小雨", aliases=["小雨"], translation="Lin")
        _add_line(db, project, document, 1, "小雨", "小雨（轻声）：你来了。")
        db.commit()
        project_id = project.id

    fake = FakeChat(VoiceCardsOutput(cards=[_card("林小雨", "Quiet, spare sentences.")]))
    client = _api_client(engine, monkeypatch, fake)
    response = client.post(f"/api/v1/projects/{project_id}/voice-cards/generate", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "status": "completed",
        "character_count": 1,
        "voice_card_count": 1,
        "batch_count": 1,
        "model": "mock-model",
        "config_source": "project_default",
    }

    listing = client.get(f"/api/v1/projects/{project_id}/voice-cards")
    assert listing.status_code == 200
    rows = listing.json()
    assert len(rows) == 1
    assert rows[0]["speaker"] == "林小雨"
    assert rows[0]["aliases"] == ["小雨"]
    assert rows[0]["data"]["speaking_style"] == "Quiet, spare sentences."
    assert rows[0]["item_type"] == "voice"


def test_voice_card_api_returns_retryable_error(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine, expire_on_commit=False) as db:
        project, document = _seed(db)
        _add_line(db, project, document, 1, "林小雨", "林小雨：别走。")
        db.commit()
        project_id = project.id

    fake = FakeChat(
        error=TranslationLLMError("上游暂时不可用", True, "provider_error")
    )
    client = _api_client(engine, monkeypatch, fake)
    response = client.post(f"/api/v1/projects/{project_id}/voice-cards/generate", json={})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["retryable"] is True
    assert detail["code"] == "provider_error"


def test_generate_rejected_while_translation_task_active(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine, expire_on_commit=False) as db:
        project, document = _seed(db)
        _add_line(db, project, document, 1, "林小雨", "林小雨：别走。")
        db.add(
            Task(
                task_type="translation",
                status="running",
                stage="preprocessing",
                config_snapshot_json={"source_document_id": document.id},
            )
        )
        db.commit()
        project_id = project.id

    fake = FakeChat(VoiceCardsOutput(cards=[_card("林小雨")]))
    client = _api_client(engine, monkeypatch, fake)
    response = client.post(f"/api/v1/projects/{project_id}/voice-cards/generate", json={})
    assert response.status_code == 409
    assert "翻译任务进行中" in response.json()["detail"]
    assert fake.stages == []


def test_task_creation_rejected_during_generation(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine, expire_on_commit=False) as db:
        project, _document = _seed(db)
        db.commit()
        project_id = project.id

    client = _api_client(engine, monkeypatch, FakeChat(VoiceCardsOutput(cards=[])))
    # 模拟耗时生成请求：在临界区内落生成中登记（与生成端点一致），
    # 锁必须释放后再发请求——TestClient 与请求同线程，持锁调用会自锁
    with translation_api._voice_generation_guard:
        translation_api._voice_generating_project_ids.add(project_id)
    try:
        response = client.post(f"/api/v1/projects/{project_id}/tasks", json={})
    finally:
        with translation_api._voice_generation_guard:
            translation_api._voice_generating_project_ids.discard(project_id)
    assert response.status_code == 409
    assert "声音卡正在生成" in response.json()["detail"]
    # 生成结束后恢复创建
    response = client.post(f"/api/v1/projects/{project_id}/tasks", json={})
    assert response.status_code == 200
    assert response.json()["status"] == "queued"

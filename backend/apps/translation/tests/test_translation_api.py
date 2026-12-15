"""P2.3h 翻译工作流 API 测试：项目/文档/结构/术语/任务/导出最小闭环。"""

from __future__ import annotations

import base64
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from apps.translation.api import translation as translation_api
from apps.translation.models.translation_knowledge import KnowledgeItem
from apps.translation.models.translation_output import TaskItem, Translation, WindowQuality
from apps.translation.models.translation_project import (
    SourceDocument,
    SourceSegment,
    TranslationProject,
)
from apps.translation.translation.exporter import build_docx
from apps.translation.translation.llm_adapter import TranslationChat, TranslationLLMError
from apps.translation.translation.term_lock import TermsLockOutput
from apps.translation.translation.translation import (
    CarryOverModel,
    DraftOutputModel,
    PolishOutputModel,
    TranslationEntryModel,
)
from core.config import settings
from core.database import Base, get_db, make_engine
from core.models.model_service import ModelService
from core.models.settings import ModelSettings
from core.models.task import Task
from core.services import secret_store
from core.tasks.worker import TaskWorker

SOURCE_TEXT = (
    "第1集\n"
    "1-1 咖啡馆\n"
    "人物：林小雨、陈默\n"
    "林小雨（轻声）：你好，陈默。\n"
    "△ 陈默推门而入。\n"
    "陈默：你来了。\n"
)


@pytest.fixture()
def engine(tmp_path: Path):
    eng = make_engine(f"sqlite:///{tmp_path / 'translation_api.db'}")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "dt_data"
    root.mkdir()
    monkeypatch.setattr(settings, "data_dir", root)
    return root


@pytest.fixture(autouse=True)
def model_settings(engine) -> None:
    with Session(engine) as db:
        db.add(
            ModelSettings(
                id=1,
                default_base_url="https://example.test/v1",
                default_model_name="fake-model",
            )
        )
        db.commit()


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(translation_api.router)

    def _override_db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def _create_project(client: TestClient, name: str = "测试剧集") -> dict:
    response = client.post(
        "/api/v1/projects",
        json={"name": name, "source_language": "zh-CN", "target_language": "en"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _upload_txt(client: TestClient, project_id: str, filename: str = "剧本.txt") -> dict:
    response = client.post(
        f"/api/v1/projects/{project_id}/documents/import",
        files={"file": (filename, SOURCE_TEXT.encode("utf-8"), "text/plain")},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _upload_docx(client: TestClient, project_id: str) -> dict:
    data = build_docx(SOURCE_TEXT.splitlines(), bold_first_line=False)
    response = client.post(
        f"/api/v1/projects/{project_id}/documents/import",
        files={
            "file": (
                "剧本.docx",
                data,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _segment_ids(session_factory) -> list[str]:
    # prompt 按窗口内序号呈现段（每窗从 1 起），fake 在单窗 prompt 里
    # 找 [N] 标记，序号与源文都取自当前窗口，跨窗重复不影响匹配
    with session_factory() as db:
        count = db.scalar(select(func.count()).select_from(SourceSegment)) or 0
        return [str(index + 1) for index in range(count)]


class ChatController:
    """替换 TranslationChat.chat：从提示词里认出窗口片段并返回假译文。"""

    def __init__(self, segment_ids: list[str]) -> None:
        self.segment_ids = list(segment_ids)
        self.mode = "ok"
        self.handler: Any = None

    def chat(self, messages, schema, **_kwargs):
        if self.handler is not None:
            return self.handler(messages, schema)
        if self.mode == "fail":
            raise TranslationLLMError("上下文超限", False, "context_length")
        if schema is TermsLockOutput:
            return TermsLockOutput(terms={})
        pairs = self._pairs(messages)
        entries = [
            TranslationEntryModel(segment_id=segment_id, target_text=_fake_target(source))
            for segment_id, source in pairs
        ]
        if schema is DraftOutputModel:
            return DraftOutputModel(
                window_id="WIN_FAKE",
                translations=entries,
                carry_over=CarryOverModel(ongoing_state="draft-carry"),
            )
        if schema is PolishOutputModel:
            return PolishOutputModel(
                window_id="WIN_FAKE",
                translations=entries,
                carry_over=CarryOverModel(ongoing_state="polish-carry"),
            )
        raise AssertionError(f"unexpected schema: {schema}")

    def _pairs(self, messages: list[dict]) -> list[tuple[str, str]]:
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


_DIALOGUE_RE = re.compile(r"^([^（(：:]+?)(?:（[^）]*）)?[:：]\s*(.*)$")
_FIXED_PREFIXES = ("△", "第", "1-1", "人物")


def _fake_target(source: str) -> str:
    stripped = source.strip()
    if stripped.startswith(_FIXED_PREFIXES):
        return source
    match = _DIALOGUE_RE.match(stripped) if stripped else None
    if match is not None:
        return f"Lin : {match.group(2)}"
    return source


def _install_chat(monkeypatch: pytest.MonkeyPatch, controller: ChatController) -> None:
    def fake_chat(self, messages, schema, **_kwargs):
        return controller.chat(messages, schema)

    monkeypatch.setattr(TranslationChat, "chat", fake_chat)


def _run_worker(session_factory) -> None:
    assert TaskWorker(session_factory).run_once() is True


def test_project_crud_import_parse_and_knowledge(client, engine, session_factory):
    project = _create_project(client)
    project_id = project["id"]
    assert project["active_source_document_id"] is None
    assert project["storage_path"] is None

    listing = client.get("/api/v1/projects")
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [project_id]

    fetched = client.get(f"/api/v1/projects/{project_id}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "测试剧集"

    patched = client.patch(f"/api/v1/projects/{project_id}", json={"name": "改名后的剧集"})
    assert patched.status_code == 200
    assert patched.json()["name"] == "改名后的剧集"

    # TXT 导入：同步解析并返回解析报告
    document = _upload_txt(client, project_id)
    assert document["version"] == 1
    assert document["format"] == "txt"
    assert document["parse_report"]["coverage_ok"] is True
    assert document["parse_report"]["dialogue_count"] == 2
    project_after = client.get(f"/api/v1/projects/{project_id}").json()
    assert project_after["active_source_document_id"] == document["id"]
    assert project_after["storage_path"] is not None
    assert Path(project_after["storage_path"]).is_dir()
    assert (Path(project_after["storage_path"]) / "sources").is_dir()

    # DOCX 导入：版本递增，active 指针切到新版本
    docx_document = _upload_docx(client, project_id)
    assert docx_document["version"] == 2
    assert docx_document["format"] == "docx"
    documents = client.get(f"/api/v1/projects/{project_id}/documents").json()
    assert [(row["version"], row["format"]) for row in documents] == [
        (2, "docx"),
        (1, "txt"),
    ]
    active_doc = client.get(f"/api/v1/projects/{project_id}").json()["active_source_document_id"]
    assert active_doc == docx_document["id"]

    report = client.get(f"/api/v1/projects/{project_id}/parse-report").json()
    assert report["coverage_ok"] is True
    assert report["chapter_count"] == 1
    assert report["scene_count"] == 1

    chapters = client.get(f"/api/v1/projects/{project_id}/chapters").json()
    scenes = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    segments = client.get(f"/api/v1/projects/{project_id}/segments").json()
    assert len(chapters) == 1
    assert chapters[0]["chapter_no"] == 1
    assert len(scenes) == 1
    assert scenes[0]["chapter_id"] == chapters[0]["id"]
    assert len(segments) == 6
    assert segments[0]["segment_type"] == "heading"
    assert {"source_hash"} & set(segments[0]) == set()

    # 重新解析 active 文档：同步返回报告，不产生任务
    parsed = client.post(f"/api/v1/projects/{project_id}/parse")
    assert parsed.status_code == 200
    assert parsed.json()["task_id"] is None
    assert parsed.json()["parse_report"]["coverage_ok"] is True

    # 术语库：角色 + 术语，含别名与前端读取的 data_json
    character = client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={
            "item_type": "character",
            "canonical_key": "林小雨",
            "translation": "Lin",
            "aliases": ["小雨"],
        },
    )
    assert character.status_code == 200
    character_body = character.json()
    assert character_body["data"]["translation"] == "Lin"
    assert character_body["data_json"] == '{"translation": "Lin"}'
    assert character_body["aliases"] == ["小雨"]
    assert character_body["status"] == "approved"

    term = client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={
            "item_type": "term",
            "canonical_key": "咖啡馆",
            "translation": "Cafe",
            "status": "approved",
            "data": {"term_kind": "place", "enforcement": "exact"},
        },
    )
    assert term.status_code == 200
    term_body = term.json()
    assert term_body["data"]["translation"] == "Cafe"
    assert term_body["data"]["term_kind"] == "place"

    rule = client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={"item_type": "rule", "canonical_key": "禁止剧透"},
    )
    assert rule.status_code == 200

    knowledge = client.get(f"/api/v1/projects/{project_id}/knowledge").json()
    by_key = {row["canonical_key"]: row for row in knowledge}
    # 两个源文档版本都保留各自的片段；出现次数按项目统计，因此是 2
    assert by_key["林小雨"]["occurrence_count"] == 2
    assert by_key["林小雨"]["aliases"] == ["小雨"]
    assert by_key["咖啡馆"]["effective_policy"] == "exact"

    overview = client.get("/api/v1/knowledge/overview").json()
    assert len(overview["items"]) == 1
    assert overview["items"][0]["project_id"] == project_id
    assert overview["items"][0]["characters"] == 1
    assert overview["items"][0]["terms"] == 1
    assert overview["items"][0]["rules"] == 1
    assert overview["items"][0]["storylines"] == 0
    assert overview["items"][0]["filename"] == "剧本.docx"

    # PATCH 与 PUT 共用同一更新实现；data 按字段合并，版本递增
    patched_term = client.patch(
        f"/api/v1/projects/{project_id}/knowledge/{term_body['id']}",
        json={"data": {"translation": "The Cafe"}, "status": "approved"},
    )
    assert patched_term.status_code == 200
    assert patched_term.json()["data"]["translation"] == "The Cafe"
    assert patched_term.json()["data"]["term_kind"] == "place"
    assert patched_term.json()["version"] == 2

    put_character = client.put(
        f"/api/v1/projects/{project_id}/knowledge/{character_body['id']}",
        json={"data": {"role_weight": "minor"}, "aliases": ["小雨", "小Lin"]},
    )
    assert put_character.status_code == 200
    assert put_character.json()["data"]["translation"] == "Lin"
    assert put_character.json()["version"] == 2
    assert set(put_character.json()["aliases"]) == {"小雨", "小Lin"}

    deleted = client.delete(f"/api/v1/projects/{project_id}/knowledge/{rule.json()['id']}")
    assert deleted.status_code == 204
    knowledge_after = client.get(f"/api/v1/projects/{project_id}/knowledge").json()
    assert {row["canonical_key"] for row in knowledge_after} == {
        "林小雨",
        "咖啡馆",
    }

    missing = client.patch(
        f"/api/v1/projects/{project_id}/knowledge/not-exist",
        json={"data": {"translation": "x"}},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "知识条目不存在"

    # 不支持的格式与非法文件名
    bad = client.post(
        f"/api/v1/projects/{project_id}/documents/import",
        files={"file": ("a.pdf", b"%PDF", "application/pdf")},
    )
    assert bad.status_code == 400
    assert "不支持的格式：pdf" in bad.json()["detail"]

    # 数据库落盘校验
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(SourceDocument)) == 2
        # TXT 与 DOCX 两个版本各保留 6 段；active 指针只影响结构只读接口
        assert db.scalar(select(func.count()).select_from(SourceSegment)) == 12
        assert db.scalar(select(func.count()).select_from(KnowledgeItem)) == 2

    # 知识库清空入口（前端总览页使用）
    cleared = client.delete(f"/api/v1/projects/{project_id}/knowledge")
    assert cleared.status_code == 204
    assert client.get(f"/api/v1/projects/{project_id}/knowledge").json() == []
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(KnowledgeItem)) == 0


def test_knowledge_overview_counts_storylines(client):
    project = _create_project(client)
    project_id = project["id"]
    created = client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={
            "item_type": "storyline",
            "canonical_key": "第1集",
            "data": {"chapter_no": 1, "summary": "本章摘要"},
        },
    )
    assert created.status_code == 200

    overview = client.get("/api/v1/knowledge/overview").json()
    assert len(overview["items"]) == 1
    assert overview["items"][0]["project_id"] == project_id
    # 剧情卡计数来自 knowledge_items 而非硬编码 0
    assert overview["items"][0]["storylines"] == 1
    assert overview["items"][0]["characters"] == 0
    assert overview["items"][0]["terms"] == 0
    assert overview["items"][0]["rules"] == 0


def test_delete_knowledge_marks_affected_translations_stale(
    client, engine, session_factory
):
    project = _create_project(client)
    project_id = project["id"]
    _upload_txt(client, project_id)
    created = client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={
            "item_type": "storyline",
            "canonical_key": "第1集",
            "data": {"chapter_no": 1, "summary": "本章摘要"},
        },
    )
    assert created.status_code == 200
    knowledge_id = created.json()["id"]

    with session_factory() as db:
        segment = db.scalar(
            select(SourceSegment).where(SourceSegment.project_id == project_id)
        )
        # 模拟窗口译文引用该剧情卡：快照含其 knowledge id
        db.add(
            Translation(
                segment_id=segment.id,
                version=1,
                stage="draft",
                target_text="Translated.",
                review_status="unreviewed",
                freshness_status="current",
                source_hash=segment.source_hash,
                context_snapshot_json=f'{{"knowledge_ids":["{knowledge_id}"]}}',
            )
        )
        db.commit()

    deleted = client.delete(f"/api/v1/projects/{project_id}/knowledge/{knowledge_id}")
    assert deleted.status_code == 204
    with session_factory() as db:
        statuses = db.scalars(select(Translation.freshness_status)).all()
        assert statuses == ["stale"]


def test_translation_task_end_to_end_export_and_archive(
    client, engine, session_factory, monkeypatch
):
    project = _create_project(client)
    project_id = project["id"]
    _upload_txt(client, project_id)
    client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={
            "item_type": "character",
            "canonical_key": "林小雨",
            "translation": "Lin",
        },
    )

    created = client.post(f"/api/v1/projects/{project_id}/tasks", json={})
    assert created.status_code == 200, created.text
    task = created.json()
    assert task["task_type"] == "translation"
    assert task["status"] == "queued"
    assert task["project_id"] == project_id
    assert task["project_name"] == "测试剧集"
    assert task["config_snapshot"]["source_document_id"]
    assert task["config_snapshot"]["model"] == "fake-model"
    assert task["model"] == "fake-model"
    assert task["progress_detail_json"] == {}

    # 同项目已有进行中任务：409
    conflict = client.post(f"/api/v1/projects/{project_id}/tasks", json={})
    assert conflict.status_code == 409
    assert "已有任务在执行或暂停中" in conflict.json()["detail"]

    # 缺省 source_document_id 时取 active 文档；active 为空则 404
    empty_project = _create_project(client, name="空项目")
    no_doc = client.post(f"/api/v1/projects/{empty_project['id']}/tasks", json={})
    assert no_doc.status_code == 404
    assert no_doc.json()["detail"] == "尚未解析原文"

    controller = ChatController(_segment_ids(session_factory))
    _install_chat(monkeypatch, controller)
    _run_worker(session_factory)

    tasks = client.get("/api/v1/tasks").json()
    assert len(tasks) == 1
    finished = client.get(f"/api/v1/tasks/{task['id']}").json()
    assert finished["status"] == "completed"
    assert finished["stage"] == "done"
    assert finished["progress_detail_json"]["phase"] == "polish"
    assert finished["progress_detail_json"]["done"] == 1
    assert finished["progress_percent"] == 100
    assert finished["error_message"] is None
    assert finished["archived"] is False

    with session_factory() as db:
        polished = list(db.scalars(select(Translation).where(Translation.stage == "polished")))
        segments = db.scalar(select(func.count()).select_from(SourceSegment))
        assert len(polished) == segments
        task_row = db.get(Task, int(task["id"]))
        assert task_row is not None
        assert (task_row.status, task_row.stage) == ("done", "done")

    # 导出三种格式：返回 exporter.export_project 的原始 JSON 结构
    markdown = client.get(
        f"/api/v1/projects/{project_id}/export",
        params={"fmt": "md", "bilingual": "false"},
    )
    assert markdown.status_code == 200
    markdown_body = markdown.json()
    assert markdown_body["format"] == "md"
    assert markdown_body["filename"].endswith("-english.md")
    assert markdown_body["content"]
    assert markdown_body["content_base64"] is None
    assert markdown_body["report"]["segments"] == 6

    plain = client.get(
        f"/api/v1/projects/{project_id}/export",
        params={"fmt": "txt", "bilingual": "true"},
    )
    assert plain.status_code == 200
    assert plain.json()["format"] == "txt"
    assert plain.json()["content"]

    docx = client.get(
        f"/api/v1/projects/{project_id}/export",
        params={"fmt": "docx"},
    )
    assert docx.status_code == 200
    docx_body = docx.json()
    assert docx_body["format"] == "docx"
    assert docx_body["content"] is None
    assert len(base64.b64decode(docx_body["content_base64"])) > 0

    # 完成任务不能取消
    cancel_done = client.post(f"/api/v1/tasks/{task['id']}/cancel")
    assert cancel_done.status_code == 409

    archived = client.post(f"/api/v1/tasks/{task['id']}/archive")
    assert archived.status_code == 200
    assert archived.json() == {"ok": True}
    assert client.get("/api/v1/tasks").json() == []
    history = client.get("/api/v1/tasks", params={"archived": "true"}).json()
    assert [row["id"] for row in history] == [task["id"]]


def test_retry_and_cancel_semantics(client, engine, session_factory, monkeypatch):
    project = _create_project(client)
    project_id = project["id"]
    _upload_txt(client, project_id)
    controller = ChatController(_segment_ids(session_factory))
    _install_chat(monkeypatch, controller)

    task = client.post(f"/api/v1/projects/{project_id}/tasks", json={}).json()
    # pending 状态不允许重试
    early_retry = client.post(f"/api/v1/tasks/{task['id']}/retry")
    assert early_retry.status_code == 409

    # 模型返回不可恢复错误：任务与窗口失败
    controller.mode = "fail"
    _run_worker(session_factory)
    failed = client.get(f"/api/v1/tasks/{task['id']}").json()
    assert failed["status"] == "failed"
    assert failed["error_message"]
    with session_factory() as db:
        items = list(db.scalars(select(TaskItem).where(TaskItem.task_id == int(task["id"]))))
        assert items
        assert {item.status for item in items} == {"failed"}

    # 重试：失败窗口回 pending，任务回 pending；随后可正常跑完
    retried = client.post(f"/api/v1/tasks/{task['id']}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "queued"
    with session_factory() as db:
        items = list(db.scalars(select(TaskItem).where(TaskItem.task_id == int(task["id"]))))
        assert {item.status for item in items} == {"pending"}
        assert all(item.error_code is None for item in items)

    controller.mode = "ok"
    _run_worker(session_factory)
    assert client.get(f"/api/v1/tasks/{task['id']}").json()["status"] == "completed"

    # 取消：pending 任务可取消，driver 窗口边界自停；取消后可重试
    second = client.post(f"/api/v1/projects/{project_id}/tasks", json={}).json()
    canceled = client.post(f"/api/v1/tasks/{second['id']}/cancel")
    assert canceled.status_code == 200
    assert canceled.json()["stage_label"] == "已取消"
    assert client.get(f"/api/v1/tasks/{second['id']}").json()["status"] == ("cancelled")
    with session_factory() as db:
        row = db.get(Task, int(second["id"]))
        assert row is not None
        assert (row.status, row.stage) == ("canceled", "canceled")

    retry_canceled = client.post(f"/api/v1/tasks/{second['id']}/retry")
    assert retry_canceled.status_code == 200
    assert retry_canceled.json()["status"] == "queued"

    # 运行中任务取消后 Worker 不再推进
    third = client.post(f"/api/v1/projects/{project_id}/tasks", json={})
    assert third.status_code == 409  # 上一条已回 pending，仍属进行中


def test_delete_project_cascade(client, engine, session_factory):
    project = _create_project(client, name="待删除项目")
    project_id = project["id"]
    _upload_txt(client, project_id)
    client.post(
        f"/api/v1/projects/{project_id}/knowledge",
        json={"item_type": "term", "canonical_key": "术语", "translation": "Term"},
    )
    task = client.post(f"/api/v1/projects/{project_id}/tasks", json={}).json()

    # 进行中任务受保护：删除项目必须先清掉任务
    blocked = client.delete(f"/api/v1/projects/{project_id}")
    assert blocked.status_code == 409
    canceled = client.post(f"/api/v1/tasks/{task['id']}/cancel")
    assert canceled.status_code == 200

    deleted = client.delete(f"/api/v1/projects/{project_id}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/projects/{project_id}").status_code == 404

    with session_factory() as db:
        assert db.get(TranslationProject, project_id) is None
        assert db.get(Task, int(task["id"])) is None
        assert db.scalar(select(func.count()).select_from(SourceDocument)) == 0
        assert db.scalar(select(func.count()).select_from(SourceSegment)) == 0
        assert db.scalar(select(func.count()).select_from(KnowledgeItem)) == 0
        assert db.scalar(select(func.count()).select_from(TaskItem)) == 0
        assert db.scalar(select(func.count()).select_from(Translation)) == 0

    second_delete = client.delete(f"/api/v1/projects/{project_id}")
    assert second_delete.status_code == 404


def test_p35_start_project_tasks_latest_export_archive_delete(
    client, engine, session_factory, monkeypatch
):
    project = _create_project(client, name="P3.5 闭环")
    project_id = project["id"]
    _upload_txt(client, project_id)

    with session_factory() as db:
        first_segment = db.scalars(
            select(SourceSegment)
            .where(SourceSegment.project_id == project_id)
            .order_by(SourceSegment.segment_no)
        ).first()
        assert first_segment is not None
        first_segment_id = first_segment.id
        db.add(
            Translation(
                segment_id=first_segment_id,
                version=1,
                stage="draft",
                target_text="草稿译文",
                review_status="unreviewed",
                freshness_status="current",
                model_name="fake-model",
            )
        )
        db.commit()

    # 最新译文：没有 polished 时回退 draft
    draft_items = client.get(f"/api/v1/projects/{project_id}/translations/latest").json()
    assert [item["segment_id"] for item in draft_items["items"]] == [first_segment_id]
    assert draft_items["items"][0]["target_text"] == "草稿译文"

    started = client.post(f"/api/v1/projects/{project_id}/translation/start", json={})
    assert started.status_code == 200, started.text
    started_body = started.json()
    task_id = started_body["task_id"]
    assert started_body["windows"] == 1

    # 启动入口与既有创建入口共享冲突语义
    conflict = client.post(f"/api/v1/projects/{project_id}/translation/start", json={})
    assert conflict.status_code == 409

    tasks = client.get(f"/api/v1/projects/{project_id}/tasks").json()
    assert [row["id"] for row in tasks] == [task_id]
    assert tasks[0]["project_id"] == project_id
    assert tasks[0]["status"] == "queued"
    assert tasks[0]["started_at"] is None

    # started_at 兜底：运行中任务返回 created_at
    with session_factory() as db:
        row = db.get(Task, int(task_id))
        assert row is not None
        row.status = "running"
        db.commit()
    running = client.get(f"/api/v1/tasks/{task_id}").json()
    assert running["started_at"] is not None
    with session_factory() as db:
        row = db.get(Task, int(task_id))
        assert row is not None
        row.status = "pending"
        db.commit()

    controller = ChatController(_segment_ids(session_factory))
    _install_chat(monkeypatch, controller)
    _run_worker(session_factory)

    finished = client.get(f"/api/v1/tasks/{task_id}").json()
    assert finished["status"] == "completed"
    assert finished["started_at"] is None

    # 最新译文：polished 优先于版本号更高的 draft
    with session_factory() as db:
        polished = db.scalars(
            select(Translation)
            .where(
                Translation.segment_id == first_segment_id,
                Translation.stage == "polished",
            )
            .order_by(Translation.version.desc())
        ).first()
        assert polished is not None
        polished_version = int(polished.version)
        polished_text = polished.target_text
        db.add(
            Translation(
                segment_id=first_segment_id,
                version=polished_version + 1,
                stage="draft",
                target_text="新草稿",
                review_status="unreviewed",
                freshness_status="current",
                model_name="fake-model",
            )
        )
        db.commit()
    latest = client.get(f"/api/v1/projects/{project_id}/translations/latest").json()
    by_segment = {item["segment_id"]: item for item in latest["items"]}
    assert len(by_segment) == 6
    assert by_segment[first_segment_id]["version"] == polished_version
    assert by_segment[first_segment_id]["target_text"] == polished_text
    assert by_segment[first_segment_id]["model_name"] == "fake-model"

    # POST 导出：常规与交付版参数透传
    regular = client.post(
        f"/api/v1/projects/{project_id}/export",
        json={"format": "md", "bilingual": False},
    )
    assert regular.status_code == 200, regular.text
    regular_body = regular.json()
    assert regular_body["format"] == "md"
    assert regular_body["filename"].endswith("-english.md")
    assert regular_body["content"]

    delivery = client.post(
        f"/api/v1/projects/{project_id}/export",
        json={
            "format": "txt",
            "bilingual": True,
            "delivery": True,
            "title_en": "Smoke Title",
            "doc_title": "交付标题",
        },
    )
    assert delivery.status_code == 200, delivery.text
    delivery_body = delivery.json()
    assert delivery_body["format"] == "txt"
    assert "Smoke Title" in delivery_body["content"]
    assert "交付标题" in delivery_body["content"]

    # 归档布尔：支持取消归档
    archived = client.post(f"/api/v1/tasks/{task_id}/archive", json={"archived": True})
    assert archived.status_code == 200
    assert archived.json() == {"ok": True}
    assert client.get("/api/v1/tasks").json() == []
    history = client.get("/api/v1/tasks", params={"archived": "true"}).json()
    assert [row["id"] for row in history] == [task_id]

    unarchived = client.post(f"/api/v1/tasks/{task_id}/archive", json={"archived": False})
    assert unarchived.status_code == 200
    assert [row["id"] for row in client.get("/api/v1/tasks").json()] == [task_id]

    # DELETE 任务：硬删除任务与窗口项，保留已生成译文
    deleted = client.delete(f"/api/v1/tasks/{task_id}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/tasks/{task_id}").status_code == 404
    with session_factory() as db:
        assert db.get(Task, int(task_id)) is None
        assert db.scalar(select(func.count()).select_from(TaskItem)) == 0
        assert db.scalar(select(func.count()).select_from(WindowQuality)) == 0
        assert db.scalar(select(func.count()).select_from(Translation)) > 0

    # 章节子集启动：只接受所选章节；无效章节在落任务前拒绝
    chapters = client.get(f"/api/v1/projects/{project_id}/chapters").json()
    assert chapters
    bad_subset = client.post(
        f"/api/v1/projects/{project_id}/translation/start",
        json={"chapter_ids": ["not-a-chapter"]},
    )
    assert bad_subset.status_code == 400
    subset_started = client.post(
        f"/api/v1/projects/{project_id}/translation/start",
        json={"chapter_ids": [chapters[0]["id"]]},
    )
    assert subset_started.status_code == 200, subset_started.text
    assert subset_started.json()["windows"] == 1
    subset_task_id = subset_started.json()["task_id"]
    # 排队中任务受删除保护：先取消再删
    assert client.delete(f"/api/v1/tasks/{subset_task_id}").status_code == 409
    assert client.post(f"/api/v1/tasks/{subset_task_id}/cancel").status_code == 200
    assert client.delete(f"/api/v1/tasks/{subset_task_id}").status_code == 204


def test_settings_providers_readonly_dto(client, engine, session_factory):
    # 设置页默认槽位兜底：有 Key 即视为可用
    secret_store.set_secret("settings/default", "sk-default")
    rows = client.get("/api/v1/settings/providers").json()
    assert len(rows) == 1
    fallback = rows[0]
    assert fallback["id"] == "default"
    assert fallback["display_name"] == "fake-model"
    assert fallback["base_url"] == "https://example.test/v1"
    assert fallback["has_api_key"] is True
    assert fallback["has_credential"] is True
    assert fallback["is_default"] is True
    assert fallback["is_verified"] is True

    # 服务库行优先于默认槽位，并带出验证状态与错误
    with Session(engine) as db:
        service = ModelService(
            base_url="https://service.test/v1",
            model_name="service-model",
            is_default=True,
            is_verified=False,
            last_test_error="连接超时",
        )
        db.add(service)
        db.commit()
        service_id = service.id
    secret_store.set_secret(f"service/{service_id}", "sk-service")

    rows = client.get("/api/v1/settings/providers").json()
    assert [row["id"] for row in rows] == [str(service_id)]
    service_row = rows[0]
    assert service_row["display_name"] == "service-model"
    assert service_row["has_api_key"] is True
    assert service_row["is_verified"] is False
    assert service_row["last_test_error"] == "连接超时"

    # 写接口延后：PATCH 不实现
    patched = client.patch(
        "/api/v1/settings/providers", json={"is_default": True}
    )
    assert patched.status_code == 405

"""翻译任务驱动：Draft/Polish 流水线的同步单线程移植（参照 worker.rs）。

与参照的刻意差异：
- 参照按窗口并发（MT_WINDOW_CONCURRENCY，默认 3）；本项目单机单 Worker
  串行执行，窗口逐个跑，避免并发模型调用触发限流。因此不移植 claim_*_batch
  的批量领取，改为每个阶段领取一个最小 window_id 的待办。
- QA 窗口与质量门禁延后：Polish 成功后直接结算任务，不创建 qa item，
  也不写 qa/parallel 进度字段。
- 任务 id 是自增整数、翻译项目 id 是 UUID，二者不共用列；项目归属通过
  config_snapshot_json.source_document_id 反查源文档得到。

进度明细写在 tasks.progress_detail_json，子键与参照 progress_json 对齐：
phase/draft_carry/draft_done/carry_over/done/total/terms_locked（前端任务页
按这些字段读取翻译进度）。每个窗口处理完立即 commit，进程重启后从最后
落库处续跑。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from apps.translation.models.translation_output import TaskItem, Translation
from apps.translation.models.translation_project import SourceDocument, SourceSegment
from apps.translation.translation.context_cache import get_project_knowledge
from apps.translation.translation.llm_adapter import TranslationChat, TranslationLLMError
from apps.translation.translation.prep import run_prep
from apps.translation.translation.term_lock import (
    has_pending_untranslated_terms,
    lock_untranslated_terms,
)
from apps.translation.translation.term_match import (
    canonicalize_exact_terms,
    is_address_form,
    normalize,
)
from apps.translation.translation.token_budget import estimate_tokens
from apps.translation.translation.translation import (
    TranslationEntryModel,
    draft_prompt_block,
    localize_screenplay_marks,
    translate_window_draft,
    translate_window_polish,
    validate_window,
)
from apps.translation.translation.translation_batch import (
    _segment_dict,
    apply_known_honorifics,
    apply_source_honorifics,
    expand_translation_task,
    honorific_family_map,
    persist_stage,
    speaker_map_for_project,
    window_forced_terms,
    window_material_internal,
)
from core.llm.errors import ConfigurationError
from core.llm.resolve import resolve_defaults
from core.models.task import Task
from core.tasks.snapshot import endpoint_from_snapshot

logger = logging.getLogger(__name__)

# 参照 mark_failed：可重排错误最多领取 3 次（attempts 在领取时自增）。
_MAX_ITEM_ATTEMPTS = 3
# 与 Worker 拆解任务的 0-40 / 40-85 / 85-100 三段进度保持一致。
_PROGRESS_PREPROCESS_END = 40
_PROGRESS_ANALYZE_END = 85
_PROGRESS_RENDERING_END = 99

# polish 调用方显式传入 carry；未传时按参照从进度明细推导。
_USE_PROGRESS = object()


class _TaskCanceled(Exception):
    """任务已不在 running（取消/暂停/被其他流程接管）：立刻停止驱动。"""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _error_result(message: str, code: str, retryable: bool) -> dict[str, Any]:
    return {"error": message, "error_code": code, "retryable": retryable}


def restore_segment_uuids(
    seg_dicts: list[dict[str, Any]], entries: list[TranslationEntryModel]
) -> None:
    """校验通过后把窗口内序号映射回源段 uuid，供落库与术语规范化使用。"""
    uuid_by_seq = {
        seg.get("segment_id"): seg.get("segment_uuid")
        for seg in seg_dicts
        if isinstance(seg.get("segment_id"), str)
        and isinstance(seg.get("segment_uuid"), str)
    }
    for entry in entries:
        if entry.segment_id in uuid_by_seq:
            entry.segment_id = uuid_by_seq[entry.segment_id]


def _text(segment: dict[str, Any], key: str) -> str:
    value = segment.get(key)
    return value if isinstance(value, str) else ""


def _task_status(db: Session, task_id: int) -> str | None:
    return db.execute(select(Task.status).where(Task.id == task_id)).scalar_one_or_none()


def _check_running(db: Session, task_id: int) -> None:
    if _task_status(db, task_id) != "running":
        raise _TaskCanceled


def _progress_of(db: Session, task_id: int) -> dict[str, Any]:
    value = db.execute(
        select(Task.progress_detail_json).where(Task.id == task_id)
    ).scalar_one_or_none()
    return dict(value) if isinstance(value, dict) else {}


def _write_progress(db: Session, task_id: int, progress: dict[str, Any]) -> None:
    # 取消后不再写明细，避免已取消任务看起来仍在推进
    db.execute(
        update(Task)
        .where(Task.id == task_id, Task.status != "canceled")
        .values(progress_detail_json=progress, updated_at=func.now())
    )
    db.commit()


def _task_context(db: Session, task_id: int) -> tuple[str, str]:
    """返回翻译项目 id 与源文档 id：任务行不保存翻译项目 UUID。"""
    snapshot = db.execute(
        select(Task.config_snapshot_json).where(Task.id == task_id)
    ).scalar_one_or_none()
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    document_id = snapshot.get("source_document_id")
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError("任务缺少 source_document_id，无法展开翻译窗口")
    document = db.get(SourceDocument, document_id)
    if document is None:
        raise ValueError("关联源文档不存在，无法执行翻译任务")
    return document.project_id, document_id


def recover_running_items(db: Session, task_id: int) -> int:
    """回收本任务遗留的 running 窗口（参照 recover_all_running）。

    单机单 Worker 下，任务开始时仍为 running 的 item 只可能来自上次进程
    崩溃/被终止；重置为 pending 后从最后落库处续跑，已落库阶段会重新生成
    新版本而不是跳过。
    """
    # stubs 把 Update.execute 推断为 Result；运行时是带 rowcount 的 CursorResult
    result = cast(
        CursorResult[Any],
        db.execute(
            update(TaskItem)
            .where(TaskItem.task_id == task_id, TaskItem.status == "running")
            .values(status="pending", finished_at=None)
        ),
    )
    db.commit()
    return result.rowcount or 0


def _claim_next_item(db: Session, task_id: int, phase: str) -> TaskItem | None:
    """领取当前阶段最小 window_id 的待办；attempts 在领取时自增。"""
    item = db.execute(
        select(TaskItem)
        .where(
            TaskItem.task_id == task_id,
            TaskItem.phase == phase,
            TaskItem.status.in_(("pending", "retrying")),
        )
        .order_by(TaskItem.window_id.asc())
        .limit(1)
    ).scalar_one_or_none()
    if item is None:
        return None
    item.status = "running"
    item.started_at = _utcnow()
    item.attempts = int(item.attempts or 0) + 1
    db.commit()
    return item


def _mark_failed(
    db: Session, task_id: int, item_id: str, code: str, retryable: bool
) -> None:
    """可重排错误回到 retrying；超过上限或不可恢复错误直接 failed。"""
    item = db.get(TaskItem, item_id)
    if item is None:
        return
    permanent = (not retryable) or int(item.attempts or 0) >= _MAX_ITEM_ATTEMPTS
    item.error_code = code[:50]
    item.finished_at = _utcnow()
    item.status = "failed" if permanent else "retrying"
    db.commit()
    if permanent:
        progress = _progress_of(db, task_id)
        progress["failed"] = int(progress.get("failed") or 0) + 1
        _write_progress(db, task_id, progress)


def _apply_draft_carry(db: Session, task_id: int, result: dict[str, Any]) -> None:
    """Draft 成功后顺序写入 draft carry（同步串行，无并发写竞争）。"""
    progress = _progress_of(db, task_id)
    carry_map = progress.get("draft_carry")
    carry_map = dict(carry_map) if isinstance(carry_map, dict) else {}
    window_id = result.get("window_id")
    if isinstance(window_id, str):
        carry_map[window_id] = result.get("draft_carry")
    progress["draft_carry"] = carry_map
    progress["draft_done"] = len(carry_map)
    progress["phase"] = "draft"
    _write_progress(db, task_id, progress)


def _apply_polish_progress(db: Session, task_id: int, result: dict[str, Any]) -> None:
    """Polish 单窗完成后顺序写任务进度（done 按成功项计数，重启自动校准）。"""
    progress = _progress_of(db, task_id)
    progress["carry_over"] = result.get("polish_carry")
    done = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(TaskItem.task_id == task_id, TaskItem.status == "succeeded")
    ) or 0
    progress["done"] = int(done)
    total = progress.get("total")
    if not isinstance(total, int) or total <= 0:
        total = db.scalar(
            select(func.count())
            .select_from(TaskItem)
            .where(TaskItem.task_id == task_id)
        ) or 0
    progress["total"] = int(total)
    progress["phase"] = "polish"
    _write_progress(db, task_id, progress)


def _run_item(
    db: Session,
    task_id: int,
    item: TaskItem,
    chat: TranslationChat,
    model: str,
    carry_over: Any = _USE_PROGRESS,
) -> dict[str, Any]:
    """执行单个窗口；LLM 错误保留 retryable 语义，其他异常按参照 worker_error 重排。"""
    try:
        if item.phase == "draft":
            return process_window_draft_item(db, task_id, item.id, chat, model)
        return process_window_polish_item(
            db, task_id, item.id, chat, model, carry_over=carry_over
        )
    except ConfigurationError:
        # 模型未配置不是窗口级瞬时错误：交给任务层给出设置页提示
        raise
    except TranslationLLMError as exc:
        return _error_result(str(exc), exc.code, exc.retryable)
    except Exception as exc:
        logger.exception("翻译任务 %s 窗口 %s 执行异常", task_id, item.window_id)
        return _error_result(f"窗口执行异常：{exc}", "worker_error", True)


def _interpolate(start: int, end: int, done: int, total: int) -> int:
    if total <= 0:
        return end
    return start + int((end - start) * min(done, total) / total)


def _run_draft_loop(
    db: Session,
    task_id: int,
    chat: TranslationChat,
    model: str,
    update_stage: Callable[[str, int | None], None],
) -> None:
    draft_total = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(TaskItem.task_id == task_id, TaskItem.phase == "draft")
    ) or 0
    while True:
        _check_running(db, task_id)
        item = _claim_next_item(db, task_id, "draft")
        if item is None:
            return
        result = _run_item(db, task_id, item, chat, model)
        if "error" in result:
            _mark_failed(
                db,
                task_id,
                item.id,
                str(result.get("error_code") or "worker_error"),
                bool(result.get("retryable", True)),
            )
        else:
            _apply_draft_carry(db, task_id, result)
        progress = _progress_of(db, task_id)
        done = int(progress.get("draft_done") or 0)
        update_stage(
            "analyzing",
            _interpolate(_PROGRESS_PREPROCESS_END, _PROGRESS_ANALYZE_END, done, draft_total),
        )


def _ensure_terms_gate(
    db: Session,
    task_id: int,
    project_id: str,
    source_document_id: str,
    chat: TranslationChat,
    model: str,
) -> None:
    """术语门控：无待定术语立即放行；有待定术语等全量 Draft 后锁定。"""
    progress = _progress_of(db, task_id)
    if "terms_locked" in progress:
        return
    if not has_pending_untranslated_terms(db, project_id):
        progress["terms_locked"] = {"locked": 0, "pipeline": True}
        _write_progress(db, task_id, progress)
        return
    draft_left = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(
            TaskItem.task_id == task_id,
            TaskItem.phase == "draft",
            TaskItem.status.in_(("pending", "running", "retrying")),
        )
    ) or 0
    if draft_left > 0:
        return
    locked = lock_untranslated_terms(db, project_id, source_document_id, chat, model)
    # lock 内部 commit 后重新读取，避免覆盖其它并发写入
    progress = _progress_of(db, task_id)
    progress["terms_locked"] = {"locked": locked}
    _write_progress(db, task_id, progress)


def _window_index(window_id: str | None) -> int:
    parts = (window_id or "").split("_")
    if len(parts) < 2:
        return 0
    try:
        return int(parts[1])
    except ValueError:
        return 0


def _render_window_reference(db: Session, ids: list[str], stage: str | None) -> str:
    """窗口参考文本：stage 为 None 取源文，否则取该阶段最新译文；仅作上下文。

    只取 freshness_status == "current" 的译文：知识编辑会把受影响译文标记
    stale，旧译文不得继续作为相邻窗口的连续性依据。查询不限定任务范围
    （译文表无 task 列）：本任务前窗尚未产出时可能读到上一任务的 current
    旧译文，这是可接受的降级——旧任务译文同样来自源文档且未失效，好过无
    任何前文。
    """
    if not ids:
        return ""
    segments = load_segments_by_ids_internal(db, ids)
    by_id = {segment["id"]: segment for segment in segments}
    lines: list[str] = []
    if stage is None:
        for segment in segments:
            for row in (segment.get("source_text") or "").split("\n"):
                if row.strip():
                    lines.append(row.strip())
    else:
        latest: dict[str, str] = {}
        rows = db.execute(
            select(Translation.segment_id, Translation.target_text)
            .where(
                Translation.segment_id.in_(ids),
                Translation.stage == stage,
                Translation.freshness_status == "current",
            )
            .order_by(Translation.version.desc())
        ).all()
        for segment_id, text in rows:
            if segment_id not in latest and segment_id in by_id:
                latest[segment_id] = text or ""
        for segment in segments:
            text = latest.get(segment["id"], "")
            if not text:
                continue
            for row in text.split("\n"):
                if row.strip():
                    lines.append(row.strip())
    body = "\n".join(lines)
    return body if len(body) <= 1500 else body[:1500] + "\n…"


def _adjacent_window_texts(
    db: Session, task_id: int, window_id: str, stage: str | None
) -> tuple[str, str]:
    """前窗参考（draft 阶段用 draft 译文、polish 阶段用 polished 译文）+ 后窗源文。"""
    rows = db.execute(
        select(TaskItem.window_id, TaskItem.window_segments_json).where(
            TaskItem.task_id == task_id
        )
    ).all()
    ordered = sorted(rows, key=lambda row: row[0] or "")
    index = next(
        (i for i, (wid, _) in enumerate(ordered) if wid == window_id), -1
    )
    if index < 0:
        return "", ""
    prev_ids = (
        [value for value in (ordered[index - 1][1] or []) if isinstance(value, str)]
        if index > 0
        else []
    )
    next_ids = (
        [value for value in (ordered[index + 1][1] or []) if isinstance(value, str)]
        if index + 1 < len(ordered)
        else []
    )
    return _render_window_reference(db, prev_ids, stage), _render_window_reference(
        db, next_ids, None
    )


def _run_polish_loop(
    db: Session,
    task_id: int,
    chat: TranslationChat,
    model: str,
    update_stage: Callable[[str, int | None], None],
) -> None:
    total = db.scalar(
        select(func.count()).select_from(TaskItem).where(TaskItem.task_id == task_id)
    ) or 0
    while True:
        _check_running(db, task_id)
        item = _claim_next_item(db, task_id, "polish")
        if item is None:
            return
        # 只统计窗口序不晚于当前窗口的失败（window_id 为等宽 WIN_0000 格式，
        # 字符串比较即窗口顺序；TaskItem.id 是随机 uuid，不能当顺序用）：
        # 同窗口 draft 或前序窗口永久失败则 carry 语境断链，当前窗口的
        # 润色产物不可信。当前窗口本身没错，退回待办，等用户重试失败
        # 窗口后再继续。
        broken = db.scalar(
            select(func.count())
            .select_from(TaskItem)
            .where(
                TaskItem.task_id == task_id,
                TaskItem.status == "failed",
                TaskItem.window_id <= item.window_id,
            )
        ) or 0
        if broken > 0:
            item.status = "pending"
            # 领取时已自增 attempts，退回待重试需回退：否则每次空转领取
            # 都消耗一次尝试配额，失败窗口重试后机会被提前耗尽。
            item.attempts = max(0, int(item.attempts or 0) - 1)
            db.commit()
            return
        progress = _progress_of(db, task_id)
        carry_over = None if _window_index(item.window_id) == 0 else progress.get("carry_over")
        result = _run_item(db, task_id, item, chat, model, carry_over=carry_over)
        if "error" in result:
            _mark_failed(
                db,
                task_id,
                item.id,
                str(result.get("error_code") or "worker_error"),
                bool(result.get("retryable", True)),
            )
        else:
            _apply_polish_progress(db, task_id, result)
        progress = _progress_of(db, task_id)
        done = int(progress.get("done") or 0)
        update_stage(
            "rendering",
            _interpolate(_PROGRESS_ANALYZE_END, _PROGRESS_RENDERING_END, done, total),
        )


def _fail_task(db: Session, task_id: int, message: str) -> None:
    # 只收敛仍处于 running 的任务；取消状态不能被失败覆盖
    db.execute(
        update(Task)
        .where(Task.id == task_id, Task.status == "running")
        .values(
            status="failed",
            stage="failed",
            error=message[:2000],
            updated_at=func.now(),
        )
    )
    db.commit()


def _finalize_task(
    db: Session,
    task_id: int,
    update_stage: Callable[[str, int | None], None],
) -> None:
    """简化版 mark_task_completed：不跑 QA/质量门禁，有失败项即整体失败。"""
    _check_running(db, task_id)
    failed = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(TaskItem.task_id == task_id, TaskItem.status == "failed")
    ) or 0
    if failed > 0:
        # 失败项优先收敛为 failed：此时剩余的 pending 项几乎都是润色因
        # 前序窗口失败被退回的（见 _run_polish_loop），若按 active 判定
        # 保持 running，Worker 会无限续跑空转，任务永远显示「运行中」。
        _fail_task(db, task_id, "有执行节点失败，请重试失败节点。")
        return
    active = db.scalar(
        select(func.count())
        .select_from(TaskItem)
        .where(
            TaskItem.task_id == task_id,
            TaskItem.status.in_(("pending", "running", "retrying")),
        )
    ) or 0
    if active > 0:
        # 取消/异常中断时保留 running，下一轮 Worker 领取后继续续跑
        return
    update_stage("done", 100)
    db.execute(
        update(Task)
        .where(Task.id == task_id, Task.status == "running")
        .values(status="done", stage="done", error=None, progress=100, updated_at=func.now())
    )
    db.commit()


def _run_translation(
    db: Session,
    task_id: int,
    update_stage: Callable[[str, int | None], None],
) -> None:
    _check_running(db, task_id)
    recover_running_items(db, task_id)
    project_id, source_document_id = _task_context(db, task_id)

    # 续跑时不把进度归零：None 只更新 stage，progress 保持上次落库值
    update_stage("preprocessing", None)
    item_count = db.scalar(
        select(func.count()).select_from(TaskItem).where(TaskItem.task_id == task_id)
    ) or 0
    if item_count == 0:
        expand_translation_task(db, task_id, source_document_id)
    update_stage("preprocessing", _PROGRESS_PREPROCESS_END)

    # 执行期模型配置从任务快照解析，不读实时 settings：运行中用户改设置
    # 或补配 Key 不应切换进行中任务的模型，否则前后窗口由不同模型产出。
    snapshot_row = db.execute(
        select(Task.config_snapshot_json).where(Task.id == task_id)
    ).scalar_one_or_none()
    snapshot = snapshot_row if isinstance(snapshot_row, dict) else {}
    cfg = endpoint_from_snapshot(snapshot, "default")
    chat = TranslationChat(cfg)
    model = cfg.model_name or resolve_defaults(db).model_name

    _check_running(db, task_id)
    try:
        prep_report = run_prep(
            db,
            project_id,
            source_document_id,
            chat,
            model,
            # 剧情卡批间检查任务状态，取消时中断同步的 prep 批循环
            check_running=lambda: _check_running(db, task_id),
            task_id=task_id,
        )
        if prep_report.get("skipped") is not True:
            logger.info("任务 %s 预生成完成：%s", task_id, prep_report)
    except _TaskCanceled:
        raise
    except Exception as exc:  # noqa: BLE001 - 预生成失败不阻塞主流程
        # 写库失败会让 session 进入 failed 态，后续窗口的 DB 操作全部
        # PendingRollbackError；先回滚才能兑现「预生成失败不阻塞主流程」
        db.rollback()
        logger.warning("任务 %s 预生成失败，降级为无增强翻译：%s", task_id, exc)

    # 声音卡并入一键翻译管线：用户无需单独触发；已有声音卡则跳过，
    # 生成失败降级为无声音卡翻译，不阻塞交付
    update_stage("voice_cards", 44)
    try:
        from apps.translation.translation.voice_cards import (
            generate_voice_cards as generate_cards,
        )
        from apps.translation.translation.voice_cards import (
            list_voice_cards,
        )

        _check_running(db, task_id)
        existing = list_voice_cards(db, project_id)
        if existing:
            logger.info("任务 %s 已有 %s 张声音卡，跳过生成", task_id, len(existing))
        else:
            result = generate_cards(
                db,
                project_id,
                task_id=task_id,
                chat=chat,
                model_name=model,
                config_source="task",
                check_running=lambda: _check_running(db, task_id),
            )
            logger.info(
                "任务 %s 声音卡生成完成：%s 角色 %s 卡",
                task_id,
                result.character_count,
                result.card_count,
            )
    except _TaskCanceled:
        raise
    except Exception as exc:  # noqa: BLE001 - 声音卡失败降级，与预生成同口径
        db.rollback()
        logger.warning("任务 %s 声音卡生成失败，降级为无声音卡翻译：%s", task_id, exc)

    update_stage("analyzing", _PROGRESS_PREPROCESS_END)
    _run_draft_loop(db, task_id, chat, model, update_stage)

    _check_running(db, task_id)
    _ensure_terms_gate(db, task_id, project_id, source_document_id, chat, model)

    _check_running(db, task_id)
    update_stage("analyzing", _PROGRESS_ANALYZE_END)
    update_stage("rendering", _PROGRESS_ANALYZE_END)
    _run_polish_loop(db, task_id, chat, model, update_stage)

    _check_running(db, task_id)
    _finalize_task(db, task_id, update_stage)


def run_translation_task(
    db: Session,
    task_id: int,
    update_stage: Callable[[str, int | None], None],
) -> None:
    """由 Worker 调用的翻译任务入口；任何异常都收敛成任务失败，不向 Worker 冒泡。"""
    try:
        _run_translation(db, task_id, update_stage)
    except _TaskCanceled:
        return
    except ConfigurationError:
        _fail_task(db, task_id, "请先在设置页配置模型服务")
    except Exception as exc:
        logger.exception("翻译任务 %s 执行失败", task_id)
        detail = str(exc).strip() or exc.__class__.__name__
        _fail_task(db, task_id, f"翻译任务失败：{detail}")


# ---------- 窗口执行（P2.3e 延后函数，参照 translation_batch.rs） ----------


def load_segments_by_ids_internal(db: Session, ids: list[str]) -> list[dict[str, Any]]:
    """按 window_segments_json 的顺序读取源片段；缺失 id 跳过。"""
    if not ids:
        return []
    rows = db.scalars(select(SourceSegment).where(SourceSegment.id.in_(ids))).all()
    by_id = {segment.id: segment for segment in rows}
    return [_segment_dict(by_id[segment_id]) for segment_id in ids if segment_id in by_id]


def approved_address_forms(db: Session, project_id: str) -> dict[str, str]:
    """读取知识库中已批准的有头衔称谓，如 Helen夫人 -> Madam Helen。"""
    anchors = re.compile(r"^(?:Mr|Mrs|Ms|Miss|Madam)\.?\s+", re.IGNORECASE)
    out: dict[str, str] = {}
    for item in get_project_knowledge(db, project_id):
        if item.get("item_type") != "character":
            continue
        data = item.get("data")
        data = data if isinstance(data, dict) else {}
        target = data.get("translation")
        target = target.strip() if isinstance(target, str) else ""
        if not target or anchors.match(target) is None:
            continue
        forms: list[str] = []
        canonical = item.get("canonical_key")
        if isinstance(canonical, str):
            forms.append(canonical)
        aliases = item.get("aliases")
        if isinstance(aliases, list):
            forms.extend(alias for alias in aliases if isinstance(alias, str))
        declared = data.get("forms_of_address")
        if isinstance(declared, list):
            forms.extend(form for form in declared if isinstance(form, str))
        for raw_form in forms:
            form = raw_form.strip()
            if form and is_address_form(form):
                out.setdefault(normalize(form), target)
    return out


def canonicalize_polished_terms(
    db: Session,
    project_id: str,
    window: list[dict[str, Any]],
    polished: list[TranslationEntryModel],
) -> None:
    """专名大小写确定性归一（只改 exact 术语，不碰普通名词/事实/风格）。"""
    forced = window_forced_terms(db, project_id, window)
    honorifics = honorific_family_map(db, project_id)
    approved_addresses = approved_address_forms(db, project_id)
    source_by_id = {
        segment["id"]: _text(segment, "source_text")
        for segment in window
        if isinstance(segment.get("id"), str)
    }
    for entry in polished:
        text = entry.target_text
        if forced:
            text = canonicalize_exact_terms(text, forced)
        text = localize_screenplay_marks(text)
        text = apply_known_honorifics(text, honorifics)
        entry.target_text = apply_source_honorifics(
            text,
            source_by_id.get(entry.segment_id, ""),
            honorifics,
            approved_addresses,
        )


def canonicalize_fixed_map(
    db: Session,
    project_id: str,
    window: list[dict[str, Any]],
    fixed_map: dict[str, str],
) -> dict[str, str]:
    """修复模型输出落库前统一专名、称谓与剧本标记。"""
    if not fixed_map:
        return {}
    entries = [
        TranslationEntryModel(segment_id=segment_id, target_text=text)
        for segment_id, text in fixed_map.items()
        if text
    ]
    if not entries:
        return {}
    canonicalize_polished_terms(db, project_id, window, entries)
    return {entry.segment_id: entry.target_text for entry in entries if entry.segment_id}


def _load_item_window(
    db: Session, task_id: int, item_id: str
) -> tuple[str, str, str, list[dict[str, Any]]] | None:
    item = db.execute(
        select(TaskItem).where(TaskItem.id == item_id, TaskItem.task_id == task_id)
    ).scalar_one_or_none()
    if item is None:
        return None
    project_id, _document_id = _task_context(db, task_id)
    ids = item.window_segments_json
    ids = [value for value in ids if isinstance(value, str)] if isinstance(ids, list) else []
    window = load_segments_by_ids_internal(db, ids)
    return project_id, item.window_id or "", item.id, window


def process_window_draft_item(
    db: Session,
    task_id: int,
    item_id: str,
    chat: TranslationChat,
    model: str,
) -> dict[str, Any]:
    """Draft 阶段 item：无 carry-over，成功后转入 polish 阶段。"""
    loaded = _load_item_window(db, task_id, item_id)
    if loaded is None:
        return _error_result("任务或窗口不存在", "not_found", False)
    project_id, window_id, _item, window = loaded
    if not window:
        return _error_result("窗口没有源片段", "window_empty", False)
    speaker_map = speaker_map_for_project(db, project_id)
    adjacent_prev, adjacent_next = _adjacent_window_texts(db, task_id, window_id, "draft")
    try:
        seg_dicts, context, _style = window_material_internal(
            db, project_id, window, None, 0, False, True, adjacent_prev, adjacent_next
        )
    except Exception as exc:
        logger.exception("翻译任务 %s 窗口 %s 材料组装失败", task_id, window_id)
        return _error_result(f"窗口材料组装失败：{exc}", "internal", False)
    source_chars = sum(len(_text(segment, "source_text")) for segment in seg_dicts)
    draft, carry = translate_window_draft(
        chat, model, window_id, context, source_chars, seg_dicts
    )
    errors = validate_window(seg_dicts, draft, speaker_map)
    if errors:
        # 段缺失/顺序错位/重复：拒绝按序回填（历史串段根因），整窗重试
        return _error_result(
            "draft 校验失败：" + "; ".join(errors[:3]), "draft_validation", True
        )
    restore_segment_uuids(seg_dicts, draft)
    persist_stage(db, window, draft, "draft", context, model)
    item = db.get(TaskItem, item_id)
    if item is not None:
        item.phase = "polish"
        item.status = "pending"
        item.finished_at = _utcnow()
        db.commit()
    return {
        "done": 1,
        "window_id": window_id,
        "draft_carry": carry.model_dump() if carry is not None else None,
    }


def _latest_window_draft(
    db: Session, window: list[dict[str, Any]]
) -> list[TranslationEntryModel] | None:
    """读取窗口内最新 draft；版本降序取首行，并校验 source_hash 与新鲜度。"""
    segment_by_id = {segment["id"]: segment for segment in window}
    latest: dict[str, TranslationEntryModel] = {}
    rows = db.execute(
        select(
            Translation.segment_id,
            Translation.target_text,
            Translation.notes_json,
            Translation.ambiguity_json,
            Translation.source_hash,
            Translation.freshness_status,
        )
        .where(
            Translation.stage == "draft",
            Translation.segment_id.in_(list(segment_by_id)),
        )
        .order_by(Translation.version.desc())
    ).all()
    for segment_id, target_text, notes, ambiguity, source_hash, freshness in rows:
        segment = segment_by_id.get(segment_id)
        if segment is None:
            continue
        if source_hash != segment.get("source_hash") or freshness != "current":
            continue
        if segment_id in latest:
            continue
        latest[segment_id] = TranslationEntryModel(
            segment_id=segment_id,
            target_text=target_text,
            notes=list(notes) if isinstance(notes, list) else [],
            ambiguity=list(ambiguity) if isinstance(ambiguity, list) else [],
        )
    if len(latest) != len(window):
        return None
    return [latest[segment["id"]] for segment in window]


def window_draft_available(db: Session, item: TaskItem) -> bool:
    """窗口内全部片段都有 current 且 hash 匹配的 draft 时返回 True。

    供 retry 语义共用：知识编辑会把受影响译文标记 stale，polish 拿不到
    current draft 会以 draft_missing 永久失败；重试时必须把该窗口回退
    到 draft 阶段重跑，否则陷入失败-重试死循环。
    """
    loaded = _load_item_window(db, item.task_id, item.id)
    if loaded is None:
        return False
    window = loaded[3]
    if not window:
        return False
    return _latest_window_draft(db, window) is not None


def process_window_polish_item(
    db: Session,
    task_id: int,
    item_id: str,
    chat: TranslationChat,
    model: str,
    carry_over: Any = _USE_PROGRESS,
) -> dict[str, Any]:
    """Polish 阶段 item：串行执行，carry-over 由调用方或进度明细提供。"""
    loaded = _load_item_window(db, task_id, item_id)
    if loaded is None:
        return _error_result("任务或窗口不存在", "not_found", False)
    project_id, window_id, _item, window = loaded
    if not window:
        return _error_result("窗口没有源片段", "window_empty", False)

    if carry_over is _USE_PROGRESS:
        progress = _progress_of(db, task_id)
        carry_over = None if _window_index(window_id) == 0 else progress.get("carry_over")

    draft = _latest_window_draft(db, window)
    if draft is None:
        return _error_result("draft 缺失，窗口需重新执行 draft 阶段", "draft_missing", False)
    speaker_map = speaker_map_for_project(db, project_id)
    reserved = estimate_tokens(draft_prompt_block(draft))
    adjacent_prev, adjacent_next = _adjacent_window_texts(db, task_id, window_id, "polished")
    try:
        seg_dicts, context, _style = window_material_internal(
            db, project_id, window, carry_over, reserved, False, False,
            adjacent_prev, adjacent_next,
        )
    except Exception as exc:
        logger.exception("翻译任务 %s 窗口 %s 材料组装失败", task_id, window_id)
        return _error_result(f"窗口材料组装失败：{exc}", "internal", False)

    polished, carry = translate_window_polish(
        chat, model, window_id, context, draft, carry_over, seg_dicts, False
    )
    errors = validate_window(seg_dicts, polished, speaker_map)
    if errors:
        # 与 draft_validation 对齐按可重排处理：模型输出波动时重试可能通过；
        # 反复失败时提示更换模型（执行期模型由任务快照固化，需重建任务生效）
        return _error_result(
            "; ".join(errors) + "（反复失败请更换模型后重新创建任务）",
            "window_validation",
            True,
        )
    restore_segment_uuids(seg_dicts, polished)
    canonicalize_polished_terms(db, project_id, window, polished)

    persist_stage(db, window, polished, "polished", context, model)
    item = db.get(TaskItem, item_id)
    if item is not None:
        item.status = "succeeded"
        item.finished_at = _utcnow()
        db.commit()
    return {
        "done": 1,
        "window_id": window_id,
        "polish_carry": carry.model_dump(),
    }

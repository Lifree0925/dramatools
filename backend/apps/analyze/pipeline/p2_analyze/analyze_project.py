"""多集项目编排：锚点并行提取与归一 → 集间并行 L1 → 完成即跑 L2，最后聚合 L3/L4。

集级产物仍落在 work/{video_id}/cards/，与单集链路共用同一套断点续跑判断；
项目聚合产物单独落在 work/project_{id}/cards/，避免覆盖任何单集卡片。

并行边界：db 与配置快照只在主线程读取，模型客户端、anchor_review 开关与
锚点冻结副本在主线程解析后传入工作线程；项目注册表只在主线程按集号顺序
合并，工作线程只写各自 video 的卡片文件。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from apps.analyze.models.video import Video
from apps.analyze.pipeline.p1_preprocess.preprocess import preprocess_video
from apps.analyze.pipeline.p2_analyze import analyze as analyze_mod
from apps.analyze.pipeline.p2_analyze._llm import CardValidationError
from apps.analyze.pipeline.p2_analyze.char_anchors import (
    apply_known_renames,
    apply_registry_renames,
    load_cached_anchors,
    load_known_characters,
    merge_anchor_libraries,
    merge_into_registry,
    prune_registry_to_videos,
    reconcile_anchors,
    registry_path,
)
from apps.analyze.pipeline.p2_analyze.provider import ConfigurationError, ProviderError
from core.config import settings
from core.models.settings import ModelSettings

logger = logging.getLogger(__name__)

# 集级函数对单集链路给出的降级提示，多集时由编排层替换为逐集口径
_L2_MISSING_WARNING = "L2 未产出集卡，L3/L4 已跳过"

# 全局 L1 场景并发上限：GLM 视觉模型实测约 10 路可用，8 路留出重试余量；
# 可用 DT_L1_WORKERS 覆盖，便于按账号限流调低而不改代码。
GLOBAL_L1_WORKERS = 8


def _l1_workers() -> int:
    """读取 L1 全局并发度；非法环境变量回落默认值，避免 0/负数建不出池。"""

    raw = os.environ.get("DT_L1_WORKERS", "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return GLOBAL_L1_WORKERS
    return value if value >= 1 else GLOBAL_L1_WORKERS


@dataclass
class _EpisodeJob:
    """待拆解集的任务槽：Phase A 填锚点，Phase B/C 填 L1/L2 结果。"""

    index: int
    video: Video
    ep: int
    warnings: list[str] = field(default_factory=list)
    episode_anchors: list[dict] = field(default_factory=list)
    l1_anchors: list[dict] | None = None
    layer: dict | None = None


@dataclass
class _ResumedEpisode:
    """断点续跑集：只回填注册表与汇总，不进入并行拆解。"""

    index: int
    ep: int
    card: dict
    l1_count: int
    names: list[str]


def project_work_dir(project_id) -> Path:
    return settings.data_dir / "work" / f"project_{project_id}"


def project_cards_dir(project_id) -> Path:
    return project_work_dir(project_id) / "cards"


def load_project_videos(db, project_id: int) -> list[Video]:
    """按集号升序取项目视频；未分配集号的排在最后，保持结果确定。"""

    return list(
        db.execute(
            select(Video)
            .where(Video.project_id == project_id)
            .order_by(Video.ep_no.is_(None), Video.ep_no, Video.id)
        ).scalars()
    )


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _load_episode_safe(video) -> dict | None:
    try:
        return analyze_mod._load_episode(video.id)
    except analyze_mod.AnalyzeInputError:
        return None


def _l1_count(video_id) -> int:
    payload = _read_json(analyze_mod._work_dir(video_id) / "cards" / "l1.json")
    cards = payload.get("cards") if isinstance(payload, dict) else None
    return len(cards) if isinstance(cards, list) else 0


def _l1_character_names(video_id) -> list[str]:
    """读取集级 L1 卡的 who，聚合层用它约束 L3/L4 的角色称呼。"""

    payload = _read_json(analyze_mod._work_dir(video_id) / "cards" / "l1.json")
    cards = payload.get("cards") if isinstance(payload, dict) else None
    if not isinstance(cards, list):
        return []
    names: list[str] = []
    seen: set[str] = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        for raw in card.get("who") or []:
            name = str(raw).strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


def _ensure_preprocessed(video, db) -> dict:
    """缺预处理产物时补跑；asr_missing 属于可降级状态，不在这里阻断。"""

    preprocess_video(video, force=False, db=db)
    video.status = "preprocessed"
    video.error = None
    if db is not None:
        db.commit()
    episode = _load_episode_safe(video)
    if episode is None:
        raise analyze_mod.AnalyzeInputError(
            f"视频 {video.id} 预处理后仍未产出 episodes.json"
        )
    return episode


def _anchor_review_enabled(snapshot_session) -> bool:
    """确认开关与模型配置一样走任务快照；主线程读好后传给 Phase A。"""

    if snapshot_session is None:
        return False
    row = snapshot_session.get(ModelSettings, 1)
    return bool(getattr(row, "anchor_review", False))


def _project_data_card(project, ep_count: int) -> dict:
    data = analyze_mod._data_card(project)
    data["ep_count"] = ep_count
    data["total_episodes"] = ep_count
    return data


def _aggregate(
    project,
    project_id: int,
    l2_cards: list[dict],
    ep_count: int,
    snapshot_session,
    errors: list[dict],
    warnings: list[str],
    character_names: dict[int, list[str]] | None = None,
    progress=None,
) -> tuple[dict | None, dict | None]:
    """项目级 L3→L4；已落盘的层直接复用，失败只记录到 errors。"""

    cards_dir = project_cards_dir(project_id)
    cards_dir.mkdir(parents=True, exist_ok=True)

    arc_payload = _read_json(cards_dir / "l3.json")
    if arc_payload is None:
        if progress is not None:
            progress(phase="l3", message="生成弧卡 L3")
        try:
            cfg_l3 = analyze_mod.resolve_layer(snapshot_session, "L3")
            arc_card = analyze_mod.run_l3(
                l2_cards,
                client=analyze_mod._make_client(cfg_l3, snapshot_session),
                character_names=character_names,
            )
            arc_payload = arc_card.model_dump(mode="json")
            analyze_mod._write_json(cards_dir / "l3.json", arc_payload)
        except ConfigurationError:
            raise
        except (CardValidationError, ProviderError) as exc:
            errors.append(analyze_mod._error_item("L3", exc))
        except Exception as exc:
            logger.exception("L3 执行异常")
            errors.append(analyze_mod._error_item("L3", exc))

    if progress is not None:
        progress(phase="l3", message="弧卡完成")

    if arc_payload is None:
        warnings.append("L3 未产出弧卡，L4 已跳过")

    show_payload = _read_json(cards_dir / "l4.json")
    if show_payload is None and arc_payload is not None:
        if progress is not None:
            progress(phase="l4", message="生成全剧卡 L4")
        try:
            cfg_l4 = analyze_mod.resolve_layer(snapshot_session, "L4")
            show_card = analyze_mod.run_l4(
                [arc_payload],
                l2_cards,
                client=analyze_mod._make_client(cfg_l4, snapshot_session),
                data_card=_project_data_card(project, ep_count),
                character_names=character_names,
                # 集卡不全（如个别集被内容过滤挡死）时 L4 必须标记 partial，
                # 报告与爆款库才不会把缺集统计当全集结论。
                expected_episodes=ep_count,
            )
            show_payload = show_card.model_dump(mode="json")
            analyze_mod._write_json(cards_dir / "l4.json", show_payload)
        except ConfigurationError:
            raise
        except (CardValidationError, ProviderError) as exc:
            errors.append(analyze_mod._error_item("L4", exc))
        except Exception as exc:
            logger.exception("L4 执行异常")
            errors.append(analyze_mod._error_item("L4", exc))

    if arc_payload is not None and progress is not None:
        progress(phase="l4", message="全剧卡完成")

    # 多集且集卡齐全时 partial 是数据事实，模型自评的降级标记不应覆盖它，
    # 否则完整项目报告会被标成「单集样本」。
    if ep_count >= 2 and len(l2_cards) == ep_count:
        for payload, filename in (
            (arc_payload, "l3.json"),
            (show_payload, "l4.json"),
        ):
            if isinstance(payload, dict) and payload.get("partial"):
                payload["partial"] = False
                analyze_mod._write_json(cards_dir / filename, payload)

    return arc_payload, show_payload


def _extract_episode_anchors(
    video,
    ep: int,
    known_characters: list[dict] | None,
    client_l1,
    progress,
) -> tuple[int, list[str], list[dict], list[dict] | None]:
    """Phase A 单集锚点提取；只读共享的 known_characters 冻结副本。"""

    episode, actual_ep = analyze_mod._apply_episode_number(video.id, ep)
    if progress is not None:
        progress(phase="anchors", message=f"Ep{actual_ep} 提取角色锚点", ep=actual_ep)
    anchor_warnings: list[str] = []
    episode_anchors, l1_anchors = analyze_mod._build_l1_anchors(
        episode,
        client=client_l1,
        video_id=video.id,
        ep=actual_ep,
        warnings=anchor_warnings,
        known_characters=known_characters,
    )
    return actual_ep, anchor_warnings, episode_anchors, l1_anchors


def _prepare_anchor_inputs(
    jobs: list[_EpisodeJob],
    *,
    registry: Path,
    client_l1,
    workers: int,
    progress,
) -> tuple[_EpisodeJob, list[dict]]:
    """Phase A：首集串行建基准，其余并发提取，再跨集归一并顺序入库。

    返回 (基准集, 供确认卡片回填参照帧的已知角色表)。
    """

    total = len(jobs)

    def _report_done(job: _EpisodeJob, done: int) -> None:
        """锚点提取完成要立刻上报，否则并发启动消息会让界面长时间停在某一集。"""

        if progress is None:
            return
        detail = (
            f"{len(job.episode_anchors)} 个角色"
            if job.episode_anchors
            else "未提取到角色，已用注册表补全"
        )
        progress(
            phase="anchors",
            message=f"Ep{job.ep} 锚点完成（{done}/{total}，{detail}）",
            ep=job.ep,
        )

    base = jobs[0]
    base.ep, base.warnings, base.episode_anchors, base.l1_anchors = (
        _extract_episode_anchors(base.video, base.ep, [], client_l1, progress)
    )
    # 基准集立即入库，后续集才能把它的角色键当作已知角色注入提取提示。
    merge_into_registry(registry, base.episode_anchors, base.video.id, base.ep)
    _report_done(base, 1)
    # 冻结副本：所有池线程只读同一份列表，不能再读取会继续变化的注册表。
    # 基准集就是后续集能对齐的「当前时刻」，角色描述取该集之前的最新状态，
    # 避免第 N 集拿到后期换装后的造型描述。
    frozen_known = copy.deepcopy(load_known_characters(registry, ep=base.ep))

    rest = jobs[1:]
    if rest:
        pool = ThreadPoolExecutor(
            max_workers=min(len(rest), workers), thread_name_prefix="anchor-extract"
        )
        futures = {
            pool.submit(
                _extract_episode_anchors,
                job.video,
                job.ep,
                frozen_known,
                client_l1,
                progress,
            ): job
            for job in rest
        }
        try:
            done = 1
            for future in as_completed(futures):
                job = futures[future]
                (
                    job.ep,
                    job.warnings,
                    job.episode_anchors,
                    job.l1_anchors,
                ) = future.result()
                done += 1
                _report_done(job, done)
        except BaseException:
            # 配置缺失等硬错误要尽快抛给 API；在途的视觉请求无法中断。
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

    review_known = frozen_known
    plan = None
    if len(jobs) >= 2 and sum(len(job.episode_anchors) for job in jobs) >= 2:
        if progress is not None:
            progress(phase="anchors", message=f"跨集角色锚点归一（{total} 集）")
        plan = reconcile_anchors(
            [
                {
                    "video_id": job.video.id,
                    "ep_no": job.ep,
                    "anchors": job.episode_anchors,
                }
                for job in jobs
            ],
            # 归一与锚点同属 Phase A，用 L1 模型；L2 文本模型可能不支持
            # 这个短 prompt 的思考档位，实测会长时间无响应拖住锚点阶段。
            client_l1,
        )
        if plan is None:
            # 归一只是提升跨集键一致性的增益项，失败退回各集原键合并；
            # 不写入项目 warnings，保持与串行版一致的用户可见口径。
            logger.warning("跨集角色锚点归一失败，按各集原键合并项目注册表")

    if plan is not None:
        renames = plan.get("renames") or {}
        renamed_anchors = plan.get("anchors") or {}
        if renames:
            # 基准集在归一前已入库，先收敛旧键，避免注册表同时留下 keep/drop。
            apply_registry_renames(registry, renames)
        review_known = apply_known_renames(frozen_known, renames)
        for job in jobs:
            job.episode_anchors = renamed_anchors.get(
                job.video.id, job.episode_anchors
            )
            known = [] if job is base else review_known
            job.l1_anchors = merge_anchor_libraries(job.episode_anchors, known) or None

    # 按集号顺序合并；基准集的 appearance 已在前面写入，重复合并按
    # (video_id, ep_no) 去重，不会膨胀。
    for job in jobs:
        merge_into_registry(registry, job.episode_anchors, job.video.id, job.ep)
    if progress is not None:
        progress(phase="anchors", message="角色锚点提取完成，开始逐集拆解")
    return base, review_known


def _run_episode_pipeline(
    job: _EpisodeJob,
    *,
    client_l1,
    client_l2,
    scene_executor: ThreadPoolExecutor,
    abort_event: threading.Event,
    progress,
    review_notes: dict[int, list[dict]] | None,
) -> dict:
    """Phase B/C：本集 L1 完成后立即在同一任务内跑 L2。"""

    return analyze_mod.analyze_episode_layers(
        job.video,
        None,
        ep_no=job.ep,
        known_characters=None,
        progress=progress,
        review_gate=None,
        review_notes=(review_notes or {}).get(job.video.id),
        prebuilt_anchors=(job.episode_anchors, job.l1_anchors),
        prebuilt_warnings=list(job.warnings),
        client_l1=client_l1,
        client_l2=client_l2,
        skip_anchor_review=True,
        l1_executor=scene_executor,
        abort_event=abort_event,
    )


def _run_parallel_episodes(
    jobs: list[_EpisodeJob],
    *,
    client_l1,
    client_l2,
    workers: int,
    progress,
    review_notes: dict[int, list[dict]] | None,
) -> None:
    """Phase B/C：全局场景池承担 L1 并发，集任务只做编排与等待。

    集任务与场景子任务必须分池：若共用 8 个工作线程，前 8 个集任务会
    占满线程后阻塞等待各自的场景子任务，形成死锁。场景池单独承担
    GLOBAL_L1_WORKERS 的并发上限，集任务池只按在跑集数建线程。
    """

    abort_event = threading.Event()
    scene_executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="l1-scene"
    )
    episode_executor = ThreadPoolExecutor(
        max_workers=max(1, min(len(jobs), workers)),
        thread_name_prefix="p2-episode",
    )
    futures = {
        episode_executor.submit(
            _run_episode_pipeline,
            job,
            client_l1=client_l1,
            client_l2=client_l2,
            scene_executor=scene_executor,
            abort_event=abort_event,
            progress=progress,
            review_notes=review_notes,
        ): job
        for job in jobs
    }
    try:
        for future in as_completed(futures):
            job = futures[future]
            job.layer = future.result()
    except BaseException:
        # 任何一集取消/失败都停止整项目：取消排队任务，等运行中的模型调用
        # 结束；共享池关闭会让其它集在 run_l1 内转成 ReviewAborted，不再跑 L2。
        abort_event.set()
        for future in futures:
            future.cancel()
        scene_executor.shutdown(wait=True, cancel_futures=True)
        episode_executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        scene_executor.shutdown(wait=True)
        episode_executor.shutdown(wait=True)


def align_ready_episodes(
    videos: list,
    *,
    episode_ready,
    episodes_aligned,
) -> None:
    """集卡已产出但集号未对齐的集，在跳过分析的路径前补对齐。

    部分集就绪即视为项目完成（partial）后，未对齐集不再随分析重跑被
    顺带修正；这里显式补齐，保证前端按 scene_id 关联卡片帧不落空。
    """

    for index, video in enumerate(videos, start=1):
        if episode_ready(video) and not episodes_aligned(video):
            analyze_mod._apply_episode_number(
                video.id, video.ep_no if video.ep_no is not None else index
            )


def analyze_project(
    project,
    db,
    snapshot_session,
    *,
    progress=None,
    review_gate=None,
    review_notes=None,
) -> dict:
    """对项目三阶段执行，再聚合 L3/L4；返回项目级汇总并落盘。

    阶段 A 串行建立基准集锚点、并行提取其余集并做跨集归一；阶段 B/C 在
    全局场景池里并行跑各集 L1，任一本集 L1 完成立即跑 L2。db 用于读取项目
    视频与补跑预处理；模型配置一律走 snapshot_session，保证项目任务与单集
    任务一样被任务创建时的配置快照隔离。
    review_notes 为打回意见（video_id -> [{scene_id, note}]），按集透传给 L1。
    """

    project_id = getattr(project, "id", None)
    if project_id is None:
        raise analyze_mod.AnalyzeInputError("项目记录缺少 id，无法执行多集拆解")

    videos = load_project_videos(db, project_id)
    if not videos:
        raise analyze_mod.AnalyzeInputError("项目还没有集，请先添加视频")

    errors: list[dict] = []
    warnings: list[str] = []
    l1_count = 0
    l2_cards: list[dict] = []
    # 聚合层看不到 L1 卡，这里逐集收集 who 供 L3/L4 约束角色称呼
    character_names: dict[int, list[str]] = {}
    registry = registry_path(project_id)
    # 项目 ID 被复用时旧项目目录可能仍在，先剔除不属于当前视频的角色来源。
    prune_registry_to_videos(registry, {video.id for video in videos})

    if progress is not None:
        progress(ep_total=len(videos), phase="anchors", message="逐集拆解")

    # 第一遍只做主线程的续跑判断与预处理；拆解任务留到锚点阶段之后。
    records: list[_EpisodeJob | _ResumedEpisode | None] = [None] * len(videos)
    pending: list[_EpisodeJob] = []
    for index, video in enumerate(videos, start=1):
        episode = _load_episode_safe(video)
        l2_path = analyze_mod._work_dir(video.id) / "cards" / "l2.json"
        # 断点续跑：预处理产物与集卡同时存在才算完成，崩溃恢复不重复计费。
        # 集号必须与项目集号一致：先做过单集拆解的视频集卡是 EP1，直接复用
        # 会让多集报告出现重复集号，需要按项目集号重跑该集。
        resumed = _read_json(l2_path) if episode is not None else None
        resumed_ep = resumed.get("ep") if isinstance(resumed, dict) else None
        if isinstance(resumed, dict) and (
            video.ep_no is None or resumed_ep == video.ep_no
        ):
            # 续跑集不参与 Phase A/B；用已落盘的非空锚点回填注册表，否则项目
            # 中途崩溃重启后，待拆解集拿不到前面集已确定的角色键。
            cached_anchors = load_cached_anchors(video.id)
            if cached_anchors:
                merge_into_registry(
                    registry,
                    cached_anchors,
                    video.id,
                    resumed_ep if resumed_ep is not None else (video.ep_no or index),
                )
            name_ep = (
                resumed_ep
                if isinstance(resumed_ep, int) and resumed_ep >= 1
                else (video.ep_no or index)
            )
            # 续跑不经过 analyze_episode_layers，历史 EP1 的 episodes.json
            # 也要在这里对齐，否则前端仍按旧 scene_id 查不到帧
            analyze_mod._apply_episode_number(video.id, name_ep)
            records[index - 1] = _ResumedEpisode(
                index=index,
                ep=name_ep,
                card=resumed,
                l1_count=_l1_count(video.id),
                names=_l1_character_names(video.id),
            )
            continue

        if episode is None:
            _ensure_preprocessed(video, db)

        job = _EpisodeJob(
            index=index,
            video=video,
            ep=video.ep_no if video.ep_no is not None else index,
        )
        records[index - 1] = job
        pending.append(job)

    if pending:
        workers = _l1_workers()
        # 客户端与开关只在主线程解析；池线程只拿已构造好的客户端。
        # 文本层先解析，与单集链路「配置缺失即 409」的顺序保持一致。
        client_l2 = analyze_mod._make_client(
            analyze_mod.resolve_layer(snapshot_session, "L2"), snapshot_session
        )
        client_l1 = analyze_mod.LLMClient(
            analyze_mod.resolve_layer(snapshot_session, "L1")
        )
        base, review_known = _prepare_anchor_inputs(
            pending,
            registry=registry,
            client_l1=client_l1,
            workers=workers,
            progress=progress,
        )

        # 锚点确认必须按集号顺序串行 drain：并行提取完成顺序不保证，
        # 但人工确认卡片与串行版一样按集推进，Worker 的单个阻塞闸门才能复用。
        if _anchor_review_enabled(snapshot_session) and review_gate is not None:
            for job in pending:
                known = [] if job is base else review_known
                review_items = analyze_mod._review_anchor_items(
                    job.l1_anchors, known, video_id=job.video.id
                )
                review_gate.request(
                    {
                        "kind": "anchors",
                        "ep": job.ep,
                        "message": f"Ep{job.ep} 锚点已生成，等待确认",
                        "anchors": review_items,
                    }
                )
                if progress is not None:
                    progress(
                        phase="anchors",
                        message=f"Ep{job.ep} 锚点已确认（{len(review_items)} 个角色）",
                        ep=job.ep,
                    )

        _run_parallel_episodes(
            pending,
            client_l1=client_l1,
            client_l2=client_l2,
            workers=workers,
            progress=progress,
            review_notes=review_notes,
        )

    # 结果按集号顺序归并，保证 errors/warnings/l2_cards 与串行版结构一致。
    for record in records:
        if isinstance(record, _ResumedEpisode):
            l2_cards.append(record.card)
            l1_count += record.l1_count
            if record.names:
                character_names[record.ep] = record.names
            continue
        if not isinstance(record, _EpisodeJob) or record.layer is None:
            # 防御性收窄：记录类型由上层构造保证，异常即数据损坏，显式抛出
            raise RuntimeError("任务记录类型异常：期望 _EpisodeJob 且带 layer")
        layer = record.layer
        errors.extend(layer["errors"])
        for warning in layer["warnings"]:
            # 单集链路的「L3/L4 已跳过」在多集下不成立，由本层改写逐集口径
            if warning == _L2_MISSING_WARNING:
                continue
            warnings.append(warning)

        episode_names = _l1_character_names(record.video.id)
        if episode_names:
            character_names[layer["ep"]] = episode_names

        if layer["episode_card"] is not None:
            l2_cards.append(layer["episode_card"].model_dump(mode="json"))
            l1_count += len(layer["l1_outcome"].cards)
        else:
            warnings.append(f"EP{layer['ep']} 未产出集卡，已跳过该集聚合输入")

    if l2_cards:
        arc_payload, show_payload = _aggregate(
            project,
            project_id,
            l2_cards,
            len(videos),
            snapshot_session,
            errors,
            warnings,
            character_names=character_names or None,
            progress=progress,
        )
    else:
        arc_payload = None
        show_payload = None
        warnings.append("无可用集卡，L3/L4 已跳过")

    partial = (
        bool(show_payload.get("partial"))
        if isinstance(show_payload, dict)
        else True
    )
    return {
        "project_id": project_id,
        "ep_count": len(videos),
        "l1_count": l1_count,
        "l2_count": len(l2_cards),
        "l3": arc_payload is not None,
        "l4": show_payload is not None,
        "errors": errors,
        "warnings": warnings,
        "partial": partial,
    }

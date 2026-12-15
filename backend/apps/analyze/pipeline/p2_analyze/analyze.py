"""P2 编排入口：读 episodes.json → L1 → L2 → L3/L4 → 逐层落盘。

配置缺失属于硬错误，直接上抛给 API 返回 409；单层运行失败只记录到汇总 errors，
后续层按可用输入继续降级，保证「无帧仍能出 L2–L4 报告」的 V1 主路径。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

from apps.analyze.pipeline.p2_analyze._llm import CardValidationError
from apps.analyze.pipeline.p2_analyze.char_anchors import (
    MAX_SOURCE_FRAMES,
    _latest_appearance,
    build_anchors,
    merge_anchor_libraries,
)
from apps.analyze.pipeline.p2_analyze.l1_scene import (
    L1Outcome,
    ai_review_l1,
    clear_l1_checkpoint,
    default_frames_dir,
    load_scene_frames,
    run_l1,
)
from apps.analyze.pipeline.p2_analyze.l2_episode import L2InputError, run_l2
from apps.analyze.pipeline.p2_analyze.l34_show import run_l3, run_l4
from apps.analyze.pipeline.p2_analyze.provider import (
    ConfigurationError,
    EndpointConfig,
    LLMClient,
    ProviderError,
    resolve_defaults,
    resolve_layer,
)
from core.config import settings
from core.models.settings import ModelSettings
from core.tasks.review_gate import ReviewAborted

logger = logging.getLogger(__name__)

CARD_FILENAMES = ("l1.json", "l2.json", "l3.json", "l4.json")


class AnalyzeInputError(RuntimeError):
    """预处理产物缺失或结构不完整，无法开始拆解。"""


def _work_dir(video_id) -> Path:
    return settings.data_dir / "work" / str(video_id)


def reset_task_outputs(video_ids: list[int], project_id: int | None = None) -> None:
    """「重新拆解」从零开始：清空预处理与拆解产物目录。

    普通任务重跑会按产物跳过已完成层（补缺续跑）；用户主动重拆时若不清盘，
    新任务会复用旧卡片秒完成，报告还是旧内容。
    """
    for video_id in video_ids:
        shutil.rmtree(_work_dir(video_id), ignore_errors=True)
    if project_id is not None:
        shutil.rmtree(
            settings.data_dir / "work" / f"project_{project_id}",
            ignore_errors=True,
        )


def _load_episode(video_id) -> dict:
    path = _work_dir(video_id) / "episodes.json"
    if not path.is_file():
        raise AnalyzeInputError("尚未生成预处理结果，请先执行视频预处理")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalyzeInputError(f"预处理结果无法读取：{exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("scenes"), list):
        raise AnalyzeInputError("episodes.json 结构不完整，请重新执行预处理")
    return payload


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, path)


def _clear_cards(cards_dir: Path) -> None:
    for name in CARD_FILENAMES:
        (cards_dir / name).unlink(missing_ok=True)


def _episode_number(episode: dict) -> int:
    try:
        return int(episode.get("ep") or 1)
    except (TypeError, ValueError):
        return 1


def _official_synopsis(video) -> str | None:
    meta = getattr(video, "meta_json", None)
    if isinstance(meta, dict):
        for key in ("desc", "description", "caption", "title"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    title = str(getattr(video, "title", "") or "").strip()
    return title or None


def _data_card(video) -> dict:
    meta = getattr(video, "meta_json", None)
    return {
        "title": str(getattr(video, "title", "") or ""),
        "duration_s": getattr(video, "duration_s", None),
        "meta": meta if isinstance(meta, dict) else {},
    }


def _character_names(cards, ep: int) -> dict[int, list[str]] | None:
    """收集 L1 场景卡的 who，供 L3/L4 沿用同一套角色称呼。

    L3/L4 的输入只有 L2 集卡，摘要里的人物容易被模型改写成「男生/女生」；
    把 L1 的称呼集合显式带过去，跨层角色名才可对齐。
    """

    names: list[str] = []
    seen: set[str] = set()
    for card in cards or []:
        for raw in getattr(card, "who", None) or []:
            name = str(raw).strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return {ep: names} if names else None


def _error_item(layer: str, exc: Exception) -> dict:
    if isinstance(exc, CardValidationError):
        kind = "validation"
    elif isinstance(exc, ProviderError):
        kind = "provider"
    elif isinstance(exc, (AnalyzeInputError, L2InputError)):
        kind = "input"
    else:
        kind = "unknown"
    return {"layer": layer, "kind": kind, "message": str(exc)[:2000]}


def _episode_with_number(episode: dict, ep_no) -> tuple[dict, int]:
    """按项目集号覆写 episodes.json 的集号与场景 ID。

    P1 预处理只写本集视角的 EP1（单集导入与项目导入共用同一实现），项目
    第 N 集的卡片若沿用 EP1 会让逐集节拍表把多集合并成一节；单集调用
    ep_no=None 时原样返回，不改动 P1 产物。
    """

    if ep_no is None:
        return episode, _episode_number(episode)
    try:
        ep = int(ep_no)
    except (TypeError, ValueError):
        return episode, _episode_number(episode)
    if ep < 1:
        return episode, _episode_number(episode)

    adjusted = dict(episode)
    adjusted["ep"] = ep
    scenes: list = []
    for index, scene in enumerate(episode.get("scenes") or [], start=1):
        if isinstance(scene, dict):
            scenes.append({**scene, "id": f"EP{ep}-S{index}"})
        else:
            scenes.append(scene)
    adjusted["scenes"] = scenes
    return adjusted, ep


def _apply_episode_number(video_id, ep_no) -> tuple[dict, int]:
    """读取 episodes.json、按项目集号调整并落盘，返回调整后的视图。

    只改内存会让 episodes.json 仍是 EP1，前端按 scene_id 关联 L1 卡帧会
    落空；ep_no=None 时原样返回，单集链路的 P1 产物不受影响。
    """

    raw_episode = _load_episode(video_id)
    episode, ep = _episode_with_number(raw_episode, ep_no)
    if episode is not raw_episode and episode != raw_episode:
        _write_json(_work_dir(video_id) / "episodes.json", episode)
    return episode, ep


def _collect_anchor_frames(
    scenes: list[dict], frames_root: Path
) -> list[tuple[str, str]]:
    """跨场景采样锚点输入帧：每场景先取首帧，再用剩余额度补第二帧。

    只取首个有帧的场景时，该场景若是背影/虚影，整集锚点库就缺主角；
    逐场景覆盖让主角在任一场景清晰入镜即可被提取，总量仍受
    MAX_SOURCE_FRAMES 约束以控制多模态请求成本。
    """

    per_scene: list[list[tuple[str, str]]] = []
    for scene in scenes:
        frames, _missing = load_scene_frames(scene, frames_root)
        # 联系表是合成拼图，不是真实画面，不能作为锚点提取的参照帧。
        frames = [frame for frame in frames if "hook_sheet" not in frame[0]]
        if frames:
            per_scene.append(frames)

    sampled: list[tuple[str, str]] = []
    seen: set[str] = set()
    # 第一轮保证每个场景至少一张，场景数超过上限时只截断尾部场景。
    for frames in per_scene:
        if len(sampled) >= MAX_SOURCE_FRAMES:
            break
        name, data_url = frames[0]
        if name in seen:
            continue
        seen.add(name)
        sampled.append((name, data_url))
    # 第二轮用剩余额度补第二帧，优先让同一场景有正脸特写可选。
    for frames in per_scene:
        if len(sampled) >= MAX_SOURCE_FRAMES:
            break
        if len(frames) < 2:
            continue
        name, data_url = frames[1]
        if name in seen:
            continue
        seen.add(name)
        sampled.append((name, data_url))
    return sampled


def _build_l1_anchors(
    episode: dict,
    *,
    client,
    video_id,
    ep: int,
    warnings: list[str],
    known_characters: list[dict] | None = None,
) -> tuple[list[dict], list[dict] | None]:
    """构建本集锚点并合并项目注册表锚点，返回 (本集锚点, L1 锚点)。

    项目注册表角色即使本集锚点提取失败/为空也要注入 L1，否则续集主角会
    因本集样本缺失退化成别名。返回值分开是为了项目注册表只累积本集锚点，
    避免把历史 appearance 的参照帧错误挂到当前集。
    """

    scenes = [scene for scene in episode.get("scenes") or [] if isinstance(scene, dict)]
    if not scenes:
        return [], None
    frames_root = default_frames_dir(video_id)
    frames = _collect_anchor_frames(scenes, frames_root)
    episode_anchors: list[dict] = []
    try:
        episode_anchors = build_anchors(
            frames,
            client,
            video_id=video_id,
            ep=ep,
            known_characters=known_characters,
        )
    except ConfigurationError:
        # 配置缺失是硬错误，需由 API 返回 409，不能被锚点库降级吞掉。
        raise
    except Exception as exc:  # noqa: BLE001 锚点库只是增益项
        logger.warning("角色锚点库构建失败，L1 将按无锚点运行：%s", exc)
        warnings.append(f"角色锚点库构建失败，L1 已按无锚点运行：{exc}")
    l1_anchors = merge_anchor_libraries(episode_anchors, known_characters)
    if not episode_anchors:
        # 本集提取失败不等于认人退化：注册表补全后仍有可用锚点，告警要区分口径
        if l1_anchors:
            warnings.append("本集锚点提取为空，已用项目注册表角色补全")
        else:
            warnings.append("本集锚点库为空，who 可能退化为别名")
    return episode_anchors, l1_anchors or None


def _review_anchor_items(
    l1_anchors: list[dict] | None,
    known_characters: list[dict] | None,
    *,
    video_id,
) -> list[dict]:
    """整理前端确认卡片：注册表有该角色时用最近一次 appearance 的参照帧。

    锚点确认要展示真实可取的帧；L1 锚点条目本身不带跨集来源，缺注册表信息
    时回落到条目顶层 ref_frame 和当前视频。
    """

    latest_by_key: dict[str, dict] = {}
    for character in known_characters or []:
        if not isinstance(character, dict):
            continue
        char_key = str(character.get("char_key") or "").strip()
        latest = _latest_appearance(character.get("appearances"))
        if char_key and latest is not None:
            latest_by_key[char_key] = latest

    items: list[dict] = []
    for anchor in l1_anchors or []:
        if not isinstance(anchor, dict):
            continue
        char_key = str(anchor.get("char_key") or "").strip()
        desc = str(anchor.get("desc") or "").strip()
        latest = latest_by_key.get(char_key)
        if latest is not None:
            ref_frame = str(latest.get("ref_frame") or "").strip()
            ref_video_id = latest.get("video_id")
        else:
            ref_frame = Path(str(anchor.get("ref_frame") or "")).name
            ref_video_id = anchor.get("ref_video_id", video_id)
        # 缺关键字段的脏条目无法在前端定位参照帧，直接跳过避免出现空卡片
        if not char_key or not desc or not ref_frame or ref_video_id is None:
            continue
        items.append(
            {
                "char_key": char_key,
                "desc": desc,
                "ref_frame": ref_frame,
                "video_id": ref_video_id,
            }
        )
    return items


def _make_client(cfg: EndpointConfig, db) -> LLMClient:
    """构造层客户端；有可用的主模型接替目标时才附加 fallback 参数。

    接替是尽力而为的增强：db=None（测试替身）、伪 Session 缺字段或解析
    异常时保持原签名构造，绝不能成为主流程的失败源。
    """
    if db is None:
        return LLMClient(cfg)
    try:
        fallback = resolve_defaults(db)
    except Exception:  # noqa: BLE001 伪 Session/替身没有接替目标
        fallback = None
    if fallback is None:
        return LLMClient(cfg)
    return LLMClient(cfg, fallback_cfg=fallback)


def analyze_episode_layers(
    video,
    db,
    *,
    ep_no=None,
    known_characters: list[dict] | None = None,
    progress=None,
    review_gate=None,
    review_notes: list[dict] | None = None,
    prebuilt_anchors: tuple[list[dict], list[dict] | None] | None = None,
    prebuilt_warnings: list[str] | None = None,
    client_l1=None,
    client_l2=None,
    skip_anchor_review: bool = False,
    l1_executor: ThreadPoolExecutor | None = None,
    abort_event: threading.Event | None = None,
) -> dict:
    """对单集执行 L1→L2 并落盘 cards/l1.json、l2.json。

    单集 analyze_video 与多集 analyze_project 共用这里，避免两份 L1/L2 编排
    漂移；调用方负责是否清空旧卡片。db 与 analyze_video 一致，只用于
    resolve_layer（项目任务传入快照伪 Session）。ep_no 仅项目编排使用。
    known_characters 仅项目编排传入：既用于锚点提取复用项目角色键，也会
    合并进 L1 锚点库补足本集未提取到的角色。返回结果中的 anchors 只含本集
    锚点，供项目层合并注册表；单集调用保持默认参数时行为不变。
    progress/review_gate 由 Worker 注入：前者持续上报明细，后者在开关开启时
    停顿等待人工确认锚点。review_notes 是本集的人工打回意见，透传给 L1 定点修正。

    项目并行模式由主线程预构建锚点并解析客户端：prebuilt_anchors 为
    (本集锚点, L1 锚点)，提供时跳过锚点提取；prebuilt_warnings 是提取阶段的
    告警，按原顺序并入 l1.json；client_l1/client_l2 提供时跳过 resolve_layer，
    保证池线程不触碰快照 Session；skip_anchor_review 表示确认环节已由编排层
    串行完成；l1_executor 让多集共享同一场景并发池；abort_event 用于在其它集
    失败/取消后尽快停止本集，避免被通用异常兜底后继续跑 L2。
    """

    video_id = getattr(video, "id", None)
    if video_id is None:
        raise AnalyzeInputError("视频记录缺少 id，无法定位预处理结果")

    episode, ep = _apply_episode_number(video_id, ep_no)
    # db 可能是快照伪 Session，必须用 get 读取而不是访问真实设置行；
    # 单测会直接传 None，此时按开关关闭处理保持原行为。并行模式下确认
    # 已由主线程完成，不再读取 db，避免池线程访问快照 Session。
    if skip_anchor_review:
        anchor_review = False
    else:
        settings_row = db.get(ModelSettings, 1) if db is not None else None
        anchor_review = bool(getattr(settings_row, "anchor_review", False))
    cards_dir = _work_dir(video_id) / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)

    errors: list[dict] = []
    warnings: list[str] = []
    l1_outcome = L1Outcome()
    episode_card = None
    episode_anchors: list[dict] = []
    l1_anchors: list[dict] | None = None

    # 文本层配置先解析：缺模型配置必须让 API 明确 409，而不是伪装成降级成功。
    if client_l2 is None:
        cfg_l2: EndpointConfig = resolve_layer(cast(Any, db), "L2")
        client_l2 = _make_client(cfg_l2, db)

    try:
        if client_l1 is None:
            cfg_l1: EndpointConfig = resolve_layer(cast(Any, db), "L1")
            client_l1 = LLMClient(cfg_l1)
        if prebuilt_warnings:
            # 锚点提取阶段的告警必须和串行版一样先于 L1 告警落进 l1.json
            warnings.extend(prebuilt_warnings)
        if prebuilt_anchors is not None:
            episode_anchors = list(prebuilt_anchors[0] or [])
            l1_anchors = prebuilt_anchors[1]
        else:
            if progress is not None:
                progress(phase="anchors", message=f"Ep{ep} 提取角色锚点", ep=ep)
            # 锚点库先于 L1：跨场景采样提取一次，失败只记 warning，L1 仍按
            # 项目注册表锚点（若有）或无锚点逻辑继续。
            episode_anchors, l1_anchors = _build_l1_anchors(
                episode,
                client=client_l1,
                video_id=video_id,
                ep=ep,
                warnings=warnings,
                known_characters=known_characters,
            )
        if abort_event is not None and abort_event.is_set():
            raise ReviewAborted()
        if anchor_review and review_gate is not None:
            review_items = _review_anchor_items(
                l1_anchors, known_characters, video_id=video_id
            )
            review_gate.request(
                {
                    "kind": "anchors",
                    "ep": ep,
                    "message": f"Ep{ep} 锚点已生成，等待确认",
                    "anchors": review_items,
                }
            )
            if progress is not None:
                progress(
                    phase="anchors",
                    message=f"Ep{ep} 锚点已确认（{len(review_items)} 个角色）",
                    ep=ep,
                )
        l1_outcome = run_l1(
            episode,
            client=client_l1,
            video_id=video_id,
            cards_dir=cards_dir,
            anchors=l1_anchors,
            review_notes=review_notes,
            on_scene_done=(
                lambda done, total: progress(
                    phase="l1",
                    ep=ep,
                    done=done,
                    total=total,
                    message=f"Ep{ep} · L1 场景 {done}/{total}",
                )
            )
            if progress is not None
            else None,
            executor=l1_executor,
            abort_event=abort_event,
        )
        # 模型对 review 的自评偏保守：单人帧、已知角色同框都会被标红，
        # 人工审核量远超需要。who 全部落在锚点库已知键内的场景由规则直接
        # 免审；只有出现未知/陌生描述（模型认不出的人）才保留人工复核。
        if l1_outcome.cards and l1_anchors:
            known_keys = {
                str(anchor.get("char_key") or "").strip()
                for anchor in l1_anchors
                if isinstance(anchor, dict)
            }
            if known_keys:
                for card in l1_outcome.cards:
                    if card.who and all(
                        str(name).strip() in known_keys for name in card.who
                    ):
                        card.review = False
        # 规则免审后仍标红的卡交给 AI 审核专员再观察一次；复核成功会就地
        # 清除 review，失败则保留标记并转成告警，不影响后续 L2-L4 降级路径。
        flagged = [card for card in l1_outcome.cards if card.review]
        if flagged:
            if progress is not None:
                progress(
                    phase="l1",
                    ep=ep,
                    message=f"Ep{ep} · AI 审核专员复核 {len(flagged)} 张场景卡",
                )
            l1_outcome.cards, resolved, review_warnings = ai_review_l1(
                episode,
                client=client_l1,
                video_id=video_id,
                anchors=l1_anchors,
                cards=l1_outcome.cards,
                abort_event=abort_event,
                executor=l1_executor,
            )
            warnings.extend(review_warnings)
            if progress is not None:
                progress(
                    phase="l1",
                    ep=ep,
                    message=f"Ep{ep} · AI 复核完成（{resolved}/{len(flagged)}）",
                )
    except ConfigurationError:
        raise
    except ReviewAborted:
        # 取消/停止必须中断整条拆解，不能被下面按 L1 降级吞掉后继续跑 L2-L4
        raise
    except CardValidationError as exc:
        errors.append(_error_item("L1", exc))
        l1_outcome = L1Outcome(skipped=True, reason="L1 场景卡校验失败，已按无场景卡降级")
        warnings.append("L1 场景卡输出未通过校验（已重试 1 次），L2 改走台词时间轴")
    except ProviderError as exc:
        errors.append(_error_item("L1", exc))
        l1_outcome = L1Outcome(skipped=True, reason=f"L1 视觉模型调用失败：{exc}")
    except Exception as exc:
        logger.exception("L1 执行异常")
        errors.append(_error_item("L1", exc))
        l1_outcome = L1Outcome(skipped=True, reason=f"L1 执行异常：{exc}")

    warnings.extend(l1_outcome.warnings)
    if progress is not None:
        progress(
            phase="l1",
            message=f"Ep{ep} · L1 完成（{len(l1_outcome.cards)} 张卡）",
            ep=ep,
        )
    _write_json(
        cards_dir / "l1.json",
        {
            "video_id": video_id,
            "ep": ep,
            "cards": [card.model_dump(mode="json") for card in l1_outcome.cards],
            "skipped": l1_outcome.skipped,
            "skip_reason": l1_outcome.reason,
            # 锚点降级告警必须随 L1 产物落盘，否则报告层看不到认人退化的原因。
            "warnings": warnings,
        },
    )
    # 终态落盘后清除 checkpoint：后续重跑要么续用完整 l1.json 的旧行为，要么从新 checkpoint 开始
    clear_l1_checkpoint(cards_dir)

    if abort_event is not None and abort_event.is_set():
        # 其它集已取消/失败：不再发起本集 L2，避免取消后仍产生新卡片
        raise ReviewAborted()
    if progress is not None:
        progress(phase="l2", message=f"Ep{ep} · 生成集卡", ep=ep)
    try:
        episode_card = run_l2(
            episode,
            l1_outcome.cards,
            client=client_l2,
            official_synopsis=_official_synopsis(video),
        )
    except ConfigurationError:
        raise
    except (CardValidationError, ProviderError, L2InputError) as exc:
        errors.append(_error_item("L2", exc))
    except Exception as exc:
        logger.exception("L2 执行异常")
        errors.append(_error_item("L2", exc))

    if progress is not None:
        progress(phase="l2", message=f"Ep{ep} · 集卡完成", ep=ep)

    if episode_card is not None:
        _write_json(cards_dir / "l2.json", episode_card.model_dump(mode="json"))
    else:
        warnings.append("L2 未产出集卡，L3/L4 已跳过")

    return {
        "episode": episode,
        "ep": ep,
        "l1_outcome": l1_outcome,
        "episode_card": episode_card,
        "anchors": episode_anchors or None,
        "l1_anchors": l1_anchors,
        "errors": errors,
        "warnings": warnings,
    }


def analyze_video(
    video, db, *, progress=None, review_gate=None, review_notes=None
) -> dict:
    """对单条视频执行四层拆解，返回汇总 dict 并落盘 cards/*.json。"""

    video_id = getattr(video, "id", None)
    if video_id is None:
        raise AnalyzeInputError("视频记录缺少 id，无法定位预处理结果")

    cards_dir = _work_dir(video_id) / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    _clear_cards(cards_dir)

    layer = analyze_episode_layers(
        video,
        db,
        progress=progress,
        review_gate=review_gate,
        review_notes=review_notes,
    )
    episode = layer["episode"]
    ep = layer["ep"]
    l1_outcome: L1Outcome = layer["l1_outcome"]
    episode_card = layer["episode_card"]
    errors: list[dict] = list(layer["errors"])
    warnings: list[str] = list(layer["warnings"])
    character_names = _character_names(l1_outcome.cards, ep)
    arc_card = None
    show_card = None

    if episode_card is not None:
        try:
            cfg_l3: EndpointConfig = resolve_layer(db, "L3")
            arc_card = run_l3(
                [episode_card],
                client=_make_client(cfg_l3, db),
                character_names=character_names,
            )
        except ConfigurationError:
            raise
        except (CardValidationError, ProviderError) as exc:
            errors.append(_error_item("L3", exc))
        except Exception as exc:
            logger.exception("L3 执行异常")
            errors.append(_error_item("L3", exc))

    if arc_card is not None:
        _write_json(cards_dir / "l3.json", arc_card.model_dump(mode="json"))
    elif episode_card is not None:
        warnings.append("L3 未产出弧卡，L4 已跳过")

    if arc_card is not None and episode_card is not None:
        try:
            cfg_l4: EndpointConfig = resolve_layer(db, "L4")
            show_card = run_l4(
                [arc_card],
                [episode_card],
                client=_make_client(cfg_l4, db),
                data_card=_data_card(video),
                character_names=character_names,
            )
        except ConfigurationError:
            raise
        except (CardValidationError, ProviderError) as exc:
            errors.append(_error_item("L4", exc))
        except Exception as exc:
            logger.exception("L4 执行异常")
            errors.append(_error_item("L4", exc))

    if show_card is not None:
        _write_json(cards_dir / "l4.json", show_card.model_dump(mode="json"))

    partial = bool(show_card.partial) if show_card is not None else True
    summary = {
        "video_id": video_id,
        "ep": ep,
        "coverage_level": episode.get("coverage_level"),
        "l1_count": len(l1_outcome.cards),
        "l2_count": 1 if episode_card is not None else 0,
        "l3_count": 1 if arc_card is not None else 0,
        "l4_count": 1 if show_card is not None else 0,
        "l1_skipped": bool(l1_outcome.skipped),
        "l1_skip_reason": l1_outcome.reason,
        "partial": partial,
        "degraded_l2_dialogue_only": bool(l1_outcome.skipped and episode_card is not None),
        "errors": errors,
        "warnings": warnings,
        "cards_dir": str(cards_dir),
    }
    return summary

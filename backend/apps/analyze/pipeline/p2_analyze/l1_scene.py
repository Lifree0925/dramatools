"""L1 场景卡调用器：多模态逐场景观察。

L1 成本与收益按 coverage_level 分档（开发文档 6.2）：
high 只补首集前 3 场景，mid 只补无台词场景，low 每场景必做。
无帧或视觉模型不可用时返回空列表并标记 l1_skipped，由 L2 走台词降级。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from apps.analyze.pipeline.p2_analyze._llm import chat_card
from apps.analyze.pipeline.p2_analyze.prompts import build_l1_messages
from apps.analyze.pipeline.p2_analyze.provider import ConfigurationError
from apps.analyze.pipeline.p2_analyze.schemas import SceneCard
from core.config import settings
from core.tasks.review_gate import ReviewAborted

logger = logging.getLogger(__name__)

# P1 低字幕场景落 5 帧、普通场景 4 帧（第一场景可能多一张开场联系表）；
# 这里只是异常数据的读取上限，锚点采样仍按全部计划帧取参照图。
MAX_FRAMES_PER_SCENE = 5
# L1 每场景只送首/中/尾 3 帧：P1 的帧已按场景均匀采样，相邻帧信息高度重叠，
# 三帧足以覆盖场景起止与中段变化，少发 1-2 张图直接降低 token 与响应耗时。
MAX_L1_FRAMES_PER_SCENE = 3
# 固定 3 路并发：GLM 在 3 路下稳定，再高容易触发限流；单集场景通常 3-8 个，
# 不做外部配置，避免运行期被调高后拖慢整集或造成 429 重试。
L1_SCENE_WORKERS = 3
HIGH_OPENING_SCENES = 3
MAX_ANCHOR_REFS = 3
# 复核轮必须给出终局结论：若不明确要求「不要再次标红」，模型会沿用首轮
# 的保守自评，导致 review 标记永远无法被清除。
AI_REVIEW_INSTRUCTION = (
    "AI 审核专员复核：这张场景卡此前因角色识别不确定被标红。"
    "请结合锚点库与画面重新确认人物身份：能确认就写入对应角色名；"
    "仍不能确认就保留「未知角色」并简短说明依据。这是最终复核，不要再次标红。"
)


@dataclass
class L1Outcome:
    """L1 执行结果；skipped 用于汇总与报告质量声明。"""

    cards: list[SceneCard] = field(default_factory=list)
    skipped: bool = False
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def _coverage_level(episode: dict) -> str:
    level = str(episode.get("coverage_level") or "").lower()
    if level in {"high", "mid", "low"}:
        return level
    # 老数据缺字段时按 low 判更保守：画面证据是唯一可用证据。
    return "low" if episode.get("low_subtitle") else "high"


def _scene_has_subtitle(scene: dict) -> bool:
    lines = [str(line).strip() for line in scene.get("subtitle") or []]
    return any(lines) or bool(str(scene.get("asr_text") or "").strip())


def select_l1_scenes(episode: dict) -> list[dict]:
    """按 coverage_level 选出需要视觉观察的场景。"""

    scenes = [scene for scene in episode.get("scenes") or [] if isinstance(scene, dict)]
    level = _coverage_level(episode)
    if level == "high":
        return scenes[:HIGH_OPENING_SCENES]
    if level == "mid":
        return [scene for scene in scenes if not _scene_has_subtitle(scene)]
    return scenes


def _skip_reason(episode: dict) -> str:
    level = _coverage_level(episode)
    if level == "high":
        return "高字幕覆盖：无需补开场画面（无可选场景）"
    if level == "mid":
        return "中字幕覆盖：所有场景已有台词，无需 L1 补画面"
    return "无场景可做 L1 观察"


def _image_data_url(data: bytes, suffix: str) -> str:
    mime = "image/png" if suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _select_l1_frame_names(scene: dict) -> list[str]:
    """按首/中/尾取帧名，交给 L1 送模型。

    P1 的均匀采样让中间帧落在场景中段，首尾帧覆盖起止画面；跳过其余相邻帧
    只会减少信息重叠，不会丢掉场景边界或中段变化。第一场景若带开场联系表，
    联系表本身已覆盖开场变化，普通帧只保留首尾，避免挤掉联系表名额。
    """

    names = [Path(str(raw)).name for raw in scene.get("frames") or []]
    names = [name for name in names if name]
    hook_sheet = next((name for name in names if "hook_sheet" in name), None)
    if hook_sheet is not None:
        # 联系表用一张图覆盖开场节奏，普通帧只保留首尾即可覆盖场景边界。
        ordinary = [name for name in names if name != hook_sheet]
        selected = [hook_sheet]
        for candidate in (ordinary[0] if ordinary else "", ordinary[-1] if ordinary else ""):
            if candidate and candidate not in selected:
                selected.append(candidate)
        return selected

    names = names[:MAX_FRAMES_PER_SCENE]
    if len(names) <= MAX_L1_FRAMES_PER_SCENE:
        return names
    middle = len(names) // 2
    selected: list[str] = []
    for index in (0, middle, len(names) - 1):
        if names[index] not in selected:
            selected.append(names[index])
    return selected


def load_scene_frames(
    scene: dict,
    frames_dir: Path,
    *,
    frame_names: list[str] | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """读取场景帧并转 data URL；缺失帧名单独返回，便于汇总告警。

    frame_names 供 L1 传入精简后的帧名；锚点采样不传时保持读取全部计划帧。
    """

    loaded: list[tuple[str, str]] = []
    missing: list[str] = []
    raw_names = frame_names if frame_names is not None else list(scene.get("frames") or [])
    for raw_name in list(raw_names)[:MAX_FRAMES_PER_SCENE]:
        filename = Path(str(raw_name)).name
        path = frames_dir / filename
        if not filename or not path.is_file():
            missing.append(filename)
            continue
        try:
            loaded.append((filename, _image_data_url(path.read_bytes(), path.suffix)))
        except OSError as exc:
            logger.warning("读取帧失败 %s：%s", path, exc)
            missing.append(filename)
    return loaded, missing


def _subtitle_source(episode: dict) -> str | None:
    sources = episode.get("subtitle_sources") or []
    for candidate in ("cc", "ocr", "asr"):
        if candidate in sources:
            return candidate
    return None


def default_frames_dir(video_id) -> Path:
    return settings.data_dir / "work" / str(video_id) / "frames"


def _load_anchor_frames(
    anchors: list[dict], frames_dir: Path
) -> tuple[list[tuple[str, str]], list[str]]:
    """加载锚点参照帧，每个角色最多 1 帧、总量封顶 3 帧以控制 token。

    项目注册表的锚点携带 ref_video_id，参照帧属于来源视频目录；缺该字段
    的本集锚点仍按当前集目录读取。同名帧按先到先得，保证本集锚点优先。
    """

    loaded: list[tuple[str, str]] = []
    missing: list[str] = []
    seen: set[str] = set()
    for anchor in anchors:
        if len(loaded) >= MAX_ANCHOR_REFS:
            break
        if not isinstance(anchor, dict):
            continue
        filename = Path(str(anchor.get("ref_frame") or "")).name
        if not filename or filename in seen:
            continue
        seen.add(filename)
        ref_video_id = anchor.get("ref_video_id")
        if ref_video_id is not None:
            path = default_frames_dir(ref_video_id) / filename
        else:
            path = frames_dir / filename
        if not path.is_file():
            missing.append(filename)
            continue
        try:
            loaded.append((filename, _image_data_url(path.read_bytes(), path.suffix)))
        except OSError as exc:
            logger.warning("读取锚点参照帧失败 %s：%s", path, exc)
            missing.append(filename)
    return loaded, missing


def _run_scene_task(
    index: int,
    client,
    scene_id: str,
    messages: list[dict],
    on_done: Callable[[], None] | None = None,
) -> tuple[int, SceneCard | None, str | None]:
    """工作线程只返回结果元组，不触碰共享 warnings；合并交给主线程。

    单场景的模型/校验/未知异常都收敛成返回值，避免一个场景拖垮整集；
    ReviewAborted 是任务取消、ConfigurationError 是配置缺失，二者必须
    立即上抛让编排层停止，不能被当成普通场景失败降级。
    """

    try:
        # 场景卡是最高频调用，GLM-5.3 默认 max 推理会让单场景拖到分钟级；
        # 120s 内没有响应就重试一次，避免一个场景长时间占住并发池。
        card = chat_card(
            client,
            messages,
            SceneCard,
            context=f"{scene_id} 场景卡",
            reasoning_effort="low",
            timeout=120.0,
            max_retries=1,
        )
        error = None
    except (ReviewAborted, ConfigurationError):
        raise
    except Exception as exc:  # noqa: BLE001 单场景异常隔离，其它场景继续
        card, error = None, str(exc)
    if on_done is not None:
        on_done()
    return index, card, error


def _checkpoint_path(cards_dir: Path) -> Path:
    return cards_dir / "l1.checkpoint.json"


def _write_checkpoint(cards_dir: Path, data: dict) -> None:
    """先写临时文件再原子替换：崩溃时不会留下半截 checkpoint。"""
    path = _checkpoint_path(cards_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _load_checkpoint(
    cards_dir: Path, video_id, ep: int, fingerprint: str, frames_dir: str
) -> tuple[dict[str, SceneCard], list[str]]:
    """加载崩溃续跑的场景卡；任一校验失败整体丢弃，返回 (卡表, 前次告警)。"""
    path = _checkpoint_path(cards_dir)
    if not path.is_file():
        return {}, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}, []
        if raw.get("video_id") != video_id or raw.get("ep") != ep:
            return {}, []
        if raw.get("fingerprint") != fingerprint:
            return {}, []
        # cards_dir 可能被复用（换数据目录/测试），卡片证据帧以帧目录为准
        if raw.get("frames_dir") != frames_dir:
            return {}, []
        saved_warnings = raw.get("warnings")
        cards_raw = raw.get("cards")
        if not isinstance(cards_raw, dict):
            return {}, []
        completed: dict[str, SceneCard] = {}
        for scene_id, value in cards_raw.items():
            completed[str(scene_id)] = SceneCard.model_validate(value)
        warnings = (
            [str(w) for w in saved_warnings]
            if isinstance(saved_warnings, list)
            else []
        )
        return completed, warnings
    except (OSError, ValueError, TypeError):
        # 损坏/版本不符的 checkpoint 不阻断全新拆解
        return {}, []


def clear_l1_checkpoint(cards_dir: Path) -> None:
    _checkpoint_path(cards_dir).unlink(missing_ok=True)


def run_l1(
    episode: dict,
    *,
    client,
    video_id,
    frames_dir: Path | None = None,
    cards_dir: Path | None = None,
    anchors: list[dict] | None = None,
    on_scene_done: Callable[[int, int], None] | None = None,
    review_notes: list[dict] | None = None,
    executor: ThreadPoolExecutor | None = None,
    abort_event: threading.Event | None = None,
) -> L1Outcome:
    """逐场景调用视觉模型；任何「无帧/视觉不可用」都返回 skipped 而不是抛错。

    anchors 为角色锚点库（char_key/desc/ref_frame，项目注册表条目可带
    ref_video_id 指向来源视频）；参照帧缺失只记 warning，不影响该场景原有的
    L1 观察。review_notes 是本集打回意见（[{scene_id, note}]）：命中场景在
    既有消息末尾追加一条意见，未命中场景的消息保持不变。

    帧加载与消息组装先串行完成，再固定 3 路并发调用模型：单场景 40-90 秒
    的思考耗时下，串行跑完一集要 5-7 分钟。完成顺序不保证，但结果按提交
    序号归并，l1.json 的场景顺序与串行版一致。取消（ReviewAborted）时
    立即取消排队场景并把异常抛回，不等正在跑的模型请求结束。

    项目并行模式会把多集的场景任务提交到同一个共享 executor：此时本函数
    只取消自己提交的 future，不关闭共享池；共享池被编排层关闭导致的
    CancelledError/RuntimeError 视为中止，避免被上层误判成单场景失败后
    继续跑 L2。abort_event 由编排层在其它集失败时置位，用于在提交/等待
    边界尽快退出。场景完成即追加写入 l1.checkpoint.json，崩溃后重跑只补缺；
    checkpoint 由 analyze_episode_layers 在 l1.json 落盘后清除。
    """

    scenes = select_l1_scenes(episode)
    if not scenes:
        return L1Outcome(skipped=True, reason=_skip_reason(episode))

    frames_root = Path(frames_dir) if frames_dir is not None else default_frames_dir(video_id)
    cards_dir = Path(cards_dir) if cards_dir is not None else frames_root.parent / "cards"
    try:
        ep = int(episode.get("ep") or 1)
    except (TypeError, ValueError):
        ep = 1
    source = _subtitle_source(episode)
    asr_pending = bool(episode.get("asr_pending_review"))

    notes_by_scene: dict[str, str] = {}
    for note in review_notes or []:
        if not isinstance(note, dict):
            continue
        scene_id = str(note.get("scene_id") or "")
        text = str(note.get("note") or "").strip()
        if scene_id and text:
            notes_by_scene[scene_id] = text

    # 指纹只覆盖场景划分：同样的场景序列才允许复用崩溃前的卡，
    # 预处理重新切场景后旧卡可能对不上画面证据。
    fingerprint = hashlib.sha256(
        json.dumps(
            [
                (
                    str(scene.get("id") or ""),
                    scene.get("start"),
                    scene.get("end"),
                )
                for scene in scenes
                if isinstance(scene, dict)
            ],
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    completed, saved_warnings = _load_checkpoint(
        cards_dir, video_id, ep, fingerprint, str(frames_root)
    )
    # 打回意见命中的场景必须重跑，不能复用崩溃前的旧卡
    for scene_id in notes_by_scene:
        completed.pop(scene_id, None)

    warnings: list[str] = []
    warnings.extend(saved_warnings)
    frames_available = bool(completed)
    anchor_images: list[tuple[str, str]] = []
    if anchors:
        anchor_images, anchor_missing = _load_anchor_frames(anchors, frames_root)
        if anchor_missing:
            warnings.append(f"角色锚点参照帧缺失：{', '.join(anchor_missing)}")
        if not anchor_images:
            # 参照图全部不可用时不能连文字锚点一起丢，否则跨场景认人直接退化
            warnings.append("角色锚点参照帧均不可用，L1 已降级为纯文本锚点")

    # 本地帧读取没有并发收益，先串行完成并保留逐场景缺失告警；
    # 同时让工作线程只做纯模型调用，不共享文件与 warnings 状态。
    prepared: list[tuple[str, list[dict]]] = []
    for scene in scenes:
        scene_id = str(scene.get("id") or "")
        if scene_id in completed:
            continue
        frames, missing = load_scene_frames(
            scene,
            frames_root,
            frame_names=_select_l1_frame_names(scene),
        )
        if missing:
            warnings.append(f"{scene_id} 缺少帧文件：{', '.join(missing)}")
        if not frames:
            warnings.append(f"{scene_id} 无可用帧，已跳过 L1 观察")
            continue
        frames_available = True
        messages = build_l1_messages(
            scene,
            frames,
            ep=ep,
            subtitle_source=source,
            asr_pending_review=asr_pending,
            anchors=anchors or None,
            anchor_frames=anchor_images or None,
        )
        note = notes_by_scene.get(scene_id)
        if note:
            # 意见只追加在最后，避免打乱参照帧/场景帧的既有顺序。
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"人工审核意见：{note}。请重新观察本场景，"
                        "按该意见修正画面描述与人物识别。"
                    ),
                }
            )
        prepared.append((scene_id, messages))

    base = len(completed)
    workers = min(L1_SCENE_WORKERS, len(prepared))
    results: list[tuple[int, SceneCard | None, str | None]] = []
    done_lock = threading.Lock()
    done_count = 0

    def _notify_scene_done() -> None:
        nonlocal done_count
        if on_scene_done is None:
            return
        # 回调可能由多个工作线程同时触发：锁内递增保证 done 准确，
        # 同时把回调串行化，避免调用方拿到乱序或并发的进度事件。
        with done_lock:
            done_count += 1
            on_scene_done(base + done_count, base + len(prepared))

    if abort_event is not None and abort_event.is_set():
        raise ReviewAborted()

    # 共享 executor 由项目编排层创建与关闭；内部池只在本函数内建。
    own_pool = executor is None
    if own_pool and workers <= 1:
        # 单场景（含全部场景无帧）时不承担线程池开销
        for index, (scene_id, messages) in enumerate(prepared):
            _index, card, error = _run_scene_task(
                index, client, scene_id, messages, on_done=_notify_scene_done
            )
            results.append((_index, card, error))
            if card is not None:
                completed[scene_id] = card
                _write_checkpoint(
                    cards_dir,
                    {
                        "video_id": video_id,
                        "ep": ep,
                        "fingerprint": fingerprint,
                        "frames_dir": str(frames_root),
                        "warnings": list(warnings),
                        "cards": {
                            scene_id: card.model_dump(mode="json")
                            for scene_id, card in completed.items()
                        },
                    },
                )
    else:
        started = time.monotonic()
        # 共享同一个 client：LLMClient 每次调用都新建 httpx.Client，
        # 实例上只有只读配置，跨线程复用它不会共享连接或可变状态。
        pool = (
            executor
            if executor is not None
            else ThreadPoolExecutor(max_workers=workers, thread_name_prefix="l1-scene")
        )
        try:
            futures = [
                pool.submit(
                    _run_scene_task,
                    index,
                    client,
                    scene_id,
                    messages,
                    _notify_scene_done,
                )
                for index, (scene_id, messages) in enumerate(prepared)
            ]
        except RuntimeError:
            # 编排层中止时会先关闭共享池；此时提交失败等价于任务中止，
            # 不能按普通 L1 失败降级后继续跑 L2。
            if abort_event is not None and abort_event.is_set():
                raise ReviewAborted() from None
            raise
        try:
            for future in as_completed(futures):
                if abort_event is not None and abort_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise ReviewAborted()
                _index, card, error = future.result()
                results.append((_index, card, error))
                if card is not None:
                    completed[prepared[_index][0]] = card
                    _write_checkpoint(
                        cards_dir,
                        {
                            "video_id": video_id,
                            "ep": ep,
                            "fingerprint": fingerprint,
                            "frames_dir": str(frames_root),
                            "warnings": list(warnings),
                            "cards": {
                                scene_id: card.model_dump(mode="json")
                                for scene_id, card in completed.items()
                            },
                        },
                    )
        except (ReviewAborted, ConfigurationError):
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        except CancelledError:
            # 共享池被关闭时排队场景会以 CancelledError 结束，同样属于
            # 整体中止；转成 ReviewAborted 让编排层跳过本集 L2。
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise ReviewAborted() from None
        except BaseException:
            # 取消/停止时不能等排在后面的场景全部跑完：立即取消未开始的任务，
            # 已发出的模型请求无法中断，但异常要马上抛回编排层。
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            if own_pool:
                pool.shutdown(wait=True)
        logger.info(
            "L1 场景并发完成：场景数=%d（续跑 %d） 并发度=%d 耗时=%.1fs",
            base + len(prepared),
            base,
            workers,
            time.monotonic() - started,
        )

    cards: list[SceneCard] = []
    results_by_id = {
        prepared[index][0]: (card, error) for index, card, error in results
    }
    for scene in scenes:
        scene_id = str(scene.get("id") or "")
        if scene_id in completed:
            cards.append(completed[scene_id])
            continue
        if scene_id not in results_by_id:
            # 无帧场景没有模型调用，也不产出卡
            continue
        card, error = results_by_id[scene_id]
        if card is None:
            # 第一张卡就失败通常意味着端点不支持图片输入或服务不可用；
            # 与串行版一致整体跳过；后续场景失败跳过该场景继续，不中止整集。
            if not cards:
                return L1Outcome(
                    skipped=True,
                    reason=f"L1 视觉模型不可用，已跳过画面分析：{error}",
                    warnings=warnings,
                )
            warnings.append(f"{scene_id} L1 失败已跳过：{error}")
            continue
        cards.append(card)

    if not cards:
        return L1Outcome(
            skipped=True,
            reason="无可用帧，L1 已跳过" if not frames_available else "L1 未产出可用场景卡",
            warnings=warnings,
        )
    return L1Outcome(cards=cards, warnings=warnings)


def ai_review_l1(
    episode: dict,
    *,
    client,
    video_id,
    frames_dir: Path | None = None,
    anchors: list[dict] | None = None,
    cards: list[SceneCard],
    abort_event: threading.Event | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[list[SceneCard], int, list[str]]:
    """由 AI 审核专员重看首轮仍标红的场景卡，返回 (卡片, 成功数, 告警)。

    规则免审后仍有 review 的卡通常是模型认不出的人物；复核轮复用首轮的
    取帧与消息构建方式，只在末尾追加最终复核指令。复核成功的卡强制清除
    review（模型可能仍在卡上标红，但流程已把结论定稿）；失败或帧缺失时
    保留原卡与标记，人工复核入口不会因复核尝试而丢失。
    """

    flagged_indexes = [index for index, card in enumerate(cards) if card.review]
    if not flagged_indexes:
        return cards, 0, []
    if abort_event is not None and abort_event.is_set():
        raise ReviewAborted()

    frames_root = Path(frames_dir) if frames_dir is not None else default_frames_dir(video_id)
    try:
        ep = int(episode.get("ep") or 1)
    except (TypeError, ValueError):
        ep = 1
    source = _subtitle_source(episode)
    asr_pending = bool(episode.get("asr_pending_review"))

    anchor_images: list[tuple[str, str]] = []
    if anchors:
        # 锚点缺帧告警首轮已产出，这里只取可用参照图，避免重复告警。
        anchor_images, _anchor_missing = _load_anchor_frames(anchors, frames_root)

    scenes_by_id = {
        str(scene.get("id") or ""): scene
        for scene in episode.get("scenes") or []
        if isinstance(scene, dict)
    }

    warnings: list[str] = []
    prepared: list[tuple[int, str, list[dict]]] = []
    for index in flagged_indexes:
        card = cards[index]
        scene_id = str(card.scene_id)
        scene = scenes_by_id.get(scene_id)
        if scene is None:
            warnings.append(f"{scene_id} 复核帧缺失，保留人工复核标记")
            continue
        frames, _missing = load_scene_frames(
            scene,
            frames_root,
            frame_names=_select_l1_frame_names(scene),
        )
        if not frames:
            warnings.append(f"{scene_id} 复核帧缺失，保留人工复核标记")
            continue
        messages = build_l1_messages(
            scene,
            frames,
            ep=ep,
            subtitle_source=source,
            asr_pending_review=asr_pending,
            anchors=anchors or None,
            anchor_frames=anchor_images or None,
        )
        messages.append({"role": "user", "content": AI_REVIEW_INSTRUCTION})
        prepared.append((index, scene_id, messages))

    resolved = 0
    if not prepared:
        return cards, resolved, warnings

    workers = min(L1_SCENE_WORKERS, len(prepared))
    results: list[tuple[int, SceneCard | None, str | None]] = []
    # 共享池由项目编排层关闭；只有自建池才在本函数收尾。
    own_pool = executor is None
    if own_pool and workers <= 1:
        # 与 run_l1 一致：单场景不承担线程池开销
        task_index, scene_id, messages = prepared[0]
        results.append(_run_scene_task(task_index, client, scene_id, messages))
    else:
        pool = (
            executor
            if executor is not None
            else ThreadPoolExecutor(max_workers=workers, thread_name_prefix="l1-review")
        )
        try:
            futures = [
                pool.submit(_run_scene_task, index, client, scene_id, messages)
                for index, scene_id, messages in prepared
            ]
        except RuntimeError:
            if abort_event is not None and abort_event.is_set():
                raise ReviewAborted() from None
            raise
        try:
            for future in as_completed(futures):
                if abort_event is not None and abort_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise ReviewAborted()
                results.append(future.result())
        except (ReviewAborted, ConfigurationError):
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        except CancelledError:
            # 共享池被编排层关闭时排队任务会以 CancelledError 结束，
            # 必须转成 ReviewAborted，不能被上层当成单卡复核失败继续跑。
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise ReviewAborted() from None
        except BaseException:
            for pending in futures:
                pending.cancel()
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            if own_pool:
                pool.shutdown(wait=True)

    for index, new_card, error in sorted(results, key=lambda item: item[0]):
        scene_id = str(cards[index].scene_id)
        if error is not None or new_card is None:
            warnings.append(
                f"{scene_id} AI 复核失败，保留人工复核标记：{error or '未返回场景卡'}"
            )
            continue
        # AI 已给出最终结论，即使 who 仍是「未知角色」也必须清标记，
        # 否则复核轮无法真正消化首轮遗留的人工复核量。
        new_card.review = False
        cards[index] = new_card
        resolved += 1

    return cards, resolved, warnings

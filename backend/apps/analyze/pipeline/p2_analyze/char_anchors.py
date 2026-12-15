"""角色锚点库：L1 之前从首场景帧提取跨场景复用的角色键与参照帧。

L1 的 who 在跨场景时容易随服装、角度变化漂移成不同描述性称呼（S8 golden
set 第一轮 85.7% 的错误源于此）。锚点库把「角色键 → 稳定特征 + 参照帧」
固化下来，让 L1 认人靠对照而不是记忆；构建失败只降级为无锚点，不阻断 L1。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apps.analyze.pipeline.p2_analyze._llm import chat_card
from apps.analyze.pipeline.p2_analyze.l1_scene import _image_data_url
from apps.analyze.pipeline.p2_analyze.prompts import build_anchor_messages
from core.config import settings

logger = logging.getLogger(__name__)

ANCHOR_FILENAME = "char_anchors.json"
MAX_ANCHORS = 4
# 只取首场景时，首场景的背影/虚影会让整集锚点库缺角色；改为逐场景采样，
# 8 帧是覆盖度与单次多模态请求成本的折中上限。
MAX_SOURCE_FRAMES = 8
# 已知角色参照图会与本集输入帧同时进入一次多模态请求，角色数封顶 4
# 与固定 char_key 范围一致，避免图片总量失控。
MAX_KNOWN_FRAME_CHARS = 4
# 空数组是模型的「没看到主要角色」回答；首次为空再给一次机会，连续空
# 结果按失败处理并落空缓存（读取侧把空缓存当无缓存，下次仍会重建）。
MAX_ANCHOR_ATTEMPTS = 2
# 过小的框通常是模型把背景或局部纹理误当人物，裁出来只是色块；回退整帧更稳。
MIN_BBOX_SIDE = 0.05
# 人物检测框常贴着发际/下巴，按框外扩一点再裁，避免切掉头发和肩线。
ANCHOR_CROP_PADDING = 0.12
ANCHOR_CROP_QUALITY = 88
# 换装/身份变化让外貌描述产生大量词面差异，而同状态重述通常只是措辞微调。
# 0.62 是在两者之间取的折中阈值：宁可漏记一次状态节点，也不把同状态拆成
# 多段导致参照帧和描述在集与集之间来回跳。
STATE_SIMILARITY_THRESHOLD = 0.62
_CHAR_KEY_PATTERN = re.compile(r"^角色[A-D]$")


class AnchorBuildError(RuntimeError):
    """锚点库缺少可用输入；调用方应记录 warning 并按无锚点继续 L1。"""


def _normalize_bbox(value: Any) -> list[float] | None:
    """把模型给的归一化 bbox 收敛到画面内；无法定位时回退整帧。

    模型会混入像素坐标、越界框、超小噪声框或 NaN，直接裁剪会得到空白
    或错位区域；这里统一裁剪到 [0,1] 并丢弃边长过小的框。
    """

    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x, y, w, h = (float(item) for item in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(item) for item in (x, y, w, h)):
        return None
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    # 只截边长不够：x+w 越界时还要把框收回右/下边界内。
    w = min(max(w, 0.0), 1.0 - x)
    h = min(max(h, 0.0), 1.0 - y)
    if w < MIN_BBOX_SIDE or h < MIN_BBOX_SIDE:
        return None
    return [x, y, w, h]


class AnchorItem(BaseModel):
    """单个角色锚点；char_key 限定固定键，避免模型自由命名。"""

    model_config = ConfigDict(extra="forbid")

    char_key: str = Field(pattern=r"^角色[A-D]$", description="固定角色键，如「角色A」")
    desc: str = Field(min_length=1, description="跨帧稳定的可辨识特征")
    ref_frame: str = Field(min_length=1, description="最清晰的参照帧文件名")
    bbox: list[float] | None = Field(
        default=None,
        description="目标角色在 ref_frame 中的归一化区域 [x, y, w, h]，0-1 比例",
    )

    @field_validator("bbox", mode="before")
    @classmethod
    def _coerce_bbox(cls, value: Any) -> list[float] | None:
        if value is None:
            return None
        return _normalize_bbox(value)


class AnchorLibrary(BaseModel):
    """锚点提取结果。

    GLM 的 json_object 模式可能把要求顶层数组的输出包成 {"anchors": [...]}；
    两种外壳都接受，避免一次可用的提取因包装差异整单丢弃。
    """

    model_config = ConfigDict(extra="ignore")

    anchors: list[AnchorItem] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _accept_top_level_list(cls, value: Any) -> Any:
        if isinstance(value, list):
            return {"anchors": value}
        return value


class ReconcileResult(BaseModel):
    """跨集锚点合并计划。

    模型可能夹带解释字段或把 merges 写成别的形状；这里只要求 merges 是
    对象数组，具体条目的合法性由调用方逐条校验后丢弃，避免一次输出漂移
    让整次归一失败。
    """

    model_config = ConfigDict(extra="ignore")

    merges: list[dict] = Field(default_factory=list)


def anchor_path(video_id) -> Path:
    return settings.data_dir / "work" / str(video_id) / ANCHOR_FILENAME


def registry_path(project_id) -> Path:
    return settings.data_dir / "work" / f"project_{project_id}" / ANCHOR_FILENAME


def _known_signature(
    known_with_frames: list[tuple[str, str, tuple[str, str] | None]], ep: int
) -> str:
    """已知角色上下文签名：换项目或换装节点后，旧缓存不能继续复用。"""

    payload = {
        "ep": ep,
        "known": [
            [char_key, desc, frame[0] if frame else None]
            for char_key, desc, frame in known_with_frames
        ],
    }
    return hashlib.sha1(  # noqa: S324 内容指纹非密码学用途，校验锚点数据是否变化
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _write_anchors(
    path: Path,
    video_id,
    ep: int,
    anchors: list[dict],
    *,
    known_signature: str = "",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "video_id": video_id,
        "ep": ep,
        "anchors": anchors,
        "known_signature": known_signature,
    }
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, path)


def load_cached_anchors(
    video_id, *, expected_signature: str | None = None
) -> list[dict] | None:
    """读取锚点缓存；文件不存在、损坏或项目上下文变化时返回 None 让调用方重建。"""

    path = anchor_path(video_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("角色锚点缓存无法读取，将重新构建 %s：%s", path, exc)
        return None
    # 已知角色列表变化说明该视频被放进了不同的项目上下文（或锚点被
    # 人工修改），旧缓存是按另一套角色键提取的，必须重建。
    if expected_signature is not None and (
        not isinstance(payload, dict)
        or payload.get("known_signature") != expected_signature
    ):
        return None
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        raw_items = payload.get("anchors")
    else:
        return None
    if not isinstance(raw_items, list):
        return None
    try:
        items = [AnchorItem.model_validate(item) for item in raw_items]
    except (TypeError, ValueError):
        logger.warning("角色锚点缓存结构不合法，将重新构建 %s", path)
        return None
    if not items:
        # 旧版把空数组当合法结果落盘，导致后续分析永远跳过锚点提取；
        # 这里把空缓存视为「无缓存」，让本次重新调用模型。
        logger.info("角色锚点缓存为空，视为无缓存并重新构建 %s", path)
        return None
    # 旧缓存没有 bbox，exclude_none 让读取结果保持旧字段集，避免下游
    # 基于完整 dict 比较或序列化的逻辑因多出 bbox=None 而失配。
    return [item.model_dump(mode="json", exclude_none=True) for item in items]


def _project_id_from_registry_path(path: Path):
    """注册表路径形如 work/project_{id}/char_anchors.json，用于补全 project_id。"""

    name = path.parent.name
    prefix = "project_"
    if not name.startswith(prefix):
        return None
    raw = name[len(prefix) :]
    return int(raw) if raw.isdigit() else raw


def _valid_char_key(value: str) -> bool:
    return bool(_CHAR_KEY_PATTERN.fullmatch(value))


def _normalize_state(value: Any) -> dict | None:
    """校验状态节点；缺集号/来源/描述/帧名的条目无法按集定位，直接丢弃。"""

    if not isinstance(value, dict):
        return None
    video_id = value.get("video_id")
    desc = str(value.get("desc") or "").strip()
    ref_frame = Path(str(value.get("ref_frame") or "")).name
    try:
        ep_no = int(cast(Any, value.get("ep_no")))
    except (TypeError, ValueError):
        return None
    if video_id is None or not desc or not ref_frame:
        return None
    return {
        "ep_no": ep_no,
        "video_id": video_id,
        "desc": desc,
        "ref_frame": ref_frame,
    }


def _sorted_states(states: Any) -> list[dict]:
    normalized = [
        state
        for state in (_normalize_state(item) for item in states or [])
        if state is not None
    ]
    normalized.sort(key=lambda state: state["ep_no"])
    return normalized


def _latest_state_desc(entry: dict) -> str:
    """状态变化检测的基线：最新集号节点的描述，无节点时用顶层描述。"""

    states = _sorted_states(entry.get("states"))
    if states:
        return states[-1]["desc"]
    return str(entry.get("desc") or "").strip()


def _write_registry(path: Path, registry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, path)


def load_registry(registry_path: Path) -> dict:
    """读取项目级角色注册表；缺失或损坏时返回空表，不阻断项目拆解。"""

    path = Path(registry_path)
    project_id = _project_id_from_registry_path(path)
    empty = {"project_id": project_id, "characters": []}
    if not path.is_file():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("项目角色注册表无法读取，按空表处理 %s：%s", path, exc)
        return empty
    if not isinstance(payload, dict):
        logger.warning("项目角色注册表结构不合法，按空表处理 %s", path)
        return empty

    raw_project_id = payload.get("project_id")
    if raw_project_id is not None:
        project_id = raw_project_id
    characters: list[dict] = []
    raw_characters = payload.get("characters")
    if not isinstance(raw_characters, list):
        # 更早版本把角色列表存在 anchors 键下；两代格式都读，避免升级后
        # 项目角色键全部丢失。
        raw_characters = payload.get("anchors")
    if not isinstance(raw_characters, list):
        return {"project_id": project_id, "characters": []}
    for item in raw_characters:
        if not isinstance(item, dict):
            continue
        char_key = str(item.get("char_key") or "").strip()
        desc = str(item.get("desc") or "").strip()
        # 注册表可能来自旧版本或被手工编辑；键越界会让模型输出过不了
        # AnchorItem 校验，直接丢弃这些条目比整表失效更安全。
        if not _valid_char_key(char_key) or not desc:
            continue
        appearances: list[dict] = []
        for appearance in item.get("appearances") or []:
            if not isinstance(appearance, dict):
                continue
            video_id = appearance.get("video_id")
            ref_frame = str(appearance.get("ref_frame") or "").strip()
            # ep_no 只用于选最近参照帧，旧数据缺失时仍可用该 appearance；
            # 没有来源 video_id 或帧名则无法跨视频定位，跳过。
            if video_id is None or not ref_frame:
                continue
            appearances.append(
                {
                    "video_id": video_id,
                    "ep_no": appearance.get("ep_no"),
                    "ref_frame": ref_frame,
                }
            )
        if not appearances:
            # 旧版注册表把来源直接挂在角色条目上（无 appearances 列表）。
            legacy_video_id = item.get("video_id")
            legacy_ref_frame = str(item.get("ref_frame") or "").strip()
            if legacy_video_id is not None and legacy_ref_frame:
                appearances.append(
                    {
                        "video_id": legacy_video_id,
                        "ep_no": item.get("ep_no"),
                        "ref_frame": legacy_ref_frame,
                    }
                )
        # 旧注册表没有 states 时不从 appearances 反推：顶层 desc 与参照帧
        # 仍可独立工作，消费端按「无节点回落顶层」处理。
        states = _sorted_states(item.get("states"))
        characters.append(
            {
                "char_key": char_key,
                "desc": desc,
                "appearances": appearances,
                "states": states,
            }
        )
    return {"project_id": project_id, "characters": characters}


def prune_registry_to_videos(registry_path: Path, video_ids: set[int]) -> dict:
    """只保留属于当前项目视频的 appearance/state。

    项目 ID 会被 SQLite 复用；若上一部剧的项目目录没清干净，旧剧角色会
    作为「已知角色」注入新项目锚点提取，造成串人。只保留当前项目的视频
    来源既清理历史残留，也让已从项目移除的视频不再污染角色库。
    """

    path = Path(registry_path)
    registry = load_registry(path)
    if not registry["characters"]:
        return registry
    wanted = {str(video_id) for video_id in video_ids}
    pruned: list[dict] = []
    changed = False
    for item in registry["characters"]:
        appearances = list(item.get("appearances") or [])
        states = list(item.get("states") or [])
        kept_appearances = [
            appearance
            for appearance in appearances
            if str(appearance.get("video_id")) in wanted
        ]
        kept_states = [
            state for state in states if str(state.get("video_id")) in wanted
        ]
        if (
            len(kept_appearances) != len(appearances)
            or len(kept_states) != len(states)
        ):
            changed = True
        if not kept_appearances and not kept_states:
            changed = True
            continue
        entry = dict(item)
        entry["appearances"] = kept_appearances
        entry["states"] = _sorted_states(kept_states)
        if entry["states"]:
            # 顶层描述必须跟随剩余的最新状态，避免引用已剔除的后期造型。
            entry["desc"] = entry["states"][-1]["desc"]
        pruned.append(entry)
    if changed:
        registry["characters"] = pruned
        _write_registry(path, registry)
    return registry


def load_known_characters(
    registry_path: Path, *, ep: int | None = None
) -> list[dict]:
    """取注册表中已有角色（含 appearances/states）注入锚点提取。

    appearances 不进入 prompt 文本，但 resolve_known_frames 要靠它定位
    最近一次参照帧；只返回 char_key/desc 会让跨集换装消歧失去图片依据。
    ep 给定时 desc 取该集之前（含该集）的最新状态，避免拿后期华丽造型的
    描述去拆前期穷苦戏；ep=None 保持只看顶层描述的旧口径。
    """

    registry = load_registry(registry_path)
    characters: list[dict] = []
    for item in registry["characters"]:
        desc = item["desc"]
        state = _latest_state(item, ep)
        if state is not None:
            state_desc = str(state.get("desc") or "").strip()
            if state_desc:
                desc = state_desc
        characters.append(
            {
                "char_key": item["char_key"],
                "desc": desc,
                "appearances": item["appearances"],
                "states": item["states"],
            }
        )
    return characters


def _latest_appearance(appearances: list[dict] | None) -> dict | None:
    """取注册表中集号最大的 appearance；集号缺失时按列表顺序兜底。"""

    latest: dict | None = None
    latest_rank: tuple[bool, int, int] | None = None
    for index, appearance in enumerate(appearances or []):
        if not isinstance(appearance, dict):
            continue
        video_id = appearance.get("video_id")
        ref_frame = Path(str(appearance.get("ref_frame") or "")).name
        if video_id is None or not ref_frame:
            continue
        try:
            ep_no = int(cast(Any, appearance.get("ep_no")))
        except (TypeError, ValueError):
            ep_no = None
        # 合法集号永远优先于缺失集号的条目，避免手工编辑的脏数据抢占参照图
        rank = (ep_no is not None, ep_no if ep_no is not None else -1, index)
        if latest_rank is None or rank > latest_rank:
            latest_rank = rank
            latest = {"video_id": video_id, "ref_frame": ref_frame}
    return latest


def _latest_state(item: dict, ep: int | None) -> dict | None:
    """取角色 ≤ep 的最新状态节点；ep=None 或没有节点时回落最近 appearance。

    ep=None 必须与旧行为一致，调用方不传集号时不引入状态过滤。
    """

    if ep is not None and isinstance(item, dict):
        best: dict | None = None
        for raw in item.get("states") or []:
            state = _normalize_state(raw)
            if state is None or state["ep_no"] > ep:
                continue
            if best is None or state["ep_no"] >= best["ep_no"]:
                best = state
        if best is not None:
            return best
    appearances = item.get("appearances") if isinstance(item, dict) else None
    return _latest_appearance(appearances)


def resolve_known_frames(
    known_characters: list[dict] | None,
    *,
    max_chars: int = MAX_KNOWN_FRAME_CHARS,
    ep: int | None = None,
) -> list[tuple[str, str, tuple[str, str] | None]]:
    """把已知角色解析为 (char_key, desc, (参照帧名, data URL))。

    只靠文本 desc 无法区分换装后的同一人物（项目 1 的 13/14 集男主穿冰球服/
    黑卫衣时被误配），所以把参照帧一并传给锚点提取。ep 给定时优先用该集
    之前的最新状态节点，否则退回最近一次 appearance；参照帧可能已被清理或
    手工改坏，此时保留纯文本条目而不是丢掉角色身份。
    """

    resolved: list[tuple[str, str, tuple[str, str] | None]] = []
    if max_chars <= 0:
        return resolved
    seen: set[str] = set()
    for item in known_characters or []:
        if not isinstance(item, dict):
            continue
        char_key = str(item.get("char_key") or "").strip()
        desc = str(item.get("desc") or "").strip()
        if not char_key or not desc or char_key in seen:
            continue
        seen.add(char_key)
        frame: tuple[str, str] | None = None
        latest = _latest_state(item, ep)
        if latest is not None:
            state_desc = str(latest.get("desc") or "").strip()
            if state_desc:
                desc = state_desc
            path = (
                settings.data_dir
                / "work"
                / str(latest["video_id"])
                / "frames"
                / latest["ref_frame"]
            )
            if path.is_file():
                try:
                    frame = (
                        latest["ref_frame"],
                        _image_data_url(path.read_bytes(), path.suffix),
                    )
                except OSError as exc:
                    logger.warning("读取已知角色参照帧失败 %s：%s", path, exc)
            else:
                logger.info(
                    "已知角色 %s 的参照帧不存在，按纯文本处理：%s", char_key, path
                )
        resolved.append((char_key, desc, frame))
        if len(resolved) >= max_chars:
            break
    return resolved


def known_character_anchors(
    known_characters: list[dict] | None, *, ep: int | None = None
) -> list[dict]:
    """把项目注册表角色转成 L1 锚点条目。

    每个角色取指定集之前最新状态的 video_id/ref_frame：参照帧可能属于
    别的视频目录，L1 读取时必须靠 ref_video_id 跨视频定位。旧注册表没有
    来源信息时只给文字锚点（ref_frame 为空），不阻断 L1 认人。
    """

    anchors: list[dict] = []
    seen: set[str] = set()
    for item in known_characters or []:
        if not isinstance(item, dict):
            continue
        char_key = str(item.get("char_key") or "").strip()
        desc = str(item.get("desc") or "").strip()
        if not _valid_char_key(char_key) or not desc or char_key in seen:
            continue
        seen.add(char_key)
        anchor: dict[str, Any] = {"char_key": char_key, "desc": desc, "ref_frame": ""}
        latest = _latest_state(item, ep)
        if latest is not None:
            state_desc = str(latest.get("desc") or "").strip()
            if state_desc:
                anchor["desc"] = state_desc
            anchor["ref_frame"] = latest["ref_frame"]
            anchor["ref_video_id"] = latest["video_id"]
        anchors.append(anchor)
        if len(anchors) >= MAX_ANCHORS:
            break
    return anchors


def merge_anchor_libraries(
    episode_anchors: list[dict] | None,
    known_characters: list[dict] | None,
) -> list[dict]:
    """合并本集锚点与项目注册表锚点；同 char_key 时本集条目的描述/参照帧优先。

    本集锚点来自当前集画面，换装或年龄变化时比历史注册表更贴近本集外观；
    注册表只补充本集没提取到的角色键，避免续集里主角因样本缺失退化成别名。
    """

    merged: list[dict] = []
    seen: set[str] = set()
    for anchor in episode_anchors or []:
        if not isinstance(anchor, dict):
            continue
        char_key = str(anchor.get("char_key") or "").strip()
        desc = str(anchor.get("desc") or "").strip()
        if not _valid_char_key(char_key) or not desc or char_key in seen:
            continue
        seen.add(char_key)
        merged.append(
            {
                "char_key": char_key,
                "desc": desc,
                "ref_frame": Path(str(anchor.get("ref_frame") or "")).name,
            }
        )
        if len(merged) >= MAX_ANCHORS:
            return merged
    for anchor in known_character_anchors(known_characters):
        if anchor["char_key"] in seen:
            continue
        seen.add(anchor["char_key"])
        merged.append(anchor)
        if len(merged) >= MAX_ANCHORS:
            break
    return merged


def _append_state(
    entry: dict,
    *,
    ep_no,
    video_id,
    desc: str,
    ref_frame: str,
) -> bool:
    """追加状态节点；缺集号/帧名或同 (video_id, ep_no) 已存在时不重复建。"""

    try:
        state_ep = int(ep_no)
    except (TypeError, ValueError):
        return False
    if not ref_frame:
        return False
    states = entry.setdefault("states", [])
    identity = (str(video_id), str(state_ep))
    if any(
        (str(state.get("video_id")), str(state.get("ep_no"))) == identity
        for state in states
        if isinstance(state, dict)
    ):
        return False
    states.append(
        {
            "ep_no": state_ep,
            "video_id": video_id,
            "desc": desc,
            "ref_frame": ref_frame,
        }
    )
    states.sort(key=lambda state: state["ep_no"])
    return True


def merge_into_registry(
    registry_path: Path,
    anchors: list[dict],
    video_id,
    ep_no,
) -> dict:
    """把本集锚点合并进项目注册表，返回合并后的注册表。

    同一 char_key 只追加一次该集 appearance：项目续跑或集级锚点缓存复用
    会重复合并同一集，按 (video_id, ep_no) 去重可避免 appearances 膨胀。
    新角色直接加入；已有角色只有当本集描述与最新状态差异足够大时才记一个
    状态节点并更新顶层描述，避免同一造型在每集被重复记成新状态。
    """

    path = Path(registry_path)
    registry = load_registry(path)
    by_key = {item["char_key"]: item for item in registry["characters"]}
    for anchor in anchors or []:
        if not isinstance(anchor, dict):
            continue
        char_key = str(anchor.get("char_key") or "").strip()
        desc = str(anchor.get("desc") or "").strip()
        ref_frame = Path(str(anchor.get("ref_frame") or "")).name
        if not _valid_char_key(char_key) or not desc:
            continue
        entry = by_key.get(char_key)
        if entry is None:
            entry = {
                "char_key": char_key,
                "desc": desc,
                "appearances": [],
                "states": [],
            }
            registry["characters"].append(entry)
            by_key[char_key] = entry
            _append_state(
                entry,
                ep_no=ep_no,
                video_id=video_id,
                desc=desc,
                ref_frame=ref_frame,
            )
        else:
            seen = {
                (str(item.get("video_id")), str(item.get("ep_no")))
                for item in entry["appearances"]
            }
            if (str(video_id), str(ep_no)) in seen:
                # 同一集重复合并不再跑状态检测：锚点来源相同，结果必然相同，
                # 还能避免手工重跑时把描述差异误判成换装。
                continue
            baseline = _latest_state_desc(entry)
            ratio = (
                SequenceMatcher(None, desc, baseline).ratio() if baseline else 0.0
            )
            if ratio < STATE_SIMILARITY_THRESHOLD:
                _append_state(
                    entry,
                    ep_no=ep_no,
                    video_id=video_id,
                    desc=desc,
                    ref_frame=ref_frame,
                )
                entry["desc"] = desc
        entry["appearances"].append(
            {"video_id": video_id, "ep_no": ep_no, "ref_frame": ref_frame}
        )
    _write_registry(path, registry)
    return registry


_RECONCILE_SYSTEM = """你是 DramaTools 的跨集角色对齐员。输入是同一部剧各集独立提取的角色锚点（角色键 + 外貌描述）。
请找出指向同一人物的角色键并合并：只有描述明确指向同一人（面部、发型、身形等稳定特征一致）时才合并，
不确定的必须保持独立，禁止仅凭服装或猜测合并。
输出 JSON 对象：{"merges": [{"keep_key": "角色A", "keep_desc": "合并后的稳定特征描述", "drop_keys": ["角色B"]}]}。
约束：keep_key 与每个 drop_key 都必须出现在输入中；同一个 drop_key 只能出现一次；
keep_key 不能出现在自己的 drop_keys 里；没有说话角色的集不要编造条目。"""


def _descs_consistent(descs: list[str]) -> bool:
    """同一 char_key 跨集描述应指向同一人；差异过大说明模型把键错配了。

    归一只能做全局键合并；若某个键在不同集已经被分配给不同人物，合并它
    只会把错误扩散到更多集，宁可放弃这次合并。
    """

    unique = list(dict.fromkeys(descs))
    for index, left in enumerate(unique):
        for right in unique[index + 1:]:
            if (
                SequenceMatcher(None, left, right).ratio()
                < STATE_SIMILARITY_THRESHOLD
            ):
                return False
    return True


def _reconcile_renames(
    merges: list[dict],
    desc_by_key: dict[str, str],
    desc_occurrences: dict[str, list[str]] | None = None,
) -> dict[str, dict]:
    """校验并收敛合并计划；非法条目整体丢弃，返回 drop_key → keep 映射。

    模型输出常有重复 drop、自引用或链条式循环（A→B 后又 B→C），逐条校验
    比整单重试更省一次调用：保留合法合并，非法部分退化为不合并。
    """

    occurrences = desc_occurrences or {key: [desc] for key, desc in desc_by_key.items()}
    renames: dict[str, dict] = {}
    dropped: set[str] = set()
    kept: set[str] = set()
    for raw in merges:
        if not isinstance(raw, dict):
            continue
        keep_key = str(raw.get("keep_key") or "").strip()
        if keep_key not in desc_by_key:
            continue
        raw_drops = raw.get("drop_keys")
        if not isinstance(raw_drops, list):
            continue
        drop_keys: list[str] = []
        for value in raw_drops:
            key = str(value or "").strip()
            if key and key not in drop_keys:
                drop_keys.append(key)
        if not drop_keys or keep_key in drop_keys:
            continue
        if any(key not in desc_by_key for key in drop_keys):
            continue
        if any(
            not _descs_consistent(occurrences.get(key, []))
            for key in (keep_key, *drop_keys)
        ):
            # 键本身跨集已不一致，全局改名会把错误角色合并到一起。
            continue
        # keep 已被别的合并丢弃，或 drop 命中已保留的键，都会形成循环/冲突
        if keep_key in dropped or any(key in kept for key in drop_keys):
            continue
        if any(key in dropped for key in drop_keys):
            continue
        keep_desc = str(raw.get("keep_desc") or "").strip() or desc_by_key[keep_key]
        for key in drop_keys:
            renames[key] = {"keep_key": keep_key, "keep_desc": keep_desc}
        dropped.update(drop_keys)
        kept.add(keep_key)
    return renames


def _rename_anchor_list(anchors: list[dict], renames: dict[str, dict]) -> list[dict]:
    """按合并计划重命名单集锚点；同键只保留首条，避免 L1 提示重复。"""

    renamed: list[dict] = []
    seen: set[str] = set()
    for anchor in anchors or []:
        if not isinstance(anchor, dict):
            continue
        char_key = str(anchor.get("char_key") or "").strip()
        if not char_key or char_key in seen:
            continue
        rule = renames.get(char_key)
        target_key = str(rule["keep_key"]) if rule else char_key
        if target_key in seen:
            continue
        seen.add(target_key)
        updated = dict(anchor)
        updated["char_key"] = target_key
        if rule and rule.get("keep_desc"):
            updated["desc"] = rule["keep_desc"]
        renamed.append(updated)
    return renamed


def reconcile_anchors(
    episode_anchor_lists: list[dict],
    client,
) -> dict | None:
    """跨集归一角色锚点，返回每集重命名后的锚点与合并映射。

    输入为 [{"video_id", "ep_no", "anchors": [{"char_key","desc","ref_frame"}]}]。
    返回值形如 {"anchors": {video_id: 重命名后锚点}, "renames": {drop: {keep_key, keep_desc}}}；
    renames 供调用方同步修正注册表与已知角色。任何失败返回 None，由调用方
    退回「各集按原键合并」的串行口径。
    """

    entries = [
        entry
        for entry in episode_anchor_lists or []
        if isinstance(entry, dict) and isinstance(entry.get("anchors"), list)
    ]
    if len(entries) < 2:
        return None
    desc_by_key: dict[str, str] = {}
    desc_occurrences: dict[str, list[str]] = {}
    for entry in entries:
        for anchor in entry["anchors"]:
            if not isinstance(anchor, dict):
                continue
            char_key = str(anchor.get("char_key") or "").strip()
            desc = str(anchor.get("desc") or "").strip()
            if not char_key or not desc:
                continue
            desc_by_key.setdefault(char_key, desc)
            desc_occurrences.setdefault(char_key, []).append(desc)
    if len(desc_by_key) < 2:
        return None

    prompt = [
        {
            "video_id": entry.get("video_id"),
            "ep_no": entry.get("ep_no"),
            "anchors": [
                {
                    "char_key": str(anchor.get("char_key") or "").strip(),
                    "desc": str(anchor.get("desc") or "").strip(),
                }
                for anchor in entry["anchors"]
                if isinstance(anchor, dict)
            ],
        }
        for entry in entries
    ]
    messages = [
        {"role": "system", "content": _RECONCILE_SYSTEM},
        {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
    ]
    try:
        raw = client.chat_json(
            messages,
            ReconcileResult,
            temperature=0.0,
            # 归一失败会退回各集原键，不值得为它长时间卡住整条链路。
            timeout=120.0,
            max_retries=1,
            thinking=False,
            reasoning_effort="low",
        )
        result = (
            raw
            if isinstance(raw, ReconcileResult)
            else ReconcileResult.model_validate(raw)
        )
    except Exception as exc:  # noqa: BLE001 归一只是增益项，失败退回串行口径
        logger.warning("跨集角色锚点归一失败，将按各集原键继续：%s", exc)
        return None

    renames = _reconcile_renames(result.merges, desc_by_key, desc_occurrences)
    return {
        "anchors": {
            entry.get("video_id"): _rename_anchor_list(entry["anchors"], renames)
            for entry in entries
        },
        "renames": renames,
    }


def apply_known_renames(
    known_characters: list[dict] | None, renames: dict[str, dict]
) -> list[dict]:
    """把合并映射同步到已知角色表，供并行 L1 使用同一套角色键。"""

    renamed: list[dict] = []
    seen: set[str] = set()
    for item in known_characters or []:
        if not isinstance(item, dict):
            continue
        char_key = str(item.get("char_key") or "").strip()
        if not char_key:
            continue
        rule = renames.get(char_key)
        target_key = str(rule["keep_key"]) if rule else char_key
        target_desc = (
            (str(rule.get("keep_desc") or "").strip() if rule else "")
            or str(item.get("desc") or "").strip()
        )
        if not target_desc or target_key in seen:
            continue
        seen.add(target_key)
        renamed.append(
            {
                "char_key": target_key,
                "desc": target_desc,
                "appearances": list(item.get("appearances") or []),
                "states": list(item.get("states") or []),
            }
        )
    return renamed


def apply_registry_renames(
    registry_path: Path, renames: dict[str, dict]
) -> dict:
    """按合并映射收敛注册表已有角色键，避免基础集先入库后留下被丢弃的旧键。"""

    path = Path(registry_path)
    registry = load_registry(path)
    if not renames:
        return registry
    merged: dict[str, dict] = {}
    order: list[str] = []
    for item in registry["characters"]:
        char_key = item["char_key"]
        rule = renames.get(char_key)
        target_key = str(rule["keep_key"]) if rule else char_key
        target_desc = (
            (str(rule.get("keep_desc") or "").strip() if rule else "")
            or item["desc"]
        )
        entry = merged.get(target_key)
        if entry is None:
            entry = {
                "char_key": target_key,
                "desc": target_desc,
                "appearances": [],
                "states": [],
            }
            merged[target_key] = entry
            order.append(target_key)
        seen = {
            (str(appearance.get("video_id")), str(appearance.get("ep_no")))
            for appearance in entry["appearances"]
        }
        for appearance in item.get("appearances") or []:
            identity = (
                str(appearance.get("video_id")),
                str(appearance.get("ep_no")),
            )
            if identity in seen:
                continue
            seen.add(identity)
            entry["appearances"].append(appearance)
        seen_states = {
            (str(state.get("video_id")), str(state.get("ep_no")))
            for state in entry["states"]
        }
        for raw_state in item.get("states") or []:
            state = _normalize_state(raw_state)
            if state is None:
                continue
            identity = (str(state["video_id"]), str(state["ep_no"]))
            if identity in seen_states:
                continue
            seen_states.add(identity)
            entry["states"].append(state)
    for entry in merged.values():
        states = _sorted_states(entry["states"])
        entry["states"] = states
        if states:
            # 合并后顶层描述必须跟随集号最大的状态，否则旧键的描述会残留。
            entry["desc"] = states[-1]["desc"]
    registry["characters"] = [merged[key] for key in order]
    _write_registry(path, registry)
    return registry


def _normalize_anchors(items: list[AnchorItem], frame_names: list[str]) -> list[dict]:
    """去重、封顶并修正虚构参照帧；ref_frame 必须能对应真实输入帧。"""

    fallback = frame_names[0] if frame_names else ""
    anchors: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if item.char_key in seen:
            continue
        desc = item.desc.strip()
        if not desc:
            continue
        seen.add(item.char_key)
        bbox = item.bbox
        ref_frame = Path(item.ref_frame).name
        if ref_frame not in frame_names:
            # 模型偶发把相邻场景帧或想象帧名写进 ref_frame；回落到首帧，
            # 至少保证 L1 能拿到一张真实存在的该场景图片。bbox 对应的是
            # 虚构帧，套到回退帧上会裁错人，必须一起丢弃。
            ref_frame = fallback
            bbox = None
        anchor: dict[str, Any] = {
            "char_key": item.char_key,
            "desc": desc,
            "ref_frame": ref_frame,
        }
        if bbox is not None:
            anchor["bbox"] = bbox
        anchors.append(anchor)
        if len(anchors) >= MAX_ANCHORS:
            break
    return anchors


def _anchor_crop_name(char_key: str, ep: int) -> str:
    """裁剪图文件名；视频帧接口只放行 ASCII 文件名，中文角色键会 404。"""

    suffix = char_key[-1] if char_key else "X"
    return f"anchor_{suffix}_ep{ep}.jpg"


def _save_anchor_crop(source: Path, target: Path, bbox: list[float]) -> bool:
    try:
        from PIL import Image
    except ImportError:
        logger.warning("缺少 Pillow，角色锚点参照图回退整帧 %s", source)
        return False

    temp_path = target.with_suffix(target.suffix + ".tmp")
    try:
        with Image.open(source) as image:
            width, height = image.size
            x, y, w, h = bbox
            pad_x = w * ANCHOR_CROP_PADDING
            pad_y = h * ANCHOR_CROP_PADDING
            left = max(0, round((x - pad_x) * width))
            top = max(0, round((y - pad_y) * height))
            right = min(width, round((x + w + pad_x) * width))
            bottom = min(height, round((y + h + pad_y) * height))
            if right - left < 1 or bottom - top < 1:
                raise ValueError("裁剪区域为空")
            target.parent.mkdir(parents=True, exist_ok=True)
            image.convert("RGB").crop((left, top, right, bottom)).save(
                temp_path,
                format="JPEG",
                quality=ANCHOR_CROP_QUALITY,
                optimize=True,
            )
        os.replace(temp_path, target)
    except Exception as exc:  # noqa: BLE001 裁剪失败必须降级，不能中断锚点库
        logger.warning("角色锚点裁剪失败，回退整帧 %s：%s", source, exc)
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        return False
    return True


def _apply_anchor_crops(anchors: list[dict], video_id, ep: int) -> list[dict]:
    """把带 bbox 的参照帧裁成目标角色特写，并让 ref_frame 指向裁剪图。

    原帧常是多人同框，L1 把整帧当参照会认错角色；裁剪图落在同一 frames
    目录，跨集注册表只透传文件名即可复用。任何一步失败都保留原帧。
    """

    frames_dir = settings.data_dir / "work" / str(video_id) / "frames"
    for anchor in anchors:
        bbox = anchor.pop("bbox", None)
        if bbox is None:
            continue
        char_key = str(anchor.get("char_key") or "")
        ref_frame = Path(str(anchor.get("ref_frame") or "")).name
        if not ref_frame:
            continue
        target_name = _anchor_crop_name(char_key, ep)
        if _save_anchor_crop(frames_dir / ref_frame, frames_dir / target_name, bbox):
            anchor["ref_frame"] = target_name
    return anchors


def build_anchors(
    frames: list[tuple[str, str]],
    client,
    *,
    video_id=None,
    ep: int = 1,
    force: bool = False,
    known_characters: list[dict] | None = None,
) -> list[dict]:
    """构建角色锚点库；有缓存直接加载，force=True 时重新调用视觉模型。

    返回 [] 表示连续 MAX_ANCHOR_ATTEMPTS 次都没有提取到主要角色，调用方应按
    无锚点降级，并把降级原因写进 l1.json warnings。空结果会落空缓存，但读取
    侧把空缓存视为无效，下次分析仍会重建。无帧等无法发起提取的情况抛
    AnchorBuildError。known_characters 为项目注册表中的已有角色，用于让
    同一人物跨集沿用原 char_key。
    """

    # 注册表里的参照帧是跨集换装消歧的唯一视觉依据；缺图角色仍以文本身份注入。
    # ep 必须传：否则会取到后续集（甚至旧项目残留）的造型作为参照图。
    known_with_frames = (
        resolve_known_frames(known_characters, ep=ep) if known_characters else []
    )
    known_signature = (
        _known_signature(known_with_frames, ep) if known_with_frames else None
    )
    if video_id is not None and not force:
        cached = load_cached_anchors(
            video_id, expected_signature=known_signature
        )
        if cached is not None:
            return cached

    usable = [
        (name, data_url)
        for name, data_url in frames
        if name and data_url
    ][:MAX_SOURCE_FRAMES]
    if not usable:
        raise AnchorBuildError("无可用帧，无法构建角色锚点库")

    messages = build_anchor_messages(
        usable, ep, known_characters=known_with_frames
    )
    frame_names = [name for name, _url in usable]
    anchors: list[dict] = []
    for attempt in range(1, MAX_ANCHOR_ATTEMPTS + 1):
        library = chat_card(
            client,
            messages,
            AnchorLibrary,
            context="角色锚点库",
            # 锚点请求一次带 8–12 张图，是视觉层最重的一类调用；降档并把
            # 单集重试预算压到 2 次，避免个别请求超时拖住整个锚点阶段。
            reasoning_effort="low",
            timeout=180.0,
            max_retries=1,
        )
        anchors = _normalize_anchors(library.anchors, frame_names)
        if anchors:
            break
        if attempt < MAX_ANCHOR_ATTEMPTS:
            logger.info(
                "角色锚点提取结果为空，重试第 %d 次（最多 %d 次尝试）",
                attempt,
                MAX_ANCHOR_ATTEMPTS,
            )
    if video_id is not None:
        # 先裁剪再落盘：缓存和注册表都应只看到最终参照图，避免 L1 拿到整帧。
        anchors = _apply_anchor_crops(anchors, video_id, ep)
        # 空结果也落盘，让产物可追溯；load_cached_anchors 会把空数组当无效
        # 缓存重新构建，因此不会锁死整集。
        _write_anchors(
            anchor_path(video_id),
            video_id,
            ep,
            anchors,
            known_signature=known_signature or "",
        )
    else:
        # 无 video_id 时无从定位源帧，bbox 只是中间态，不写进返回结果。
        for anchor in anchors:
            anchor.pop("bbox", None)
    if not anchors:
        logger.info(
            "角色锚点连续 %d 次为空，已落空缓存并按无锚点继续", MAX_ANCHOR_ATTEMPTS
        )
    return anchors

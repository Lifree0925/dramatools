#!/usr/bin/env python3
"""审计四层卡片里的证据引用能否回到真实产物。

golden set 的「引用准确率」需要可复核的失败定位；脚本只读 work 产物，
把引用拆成可判定的检查项，结构缺失与引用错误分开统计，避免模型漏字段
时把准确率误算成 0。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FRAME_PATTERN = re.compile(r"[A-Za-z0-9_./\\-]+\.(?:jpe?g|png|webp)", re.IGNORECASE)
# 只认独立的 epN；排除 EP2-S1 这类场景 ID，避免把场景引用算成集号引用。
EP_TOKEN_PATTERN = re.compile(r"\bep(\d+)\b(?!-S\d)", re.IGNORECASE)
EP_TIME_PATTERN = re.compile(
    r"\bep(\d+)\s*(\d+(?:\.\d+)?)\s*(?:[–—~至-]\s*(\d+(?:\.\d+)?))?\s*s?",
    re.IGNORECASE,
)
LAYER_ORDER = ("L1", "L2", "L3", "L4")
# evidence 本身单独按结构化字段校验；frames 是结构化帧列表，避免文本扫描重复计数。
TEXT_SKIP_KEYS = frozenset({"evidence", "frames"})


def _frame_name(value: str) -> str:
    return Path(value.replace("\\", "/")).name


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_time_range(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    start = _as_number(value[0])
    end = _as_number(value[1])
    if start is None or end is None:
        return None
    return start, end


def _read_json(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "文件不存在"
    except (OSError, json.JSONDecodeError) as exc:
        return None, str(exc)


def _iter_strings(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """只取文本字段，供帧名扫描；结构化 evidence 由调用方排除。"""

    if isinstance(value, dict):
        for key, item in value.items():
            if key in TEXT_SKIP_KEYS:
                continue
            child = f"{path}.{key}" if path else str(key)
            yield from _iter_strings(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{path}[{index}]")
    elif isinstance(value, str):
        yield path, value


def _format_eps(eps: set[int] | list[int]) -> str:
    return "{" + ",".join(str(ep) for ep in sorted(eps)) + "}"


@dataclass
class EpisodeView:
    video_id: int
    ep: int
    duration: float | None
    scenes: list[dict[str, Any]] = field(default_factory=list)
    scene_lookup: dict[str, dict[str, Any]] = field(default_factory=dict)
    frame_lookup: dict[str, dict[str, Any]] = field(default_factory=dict)

    def resolve_scene(self, scene_id: str) -> dict[str, Any] | None:
        return self.scene_lookup.get(scene_id)

    def find_frame(self, name: str) -> dict[str, Any] | None:
        return self.frame_lookup.get(_frame_name(name))


def build_episode_view(raw: dict[str, Any], video_id: int, ep: int) -> EpisodeView | None:
    """按项目集号重建场景 ID，兼容 P1 落盘的 EP1-Sn 与卡片里的 EP{ep}-Sn。"""

    scenes_raw = raw.get("scenes")
    if not isinstance(scenes_raw, list):
        return None
    view = EpisodeView(video_id=video_id, ep=ep, duration=_as_number(raw.get("duration")))
    for index, item in enumerate(scenes_raw, start=1):
        if not isinstance(item, dict):
            continue
        literal_id = item.get("id") if isinstance(item.get("id"), str) else ""
        normalized_id = f"EP{ep}-S{index}"
        frames_raw = item.get("frames")
        frames: list[str] = []
        if isinstance(frames_raw, list):
            frames = [name for name in frames_raw if isinstance(name, str) and name]
        scene = {
            "index": index,
            "id": literal_id,
            "normalized_id": normalized_id,
            "frames": frames,
        }
        view.scenes.append(scene)
        if literal_id:
            view.scene_lookup.setdefault(literal_id, scene)
        view.scene_lookup.setdefault(normalized_id, scene)
        for name in frames:
            view.frame_lookup.setdefault(_frame_name(name), scene)
    return view


@dataclass
class ProjectContext:
    project_id: int
    eps: set[int]
    episodes: dict[int, EpisodeView] = field(default_factory=dict)
    frame_index: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def find_frame(self, name: str) -> list[dict[str, Any]]:
        return self.frame_index.get(_frame_name(name), [])


class Auditor:
    def __init__(self, data_dir: Path, project_filter: int | None = None) -> None:
        self.data_dir = data_dir
        self.work_root = data_dir / "work"
        self.project_filter = project_filter
        self.records: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.files_scanned: set[str] = set()
        self.video_project: dict[int, int] = {}
        self.video_ep: dict[int, int] = {}
        self.project_eps: dict[int, dict[int, int]] = {}
        self._raw_episode_cache: dict[int, dict[str, Any] | None] = {}
        self._episode_view_cache: dict[tuple[int, int], EpisodeView | None] = {}
        self._project_cache: dict[int, ProjectContext] = {}
        self._global_ep_videos: dict[int, list[int]] | None = None
        self._load_db_mapping()

    # ---------- 输入加载 ----------

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def _load_db_mapping(self) -> None:
        """项目集号到视频的唯一权威映射在 SQLite；只读打开，失败时退回产物推断。"""

        db_path = self.data_dir / "dramatools.db"
        if not db_path.is_file():
            self._warn("未找到 dramatools.db，项目集号映射按卡片与产物推断")
            return
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as exc:
            self._warn(f"dramatools.db 无法只读打开，项目集号映射按产物推断：{exc}")
            return
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "select name from sqlite_master where type='table'"
                )
            }
            if "videos" in tables:
                columns = {
                    row[1] for row in connection.execute("pragma table_info(videos)")
                }
                if {"id", "project_id", "ep_no"} <= columns:
                    for video_id, project_id, ep_no in connection.execute(
                        "select id, project_id, ep_no from videos"
                    ):
                        video = _as_int(video_id)
                        project = _as_int(project_id)
                        ep = _as_int(ep_no)
                        if video is None or project is None:
                            continue
                        self.video_project[video] = project
                        if ep is not None and ep >= 1:
                            self.video_ep[video] = ep
                            self.project_eps.setdefault(project, {})[ep] = video
                else:
                    self._warn("videos 表缺少 project_id/ep_no，项目集号映射按产物推断")
        except sqlite3.Error as exc:
            self._warn(f"读取 dramatools.db 失败，项目集号映射按产物推断：{exc}")
        finally:
            connection.close()

    def _rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.data_dir).as_posix()
        except ValueError:
            return path.as_posix()

    def _load_raw_episode(self, video_id: int) -> dict[str, Any] | None:
        if video_id in self._raw_episode_cache:
            return self._raw_episode_cache[video_id]
        path = self.work_root / str(video_id) / "episodes.json"
        data, error = _read_json(path)
        if error is not None:
            self._warn(f"{self._rel(path)} 无法读取：{error}")
            data = None
        elif not isinstance(data, dict):
            self._warn(f"{self._rel(path)} 顶层不是对象")
            data = None
        self._raw_episode_cache[video_id] = data
        return data

    def _episode_view(self, video_id: int, ep: int) -> EpisodeView | None:
        key = (video_id, ep)
        if key not in self._episode_view_cache:
            raw = self._load_raw_episode(video_id)
            self._episode_view_cache[key] = (
                build_episode_view(raw, video_id, ep) if raw is not None else None
            )
        return self._episode_view_cache[key]

    def _global_ep_videos_map(self) -> dict[int, list[int]]:
        if self._global_ep_videos is not None:
            return self._global_ep_videos
        mapping: dict[int, list[int]] = defaultdict(list)
        for video_id, ep in self.video_ep.items():
            mapping[ep].append(video_id)
        if not mapping:
            for entry in self._numeric_work_dirs():
                video_id = _as_int(entry.name)
                if video_id is None:
                    continue
                ep = self._infer_ep_from_artifacts(video_id, entry)
                mapping[ep].append(video_id)
        self._global_ep_videos = {
            ep: sorted(set(videos)) for ep, videos in mapping.items()
        }
        return self._global_ep_videos

    def _infer_ep_from_artifacts(self, video_id: int, work_dir: Path) -> int:
        path = work_dir / "cards" / "l1.json"
        if path.is_file():
            data, error = _read_json(path)
            if error is None and isinstance(data, dict):
                ep = _as_int(data.get("ep"))
                if ep is not None and ep >= 1:
                    return ep
        raw = self._load_raw_episode(video_id)
        if raw is not None:
            ep = _as_int(raw.get("ep"))
            if ep is not None and ep >= 1:
                return ep
        return 1

    def _expected_ep(self, video_id: int, l1_payload: dict[str, Any] | None, raw: dict[str, Any]) -> int:
        ep = self.video_ep.get(video_id)
        if ep is not None:
            return ep
        if isinstance(l1_payload, dict):
            ep = _as_int(l1_payload.get("ep"))
            if ep is not None and ep >= 1:
                return ep
        ep = _as_int(raw.get("ep"))
        return ep if ep is not None and ep >= 1 else 1

    def _project_context(self, project_id: int) -> ProjectContext:
        if project_id in self._project_cache:
            return self._project_cache[project_id]
        mapped = dict(self.project_eps.get(project_id) or {})
        eps = set(mapped)
        if not eps:
            eps = set(self._global_ep_videos_map())
            self._warn(
                f"project_{project_id} 缺少数据库集号映射，按全局集号 {_format_eps(eps)} 推断"
            )
        context = ProjectContext(project_id=project_id, eps=eps)
        global_map = self._global_ep_videos_map()
        for ep in sorted(eps):
            video_id = mapped.get(ep)
            if video_id is None:
                candidates = global_map.get(ep) or []
                video_id = candidates[0] if candidates else None
            if video_id is None:
                self._warn(f"project_{project_id} EP{ep} 缺少对应视频产物")
                continue
            view = self._episode_view(video_id, ep)
            if view is None:
                self._warn(f"project_{project_id} EP{ep} 缺少可审计的 episodes.json")
                continue
            context.episodes[ep] = view
            for name, scene in view.frame_lookup.items():
                context.frame_index.setdefault(name, []).append(
                    {"ep": ep, "view": view, "scene": scene}
                )
        self._project_cache[project_id] = context
        return context

    # ---------- 记录与输出 ----------

    def _emit(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        status: str,
        reason: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.records.append(
            {
                "layer": layer,
                "file": file,
                "card_id": card_id,
                "field": field_name,
                "status": status,
                "reason": reason,
                "detail": detail or {},
            }
        )

    def _pass(self, layer: str, file: str, card_id: str, field_name: str, **detail: Any) -> None:
        self._emit(layer, file, card_id, field_name, "pass", detail=detail)

    def _fail(
        self, layer: str, file: str, card_id: str, field_name: str, reason: str, **detail: Any
    ) -> None:
        self._emit(layer, file, card_id, field_name, "fail", reason=reason, detail=detail)

    def _missing(
        self, layer: str, file: str, card_id: str, field_name: str, reason: str, **detail: Any
    ) -> None:
        self._emit(layer, file, card_id, field_name, "missing", reason=reason, detail=detail)

    # ---------- 通用检查 ----------

    def _check_top_ep(
        self, layer: str, file: str, payload: dict[str, Any], expected_ep: int
    ) -> None:
        card_id = f"EP{expected_ep}"
        top_ep = _as_int(payload.get("ep"))
        if top_ep is None:
            self._missing(layer, file, card_id, "ep", "顶层集号缺失或不是整数")
        elif top_ep != expected_ep:
            self._fail(
                layer,
                file,
                card_id,
                "ep",
                f"卡片集号 {top_ep} 与视频项目集号 {expected_ep} 不一致",
            )
        else:
            self._pass(layer, file, card_id, "ep", message=f"集号 {top_ep}")

    def _check_range(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        value: Any,
        duration: float | None,
        locatable: bool = True,
    ) -> None:
        if not locatable:
            self._missing(layer, file, card_id, field_name, "集号无法定位，跳过时间校验")
            return
        time_range = _as_time_range(value)
        if time_range is None:
            self._missing(
                layer, file, card_id, field_name, "时间区间缺失或格式错误（需 [起始, 结束]）"
            )
            return
        if duration is None:
            self._missing(layer, file, card_id, field_name, "缺少该集 duration，无法校验时间")
            return
        start, end = time_range
        if start < 0 or end < start or end > duration:
            self._fail(
                layer,
                file,
                card_id,
                field_name,
                f"区间 [{start}, {end}] 越界（要求 0 <= 起始 <= 结束 <= {duration}）",
            )
        else:
            self._pass(
                layer,
                file,
                card_id,
                field_name,
                message=f"[{start}, {end}] 位于 [0, {duration}]",
            )

    def _check_frame_ref(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        name: str,
        strict_view: EpisodeView | None,
        project_context: ProjectContext | None,
    ) -> None:
        if strict_view is not None:
            scene = strict_view.find_frame(name)
            if scene is None:
                self._fail(
                    layer,
                    file,
                    card_id,
                    field_name,
                    f"帧 {name} 不在 EP{strict_view.ep} 的场景帧列表中",
                )
            else:
                self._pass(
                    layer,
                    file,
                    card_id,
                    field_name,
                    message=f"帧 {name} 属于 {scene['normalized_id']}",
                )
            return
        if project_context is not None:
            owners = project_context.find_frame(name)
            if not owners:
                self._fail(
                    layer,
                    file,
                    card_id,
                    field_name,
                    f"帧 {name} 不在项目 {project_context.project_id} 任一集场景帧列表中",
                )
                return
            owner = owners[0]
            message = (
                f"帧 {name} 属于 EP{owner['ep']} "
                f"{owner['scene']['normalized_id']}"
            )
            if len(owners) > 1:
                message += f"（另有 {len(owners) - 1} 处同名帧）"
            self._pass(layer, file, card_id, field_name, message=message)
            return
        self._missing(layer, file, card_id, field_name, "缺少集产物，无法定位帧")

    def _audit_text_refs(
        self,
        layer: str,
        file: str,
        card_id: str,
        value: Any,
        *,
        base_field: str,
        strict_view: EpisodeView | None = None,
        project_context: ProjectContext | None = None,
    ) -> None:
        for path, text in _iter_strings(value):
            prefix = f"{base_field}.{path}" if path else base_field
            seen_frames: set[str] = set()
            for match in FRAME_PATTERN.finditer(text):
                name = _frame_name(match.group(0))
                if name in seen_frames:
                    continue
                seen_frames.add(name)
                self._check_frame_ref(
                    layer,
                    file,
                    card_id,
                    f"{prefix}#frame",
                    name,
                    strict_view,
                    project_context,
                )
            if project_context is None:
                continue
            seen_eps: set[int] = set()
            for match in EP_TOKEN_PATTERN.finditer(text):
                ep = int(match.group(1))
                if ep in seen_eps:
                    continue
                seen_eps.add(ep)
                self._check_project_ep(
                    layer, file, card_id, f"{prefix}#ep", ep, project_context
                )
            seen_times: set[tuple[int, float, float]] = set()
            for match in EP_TIME_PATTERN.finditer(text):
                ep = int(match.group(1))
                start = float(match.group(2))
                end = float(match.group(3)) if match.group(3) else start
                key = (ep, start, end)
                if key in seen_times:
                    continue
                seen_times.add(key)
                view = project_context.episodes.get(ep)
                self._check_range(
                    layer,
                    file,
                    card_id,
                    f"{prefix}#t",
                    [start, end],
                    view.duration if view is not None else None,
                    locatable=ep in project_context.eps,
                )

    def _check_evidence_strict(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        evidence: Any,
        view: EpisodeView,
        expected_ep: int,
    ) -> None:
        if not isinstance(evidence, dict):
            self._missing(layer, file, card_id, field_name, "evidence 缺失或不是对象")
            return
        ep = _as_int(evidence.get("ep"))
        locatable = False
        if ep is None:
            self._missing(layer, file, card_id, f"{field_name}.ep", "集号缺失或不是整数")
        elif ep != expected_ep:
            # 集号不一致本身是失败，但其余字段仍可对当前视频的产物校验。
            self._fail(
                layer,
                file,
                card_id,
                f"{field_name}.ep",
                f"引用集号 {ep} 与卡片集号 {expected_ep} 不一致",
            )
            locatable = True
        else:
            self._pass(layer, file, card_id, f"{field_name}.ep", message=f"集号 {ep}")
            locatable = True

        self._check_range(
            layer,
            file,
            card_id,
            f"{field_name}.t",
            evidence.get("t"),
            view.duration,
            locatable=locatable,
        )

        frames = evidence.get("frames")
        if frames is None:
            return
        if not isinstance(frames, list):
            self._missing(
                layer, file, card_id, f"{field_name}.frames", "frames 不是数组"
            )
            return
        seen: set[str] = set()
        for index, frame in enumerate(frames):
            frame_field = f"{field_name}.frames[{index}]"
            if not isinstance(frame, str) or not frame.strip():
                self._missing(layer, file, card_id, frame_field, "帧名不是非空字符串")
                continue
            name = _frame_name(frame)
            if name in seen:
                continue
            seen.add(name)
            if not locatable:
                self._missing(layer, file, card_id, frame_field, "集号无法定位，跳过帧校验")
                continue
            scene = view.find_frame(name)
            if scene is None:
                self._fail(
                    layer,
                    file,
                    card_id,
                    frame_field,
                    f"帧 {name} 不在 EP{view.ep} 的场景帧列表中",
                )
            else:
                self._pass(
                    layer,
                    file,
                    card_id,
                    frame_field,
                    message=f"帧 {name} 属于 {scene['normalized_id']}",
                )

    def _check_project_ep(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        ep: Any,
        context: ProjectContext,
    ) -> tuple[bool, int | None]:
        value = _as_int(ep)
        if value is None:
            self._missing(layer, file, card_id, field_name, "集号缺失或不是整数")
            return False, None
        if not context.eps:
            self._missing(layer, file, card_id, field_name, "无法确定项目集号范围")
            return False, value
        if value not in context.eps:
            self._fail(
                layer,
                file,
                card_id,
                field_name,
                f"集号 {value} 不在项目集 {_format_eps(context.eps)} 内",
            )
            return False, value
        view = context.episodes.get(value)
        suffix = (
            f"，时长 {view.duration}s"
            if view is not None and view.duration is not None
            else "，该集产物缺失"
        )
        self._pass(layer, file, card_id, field_name, message=f"集号 {value}{suffix}")
        return True, value

    def _check_project_point(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        value: Any,
        context: ProjectContext,
        ep: int | None,
        ep_ok: bool,
    ) -> None:
        if not ep_ok or ep is None:
            self._missing(layer, file, card_id, field_name, "集号无法定位，跳过时间校验")
            return
        point = _as_number(value)
        if point is None:
            self._missing(layer, file, card_id, field_name, "时间点缺失或不是数字")
            return
        view = context.episodes.get(ep)
        if view is None or view.duration is None:
            self._missing(
                layer, file, card_id, field_name, "缺少该集 episodes.json，无法校验时间"
            )
            return
        if point < 0 or point > view.duration:
            self._fail(
                layer,
                file,
                card_id,
                field_name,
                f"时间点 {point} 越界（要求 0 <= t <= {view.duration}）",
            )
        else:
            self._pass(
                layer,
                file,
                card_id,
                field_name,
                message=f"{point} 位于 [0, {view.duration}]",
            )

    def _check_evidence_project(
        self,
        layer: str,
        file: str,
        card_id: str,
        field_name: str,
        evidence: Any,
        context: ProjectContext,
    ) -> None:
        if not isinstance(evidence, dict):
            self._missing(layer, file, card_id, field_name, "evidence 缺失或不是对象")
            return
        ep_ok, ep = self._check_project_ep(
            layer, file, card_id, f"{field_name}.ep", evidence.get("ep"), context
        )
        view = context.episodes.get(ep) if ep_ok and ep is not None else None
        self._check_range(
            layer,
            file,
            card_id,
            f"{field_name}.t",
            evidence.get("t"),
            view.duration if view is not None else None,
            locatable=ep_ok,
        )
        frames = evidence.get("frames")
        if frames is None:
            return
        if not isinstance(frames, list):
            self._missing(
                layer, file, card_id, f"{field_name}.frames", "frames 不是数组"
            )
            return
        seen: set[str] = set()
        for index, frame in enumerate(frames):
            frame_field = f"{field_name}.frames[{index}]"
            if not isinstance(frame, str) or not frame.strip():
                self._missing(layer, file, card_id, frame_field, "帧名不是非空字符串")
                continue
            name = _frame_name(frame)
            if name in seen:
                continue
            seen.add(name)
            if not ep_ok or ep is None:
                self._missing(layer, file, card_id, frame_field, "集号无法定位，跳过帧校验")
                continue
            if view is None:
                self._missing(
                    layer, file, card_id, frame_field, "缺少该集 episodes.json，无法校验帧"
                )
                continue
            scene = view.find_frame(name)
            if scene is None:
                self._fail(
                    layer,
                    file,
                    card_id,
                    frame_field,
                    f"帧 {name} 不在 EP{ep} 的场景帧列表中",
                )
            else:
                self._pass(
                    layer,
                    file,
                    card_id,
                    frame_field,
                    message=f"帧 {name} 属于 EP{ep} {scene['normalized_id']}",
                )

    # ---------- 分层审计 ----------

    def _audit_l1(
        self, payload: dict[str, Any], file: str, view: EpisodeView, expected_ep: int
    ) -> None:
        self._check_top_ep("L1", file, payload, expected_ep)
        cards = payload.get("cards")
        if not isinstance(cards, list):
            self._missing("L1", file, "-", "cards", "cards 缺失或不是数组")
            return
        if not cards:
            self._missing("L1", file, "-", "cards", "cards 为空")
            return
        for index, card in enumerate(cards):
            if not isinstance(card, dict):
                self._missing("L1", file, f"cards[{index}]", "card", "卡片不是对象")
                continue
            scene_id = card.get("scene_id")
            card_id = (
                scene_id
                if isinstance(scene_id, str) and scene_id.strip()
                else f"cards[{index}]"
            )
            if not isinstance(scene_id, str) or not scene_id.strip():
                self._missing("L1", file, card_id, "scene_id", "场景 ID 缺失")
            else:
                scene = view.resolve_scene(scene_id)
                if scene is None:
                    self._fail(
                        "L1",
                        file,
                        card_id,
                        "scene_id",
                        f"场景 {scene_id} 不在 EP{view.ep} 的场景列表中",
                    )
                else:
                    message = f"场景 {scene['normalized_id']}（第 {scene['index']} 个场景）"
                    if scene_id != scene["normalized_id"]:
                        message += f"，卡片写作 {scene_id}"
                    self._pass("L1", file, card_id, "scene_id", message=message)
            self._check_evidence_strict(
                "L1",
                file,
                card_id,
                "evidence",
                card.get("evidence"),
                view,
                expected_ep,
            )
            self._audit_text_refs(
                "L1", file, card_id, card, base_field="text", strict_view=view
            )

    def _audit_l2(
        self, payload: dict[str, Any], file: str, view: EpisodeView, expected_ep: int
    ) -> None:
        self._check_top_ep("L2", file, payload, expected_ep)
        base_id = f"EP{expected_ep}"
        beat_seqs: set[int] = set()

        beats = payload.get("beats")
        if not isinstance(beats, list):
            self._missing("L2", file, base_id, "beats", "beats 缺失或不是数组")
            beats = []
        elif not beats:
            self._missing("L2", file, base_id, "beats", "beats 为空")

        for index, beat in enumerate(beats):
            if not isinstance(beat, dict):
                self._missing("L2", file, f"{base_id}/beat[{index + 1}]", "beat", "节拍不是对象")
                continue
            seq = _as_int(beat.get("seq"))
            if seq is not None:
                beat_seqs.add(seq)
            beat_id = f"{base_id}/beat[{seq if seq is not None else index + 1}]"

            self._audit_text_refs(
                "L2", file, beat_id, beat, base_field="text", strict_view=view
            )

            scene_refs = beat.get("scene_refs")
            if scene_refs is not None:
                if not isinstance(scene_refs, list):
                    self._missing(
                        "L2", file, beat_id, "scene_refs", "scene_refs 不是数组"
                    )
                else:
                    seen: set[str] = set()
                    for ref_index, ref in enumerate(scene_refs):
                        ref_field = f"scene_refs[{ref_index}]"
                        if not isinstance(ref, str) or not ref.strip():
                            self._missing(
                                "L2", file, beat_id, ref_field, "场景引用不是非空字符串"
                            )
                            continue
                        if ref in seen:
                            continue
                        seen.add(ref)
                        scene = view.resolve_scene(ref)
                        if scene is None:
                            self._fail(
                                "L2",
                                file,
                                beat_id,
                                ref_field,
                                f"场景 {ref} 不在 EP{view.ep} 的场景列表中",
                            )
                        else:
                            self._pass(
                                "L2",
                                file,
                                beat_id,
                                ref_field,
                                message=f"场景 {scene['normalized_id']}",
                            )
            self._check_range(
                "L2", file, beat_id, "t", beat.get("t"), view.duration
            )

        hook = payload.get("ending_hook")
        if not isinstance(hook, dict):
            self._missing("L2", file, base_id, "ending_hook", "ending_hook 缺失或不是对象")
        else:
            self._check_evidence_strict(
                "L2",
                file,
                f"{base_id}/ending_hook",
                "evidence",
                hook.get("evidence"),
                view,
                expected_ep,
            )

        net = payload.get("debt_sugar_net")
        if not isinstance(net, dict):
            self._missing(
                "L2", file, base_id, "debt_sugar_net", "debt_sugar_net 缺失或不是对象"
            )
        else:
            self._check_evidence_strict(
                "L2",
                file,
                f"{base_id}/debt_sugar_net",
                "evidence",
                net.get("evidence"),
                view,
                expected_ep,
            )
            self._audit_text_refs(
                "L2",
                file,
                f"{base_id}/debt_sugar_net",
                net.get("content"),
                base_field="content",
                strict_view=view,
            )

        positions = payload.get("reversal_positions")
        if positions is not None:
            if not isinstance(positions, list):
                self._missing(
                    "L2", file, base_id, "reversal_positions", "reversal_positions 不是数组"
                )
            else:
                for index, position in enumerate(positions):
                    field_name = f"reversal_positions[{index}]"
                    value = _as_int(position)
                    if value is None:
                        self._missing(
                            "L2", file, base_id, field_name, "反转位置不是整数"
                        )
                    elif value not in beat_seqs:
                        self._fail(
                            "L2",
                            file,
                            base_id,
                            field_name,
                            f"节拍 seq {value} 不存在（现有 {_format_eps(beat_seqs)}）",
                        )
                    else:
                        self._pass(
                            "L2", file, base_id, field_name, message=f"节拍 seq {value}"
                        )

    def _audit_l3(
        self, payload: dict[str, Any], file: str, context: ProjectContext
    ) -> None:
        debts = payload.get("debts")
        if debts is not None and not isinstance(debts, list):
            self._missing("L3", file, "-", "debts", "debts 不是数组")
            debts = []
        for index, debt in enumerate(debts or []):
            debt_id = f"debts[{index}]"
            if not isinstance(debt, dict):
                self._missing("L3", file, debt_id, "debt", "债务条目不是对象")
                continue
            established = debt.get("established_at")
            if not isinstance(established, dict):
                self._missing(
                    "L3", file, debt_id, "established_at", "established_at 缺失或不是对象"
                )
            else:
                ep_ok, ep = self._check_project_ep(
                    "L3",
                    file,
                    debt_id,
                    "established_at.ep",
                    established.get("ep"),
                    context,
                )
                self._check_project_point(
                    "L3",
                    file,
                    debt_id,
                    "established_at.t",
                    established.get("t"),
                    context,
                    ep,
                    ep_ok,
                )
            self._audit_text_refs(
                "L3",
                file,
                debt_id,
                debt.get("content"),
                base_field="content",
                project_context=context,
            )
            escalations = debt.get("escalations")
            if escalations is not None and not isinstance(escalations, list):
                self._missing(
                    "L3", file, debt_id, "escalations", "escalations 不是数组"
                )
                escalations = []
            for esc_index, escalation in enumerate(escalations or []):
                esc_id = f"{debt_id}/escalations[{esc_index}]"
                if not isinstance(escalation, dict):
                    self._missing("L3", file, esc_id, "escalation", "加码条目不是对象")
                    continue
                ep_ok, ep = self._check_project_ep(
                    "L3", file, esc_id, "ep", escalation.get("ep"), context
                )
                self._check_project_point(
                    "L3",
                    file,
                    esc_id,
                    "t",
                    escalation.get("t"),
                    context,
                    ep,
                    ep_ok,
                )
                self._audit_text_refs(
                    "L3",
                    file,
                    esc_id,
                    escalation.get("content"),
                    base_field="content",
                    project_context=context,
                )

        gaps = payload.get("info_gaps")
        if gaps is not None and not isinstance(gaps, list):
            self._missing("L3", file, "-", "info_gaps", "info_gaps 不是数组")
            gaps = []
        for index, gap in enumerate(gaps or []):
            gap_id = f"info_gaps[{index}]"
            if not isinstance(gap, dict):
                self._missing("L3", file, gap_id, "info_gap", "信息差条目不是对象")
                continue
            when = gap.get("when")
            if not isinstance(when, dict):
                self._missing("L3", file, gap_id, "when", "when 缺失或不是对象")
            else:
                ep_ok, ep = self._check_project_ep(
                    "L3", file, gap_id, "when.ep", when.get("ep"), context
                )
                self._check_project_point(
                    "L3",
                    file,
                    gap_id,
                    "when.t",
                    when.get("t"),
                    context,
                    ep,
                    ep_ok,
                )
            self._audit_text_refs(
                "L3",
                file,
                gap_id,
                gap.get("who_knows_what"),
                base_field="who_knows_what",
                project_context=context,
            )

        villains = payload.get("villain_escalations")
        if villains is not None and not isinstance(villains, list):
            self._missing(
                "L3", file, "-", "villain_escalations", "villain_escalations 不是数组"
            )
            villains = []
        for index, villain in enumerate(villains or []):
            villain_id = f"villain_escalations[{index}]"
            if not isinstance(villain, dict):
                self._missing("L3", file, villain_id, "villain", "反派加码条目不是对象")
                continue
            ep_ok, ep = self._check_project_ep(
                "L3", file, villain_id, "ep", villain.get("ep"), context
            )
            self._check_project_point(
                "L3", file, villain_id, "t", villain.get("t"), context, ep, ep_ok
            )
            self._audit_text_refs(
                "L3",
                file,
                villain_id,
                villain.get("content"),
                base_field="content",
                project_context=context,
            )

        victories = payload.get("victory_rhythm")
        if victories is not None and not isinstance(victories, list):
            self._missing(
                "L3", file, "-", "victory_rhythm", "victory_rhythm 不是数组"
            )
            victories = []
        for index, victory in enumerate(victories or []):
            victory_id = f"victory_rhythm[{index}]"
            if not isinstance(victory, dict):
                self._missing("L3", file, victory_id, "victory", "小胜条目不是对象")
                continue
            self._check_evidence_project(
                "L3", file, victory_id, "evidence", victory.get("evidence"), context
            )

    def _audit_l4(
        self, payload: dict[str, Any], file: str, context: ProjectContext
    ) -> None:
        engines = payload.get("engines")
        if engines is not None and not isinstance(engines, list):
            self._missing("L4", file, "-", "engines", "engines 不是数组")
            engines = []
        for index, engine in enumerate(engines or []):
            engine_id = f"engines[{index}]"
            if not isinstance(engine, dict):
                self._missing("L4", file, engine_id, "engine", "引擎条目不是对象")
                continue
            evidence_eps = engine.get("evidence_eps")
            if not isinstance(evidence_eps, list) or not evidence_eps:
                self._missing(
                    "L4",
                    file,
                    engine_id,
                    "evidence_eps",
                    "evidence_eps 缺失或为空",
                )
                continue
            seen: set[int] = set()
            for ep_index, ep in enumerate(evidence_eps):
                value = _as_int(ep)
                if value is not None:
                    if value in seen:
                        continue
                    seen.add(value)
                self._check_project_ep(
                    "L4",
                    file,
                    engine_id,
                    f"evidence_eps[{ep_index}]",
                    ep,
                    context,
                )

        hook = payload.get("hook_analysis")
        if not isinstance(hook, dict):
            self._missing("L4", file, "-", "hook_analysis", "hook_analysis 缺失或不是对象")
        else:
            per_episode = hook.get("per_episode")
            if per_episode is not None and not isinstance(per_episode, list):
                self._missing(
                    "L4",
                    file,
                    "hook_analysis",
                    "per_episode",
                    "per_episode 不是数组",
                )
                per_episode = []
            for index, sample in enumerate(per_episode or []):
                sample_id = f"hook_analysis/per_episode[{index}]"
                if not isinstance(sample, dict):
                    self._missing("L4", file, sample_id, "sample", "逐集钩子不是对象")
                    continue
                self._check_project_ep(
                    "L4", file, sample_id, "ep", sample.get("ep"), context
                )
            self._audit_text_refs(
                "L4",
                file,
                "hook_analysis",
                hook.get("intensity_curve_note"),
                base_field="intensity_curve_note",
                project_context=context,
            )

        borrow = payload.get("borrow_checklist")
        if borrow is not None and not isinstance(borrow, list):
            self._missing("L4", file, "-", "borrow_checklist", "borrow_checklist 不是数组")
            borrow = []
        for index, item in enumerate(borrow or []):
            if not isinstance(item, dict):
                self._missing(
                    "L4", file, f"borrow_checklist[{index}]", "item", "借鉴条目不是对象"
                )
                continue
            q_no = _as_int(item.get("q_no"))
            item_id = f"borrow_checklist[q{q_no if q_no is not None else index + 1}]"
            self._check_evidence_project(
                "L4", file, item_id, "evidence", item.get("evidence"), context
            )
            self._audit_text_refs(
                "L4",
                file,
                item_id,
                item,
                base_field="text",
                project_context=context,
            )

    # ---------- 编排 ----------

    def _numeric_work_dirs(self) -> list[Path]:
        if not self.work_root.is_dir():
            return []
        entries = []
        for entry in self.work_root.iterdir():
            if entry.is_dir() and entry.name.isdigit():
                entries.append(entry)
        return sorted(entries, key=lambda item: int(item.name))

    def _project_dirs(self) -> list[tuple[int, Path]]:
        if not self.work_root.is_dir():
            return []
        entries = []
        for entry in self.work_root.iterdir():
            if not entry.is_dir() or not entry.name.startswith("project_"):
                continue
            suffix = entry.name[len("project_") :]
            if suffix.isdigit():
                entries.append((int(suffix), entry))
        return sorted(entries, key=lambda item: item[0])

    def _discover_work_ids(self) -> list[int]:
        ids = [int(entry.name) for entry in self._numeric_work_dirs()]
        if self.project_filter is None:
            return ids
        if self.video_project:
            return [vid for vid in ids if self.video_project.get(vid) == self.project_filter]
        self._warn(
            "缺少数据库视频-项目映射，--project-id 无法过滤 L1/L2，按全部视频审计"
        )
        return ids

    def _load_card_file(self, path: Path, layer: str) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        file = self._rel(path)
        data, error = _read_json(path)
        if error is not None:
            self._missing(layer, file, "-", "file", f"文件无法解析：{error}")
            return None
        if not isinstance(data, dict):
            self._missing(layer, file, "-", "file", "顶层不是对象")
            return None
        self.files_scanned.add(file)
        return data

    def _audit_work(self, video_id: int) -> None:
        work_dir = self.work_root / str(video_id)
        l1_path = work_dir / "cards" / "l1.json"
        l2_path = work_dir / "cards" / "l2.json"
        if not l1_path.is_file() and not l2_path.is_file():
            return
        raw = self._load_raw_episode(video_id)
        if raw is None:
            for layer, path in (("L1", l1_path), ("L2", l2_path)):
                if path.is_file():
                    self._missing(
                        layer,
                        self._rel(path),
                        "-",
                        "episodes.json",
                        "缺少可用的 episodes.json，无法校验引用",
                    )
            return

        l1_payload = self._load_card_file(l1_path, "L1")
        l2_payload = self._load_card_file(l2_path, "L2")
        expected_ep = self._expected_ep(video_id, l1_payload, raw)
        view = build_episode_view(raw, video_id, expected_ep)
        if view is None:
            for layer, payload, path in (
                ("L1", l1_payload, l1_path),
                ("L2", l2_payload, l2_path),
            ):
                if payload is not None:
                    self._missing(
                        layer,
                        self._rel(path),
                        "-",
                        "episodes.json",
                        "scenes 缺失或不是数组",
                    )
            return

        if l1_payload is not None:
            file = self._rel(l1_path)
            try:
                self._audit_l1(l1_payload, file, view, expected_ep)
            except Exception as exc:  # noqa: BLE001 - 单文件异常不应中断整轮审计
                self._missing("L1", file, "-", "file", f"审计异常：{exc}")
                self._warn(f"{file} 审计异常：{exc}")
        if l2_payload is not None:
            file = self._rel(l2_path)
            try:
                self._audit_l2(l2_payload, file, view, expected_ep)
            except Exception as exc:  # noqa: BLE001 - 单文件异常不应中断整轮审计
                self._missing("L2", file, "-", "file", f"审计异常：{exc}")
                self._warn(f"{file} 审计异常：{exc}")

    def _audit_project(self, project_id: int, project_dir: Path) -> None:
        cards_dir = project_dir / "cards"
        l3_path = cards_dir / "l3.json"
        l4_path = cards_dir / "l4.json"
        if not l3_path.is_file() and not l4_path.is_file():
            return
        context = self._project_context(project_id)
        l3_payload = self._load_card_file(l3_path, "L3")
        l4_payload = self._load_card_file(l4_path, "L4")
        if l3_payload is not None:
            file = self._rel(l3_path)
            try:
                self._audit_l3(l3_payload, file, context)
            except Exception as exc:  # noqa: BLE001 - 单文件异常不应中断整轮审计
                self._missing("L3", file, "-", "file", f"审计异常：{exc}")
                self._warn(f"{file} 审计异常：{exc}")
        if l4_payload is not None:
            file = self._rel(l4_path)
            try:
                self._audit_l4(l4_payload, file, context)
            except Exception as exc:  # noqa: BLE001 - 单文件异常不应中断整轮审计
                self._missing("L4", file, "-", "file", f"审计异常：{exc}")
                self._warn(f"{file} 审计异常：{exc}")

    # ---------- 汇总 ----------

    def _stats(self) -> dict[str, Any]:
        layers: dict[str, dict[str, Any]] = {
            layer: {"total": 0, "passed": 0, "failed": 0, "structural_missing": 0}
            for layer in LAYER_ORDER
        }
        for record in self.records:
            bucket = layers.setdefault(
                record["layer"],
                {"total": 0, "passed": 0, "failed": 0, "structural_missing": 0},
            )
            if record["status"] == "missing":
                bucket["structural_missing"] += 1
            else:
                bucket["total"] += 1
                if record["status"] == "pass":
                    bucket["passed"] += 1
                else:
                    bucket["failed"] += 1
        totals = {"total": 0, "passed": 0, "failed": 0, "structural_missing": 0}
        for bucket in layers.values():
            bucket["accuracy"] = (
                round(bucket["passed"] / bucket["total"], 4)
                if bucket["total"]
                else None
            )
            for key in totals:
                totals[key] += bucket[key]
        totals["accuracy"] = (
            round(totals["passed"] / totals["total"], 4) if totals["total"] else None
        )
        return {"layers": layers, "totals": totals}

    def _file_summaries(self) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], dict[str, int]] = defaultdict(
            lambda: {"checks": 0, "passed": 0, "failed": 0, "structural_missing": 0}
        )
        for record in self.records:
            bucket = grouped[(record["layer"], record["file"])]
            if record["status"] == "missing":
                bucket["structural_missing"] += 1
            else:
                bucket["checks"] += 1
                if record["status"] == "pass":
                    bucket["passed"] += 1
                else:
                    bucket["failed"] += 1
        order = {layer: index for index, layer in enumerate(LAYER_ORDER)}
        summaries = [
            {"layer": layer, "file": file, **counts}
            for (layer, file), counts in grouped.items()
        ]
        return sorted(
            summaries,
            key=lambda item: (order.get(item["layer"], len(order)), item["file"]),
        )

    def _write_result(self, stats: dict[str, Any]) -> Path:
        failures = [record for record in self.records if record["status"] == "fail"]
        missing = [record for record in self.records if record["status"] == "missing"]
        generated_at = datetime.now(UTC).isoformat(timespec="seconds")
        payload = {
            "generated_at": generated_at,
            "data_dir": self.data_dir.as_posix(),
            "project_id": self.project_filter,
            "scope": {
                "time_refs": (
                    "结构化字段：evidence.t、beat.t、established_at.t、when.t、"
                    "escalation.t、villain_escalation.t；"
                    "L3/L4 自由文本中的 epN 时间/区间"
                ),
                "frame_refs": (
                    "结构化 evidence.frames + 自由文本中的 .jpg/.jpeg/.png/.webp 帧名"
                ),
                "ep_refs": (
                    "结构化字段：evidence.ep、beat scene_refs、卡片 ep、各账本 ep；"
                    "L3/L4 自由文本中的独立 epN"
                ),
                "accuracy": "通过 / (通过 + 失败)；结构缺失不计入分母",
            },
            "layers": stats["layers"],
            "totals": stats["totals"],
            "files": self._file_summaries(),
            "scanned_card_files": sorted(self.files_scanned),
            "failures": failures,
            "structural_missing": missing,
            "warnings": self.warnings,
        }
        output = self.work_root / "audit_evidence.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = output.with_name(output.name + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(output)
        return output

    @staticmethod
    def _pct(accuracy: float | None) -> str:
        return f"{accuracy * 100:.1f}%" if accuracy is not None else "n/a"

    def _print_records(self, quiet: bool) -> int:
        labels = {"pass": "PASS", "fail": "FAIL", "missing": "MISS"}
        suppressed = 0
        for record in self.records:
            if quiet and record["status"] == "pass":
                suppressed += 1
                continue
            message = (
                record["detail"].get("message", "OK")
                if record["status"] == "pass"
                else record["reason"]
            )
            print(
                f"[{labels[record['status']]}] {record['layer']} {record['file']} | "
                f"{record['card_id']} | {record['field']} | {message}"
            )
        if suppressed:
            print(f"... 已省略 {suppressed} 条 PASS（--quiet）")
        return suppressed

    def _print_summary(self, stats: dict[str, Any], output: Path) -> None:
        print()
        print("=" * 78)
        print("审计汇总（准确率 = 通过 / 已校验引用；结构缺失不计入分母）")
        print(
            f"{'层':<4}{'引用':>8}{'通过':>8}{'失败':>8}{'结构缺失':>10}{'准确率':>10}"
        )
        for layer in LAYER_ORDER:
            bucket = stats["layers"][layer]
            print(
                f"{layer:<4}{bucket['total']:>8}{bucket['passed']:>8}"
                f"{bucket['failed']:>8}{bucket['structural_missing']:>10}"
                f"{self._pct(bucket['accuracy']):>10}"
            )
        totals = stats["totals"]
        print("-" * 78)
        print(
            f"{'ALL':<4}{totals['total']:>8}{totals['passed']:>8}"
            f"{totals['failed']:>8}{totals['structural_missing']:>10}"
            f"{self._pct(totals['accuracy']):>10}"
        )

        failures = [record for record in self.records if record["status"] == "fail"]
        print(f"\n失败明细（{len(failures)}）")
        if failures:
            for index, record in enumerate(failures, start=1):
                print(
                    f"{index}. {record['layer']} {record['file']} | "
                    f"{record['card_id']} | {record['field']} | {record['reason']}"
                )
        else:
            print("无")

        missing = [record for record in self.records if record["status"] == "missing"]
        if missing:
            print(f"\n结构缺失（{len(missing)}，已跳过，不计入准确率）")
            for index, record in enumerate(missing, start=1):
                print(
                    f"{index}. {record['layer']} {record['file']} | "
                    f"{record['card_id']} | {record['field']} | {record['reason']}"
                )

        if self.warnings:
            print(f"\n警告（{len(self.warnings)}）")
            for warning in self.warnings:
                print(f"- {warning}")

        print(f"\n结果已写入: {output}")

    def run(self, quiet: bool = False) -> int:
        if not self.work_root.is_dir():
            print(f"work 目录不存在: {self.work_root}", file=sys.stderr)
            return 2

        for video_id in self._discover_work_ids():
            self._audit_work(video_id)

        project_dirs = self._project_dirs()
        if self.project_filter is not None:
            present = {project_id for project_id, _ in project_dirs}
            if self.project_filter not in present:
                self._warn(
                    f"project_{self.project_filter} 目录不存在，仅审计可定位的 L1/L2"
                )
        for project_id, project_dir in project_dirs:
            if self.project_filter is not None and project_id != self.project_filter:
                continue
            self._audit_project(project_id, project_dir)

        stats = self._stats()
        output = self._write_result(stats)
        self._print_records(quiet)
        self._print_summary(stats, output)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="审计 L1-L4 卡片证据引用是否能在产物中回溯"
    )
    parser.add_argument(
        "--data-dir",
        default="~/.local/share/dramatools",
        help="DramaTools 数据目录（默认 ~/.local/share/dramatools）",
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=None,
        help="只审计指定项目（work/project_{id} 及其视频的 L1/L2）",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="不打印逐条 PASS，仅打印失败/缺失与汇总",
    )
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser()
    if not data_dir.is_dir():
        print(f"数据目录不存在: {data_dir}", file=sys.stderr)
        return 2
    auditor = Auditor(data_dir.resolve(), args.project_id)
    return auditor.run(quiet=args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())

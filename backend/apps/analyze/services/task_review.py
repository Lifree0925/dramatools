"""按拆解次数固定审核输入，报告只能消费人工确认的版本。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from apps.analyze.models.project import Project
from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from core.config import settings
from core.models.task import Task


def _json(path: Path) -> dict:
    if not path.is_file():
        return {}
    result = json.loads(path.read_text(encoding="utf-8"))
    return result if isinstance(result, dict) else {}


def _freeze(source: Path) -> str | None:
    if not source.is_file():
        return None
    # 不同任务共用内容相同的文件；工作目录重跑覆盖帧时，历史审核仍指向原件。
    folder = settings.data_dir / "review_media"
    folder.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
        tmp = Path(out.name)
        try:
            digest = hashlib.sha256()
            with source.open("rb") as handle:
                while block := handle.read(1024 * 1024):
                    digest.update(block)
                    out.write(block)
            out.close()
            name = digest.hexdigest()
            if not (folder / name).exists():
                os.replace(tmp, folder / name)
            return name
        finally:
            out.close()
            tmp.unlink(missing_ok=True)


def _collect_media_blobs(data: object) -> set[str]:
    """从审核材料或报告证据中收集 review_media 引用（结构同 media 字段）。"""
    blobs: set[str] = set()
    if not isinstance(data, dict):
        return blobs
    media = data.get("media")
    if not isinstance(media, dict):
        return blobs
    for assets in media.values():
        if not isinstance(assets, dict):
            continue
        frames = assets.get("frames")
        if isinstance(frames, dict):
            blobs.update(name for name in frames.values() if isinstance(name, str))
        video = assets.get("video")
        if isinstance(video, str):
            blobs.add(video)
    return blobs


def prune_review_media(db: Session, max_age: float = 600.0) -> int:
    """删除无任何任务/报告引用的冻结素材，返回删除数量。

    内容寻址文件可被多个任务共享，只能整体扫描引用集；mtime 宽限期
    避免误删 Worker 线程刚冻结、review_json 尚未落库的文件。
    """
    folder = settings.data_dir / "review_media"
    if not folder.is_dir():
        return 0
    referenced: set[str] = set()
    # 只在 SQL 层取出 media 子树再解析：review_json 可能很大，整行反序列化
    # 会随任务数线性放大删除操作的耗时
    for (raw,) in db.execute(
        select(func.json_extract(Task.review_json, "$.media")).where(
            Task.review_json.is_not(None)
        )
    ):
        if raw:
            try:
                referenced |= _collect_media_blobs(json.loads(raw))
            except ValueError:
                continue
    for (raw,) in db.execute(
        select(Show.report_json["review_evidence"].as_string()).where(
            Show.report_json["review_evidence"].is_not(None)
        )
    ):
        try:
            referenced |= _collect_media_blobs(json.loads(raw))
        except (TypeError, ValueError):
            # 历史脏数据不阻断清理
            continue
    cutoff = time.time() - max_age
    removed = 0
    for path in folder.iterdir():
        if not path.is_file() or path.name in referenced:
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
            path.unlink()
            removed += 1
        except OSError:
            # Windows 上文件可能正被 FileResponse 流式读取，删不掉就留给下次
            continue
    return removed


def _initial_status(layer: str, value: dict) -> str:
    """只把识别存疑的 L1 场景卡留给人工，单角色已知场景直接通过。"""
    if layer != "L1":
        return "confirmed"
    who = value.get("who")
    on_screen_text = value.get("on_screen_text")
    conflict = (
        isinstance(on_screen_text, dict)
        and on_screen_text.get("conflict_with_dialog") is True
    )
    # 人物为空时无法从画面判断谁在场，仍需人工确认。
    unknown = not isinstance(who, (list, tuple)) or any(
        "未知角色" in str(name) for name in (who or [])
    )
    risky = unknown or not who or len(who) >= 2 or conflict
    return "pending" if risky else "confirmed"


def _add_item(items, layer, value, *, video_id=None, ep=None):
    if not isinstance(value, dict):
        return
    evidence = value.get("evidence", {})
    if layer == "L2":
        evidence = value.get("ending_hook", {}).get("evidence", {})
    label = {
        "L1": value.get("scene_id"),
        "L2": f"EP{ep} 集卡",
        "L3": "情绪债与信息差",
        "L4": "全剧引擎与借鉴清单",
    }[layer]
    items.append({
        "id": f"{layer}-{len(items) + 1}", "layer": layer,
        "label": label or layer,
        "video_id": video_id, "ep": ep, "original": value, "value": value,
        "status": _initial_status(layer, value),
        "t": evidence.get("t", []), "frames": evidence.get("frames", []),
    })


def _anchors(folder, video, registry):
    local = _json(folder / "char_anchors.json").get("anchors", [])
    anchors = {}
    for anchor in local:
        if not isinstance(anchor, dict) or not anchor.get("char_key") or not anchor.get("ref_frame"):
            continue
        anchors[anchor["char_key"]] = {
            "frame": anchor["ref_frame"],
            "desc": str(anchor.get("desc") or ""),
        }
    registry_desc = {
        character.get("char_key"): str(character.get("desc") or "")
        for character in registry.get("characters", [])
        if isinstance(character, dict) and character.get("char_key")
    }
    for character in registry.get("characters", []):
        for reference in character.get("appearances", []):
            if reference.get("video_id") == video.id and reference.get("ref_frame"):
                anchors.setdefault(character["char_key"], {"frame": reference["ref_frame"], "desc": ""})
    return [
        {
            "char_key": key,
            "frame": entry["frame"],
            "desc": entry["desc"] or registry_desc.get(key, ""),
        }
        for key, entry in anchors.items()
    ]


def prepare_review(task: Task, db: Session) -> None:
    legacy_id = (task.review_json or {}).get("legacy_show_id")
    legacy = db.get(Show, legacy_id) if legacy_id else None
    stored = (legacy.report_json or {}).get("cards", {}) if legacy else {}
    project = db.get(Project, task.project_id) if task.project_id else None
    video = db.get(Video, task.video_id) if task.video_id else None
    videos = [video] if video else []
    if project:
        videos = list(db.scalars(
            select(Video).where(Video.project_id == project.id).order_by(Video.ep_no, Video.id)
        ))
    work = settings.data_dir / "work"
    project_dir = work / f"project_{task.project_id}"
    # 渲染/入库链含 docx 与模板引擎，延迟到审阅路径再导入
    from apps.analyze.pipeline.p3_render.render import load_cards

    disk = {v.id: load_cards(work / str(v.id) / "cards") for v in videos}
    by_id = {v.id: v for v in videos}
    historical_l2 = stored.get("l2", [])
    if legacy:
        # 历史整剧只存了集卡。仅在集卡内容唯一匹配时关联场景，避免集序调整后串集。
        episodes = []
        for l2 in historical_l2 if isinstance(historical_l2, list) else [historical_l2]:
            matches = [vid for vid, cards in disk.items() if cards.get("l2") == l2]
            vid = task.video_id or (matches[0] if len(matches) == 1 else None)
            if task.video_id:
                l1 = stored.get("l1")
            elif vid is not None:
                l1 = disk.get(vid, {}).get("l1")
            else:
                # 无 video_id 且集卡未唯一匹配时定位不到场景卡，与磁盘缺失同义
                l1 = None
            episodes.append((vid, l1 or {}, l2))
    else:
        episodes = [(vid, cards.get("l1", {}), cards.get("l2")) for vid, cards in disk.items()]
    items = []
    media = {}
    sources = set()
    episode_info = []
    for vid, l1, l2 in episodes:
        if not l2:
            # 内容过滤或数据缺失导致个别集无集卡：跳过该集进审核，
            # 报告由 L4 的 partial 标记体现，其余集正常审核入库。
            continue
        ep = l2.get("ep")
        for scene in l1.get("cards", []):
            _add_item(items, "L1", scene, video_id=vid, ep=ep)
        _add_item(items, "L2", l2, video_id=vid, ep=ep)
        if vid not in by_id:
            continue
        v = by_id[vid]
        folder = work / str(vid)
        info = _json(folder / "episodes.json")
        episode_info.append(info)
        sources.update(info.get("subtitle_sources", []))
        registry = _json(work / f"project_{v.project_id}" / "char_anchors.json") if v.project_id else {}
        anchors = _anchors(folder, v, registry)
        names = {f for item in items if item["video_id"] == vid for f in item["frames"]}
        names.update(a["frame"] for a in anchors)
        frozen = {}
        for name in names:
            if not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".jpg"):
                continue
            blob = _freeze(folder / "frames" / name)
            if blob:
                frozen[name] = blob
        movie_path = Path(v.file_path) if v.file_path else None
        media[str(vid)] = {
            "frames": frozen,
            "video": _freeze(movie_path) if movie_path else None,
            "video_type": "video/webm" if movie_path and movie_path.suffix.lower() == ".webm" else "video/mp4",
            "anchors": [
                {**anchor, "confirmed": anchor.get("confirmed") is True}
                for anchor in anchors if anchor["frame"] in frozen
            ],
        }
    if legacy:
        aggregate = stored
    elif project:
        aggregate = load_cards(project_dir / "cards")
    elif task.video_id is not None:
        aggregate = disk.get(task.video_id, {})
    else:
        aggregate = {}
    for layer in ("l3", "l4"):
        _add_item(items, layer.upper(), aggregate.get(layer))
    if not items:
        raise ValueError("历史报告缺少可审核的卡片")
    subject = project or video
    if legacy:
        title = legacy.title
    elif subject is not None:
        title = subject.title
    else:
        # 标题是审核材料必填字段；无项目/来源视频时历史材料无法恢复
        raise ValueError("任务缺少项目或来源视频")
    meta = dict(legacy.meta_json or {}) if legacy else dict(getattr(subject, "meta_json", {}) or {})
    meta.update(title=title, ep_count=len(episodes), total_episodes=len(episodes),
                subtitle_sources=sorted(sources), frame_observed=any(i["layer"] == "L1" for i in items))
    if video:
        meta["duration_s"] = video.duration_s
        if episode_info:
            meta.update({k: episode_info[0][k] for k in ("coverage_level", "asr_pending_review", "asr_missing", "ep") if k in episode_info[0]})
    elif episode_info:
        meta.update(asr_missing=all(i.get("asr_missing") for i in episode_info),
                    asr_pending_review=any(i.get("asr_pending_review") for i in episode_info))
    task.review_json = {
        "revision": 1,
        "legacy_show_id": legacy_id,
        "project": project is not None or bool(legacy and isinstance(stored.get("l2"), list)),
        "title": title,
        "meta": meta,
        "items": items,
        "media": media,
        "anchor_names": {},
    }


def review_output(task: Task, show_id=None):
    data = task.review_json
    # 调用方已保证审核材料存在，isinstance 仅为类型收窄，空分支运行期不可达
    if not isinstance(data, dict):
        raise HTTPException(409, "本次任务尚无审核材料")
    items = []
    for item in data["items"]:
        assets = data["media"].get(str(item["video_id"]), {})
        anchors = [{**anchor, "desc": anchor.get("desc") or "",
                    "confirmed": anchor.get("confirmed") is True}
                   for anchor in assets.get("anchors", [])]
        items.append({**item, "anchors": anchors, "media": bool(assets.get("video")),
                      "frames": [name for name in item["frames"] if name in assets.get("frames", {})]})
    anchor_names = data.get("anchor_names")
    return {"task_id": task.id, "title": data["title"], "revision": data["revision"], "legacy": bool(data.get("legacy_show_id")),
            "approved": task.status == "done", "show_id": show_id,
            "anchor_names": dict(anchor_names) if isinstance(anchor_names, dict) else {},
            "items": items}


def _replace_anchor_names(value, names: dict[str, str]):
    """发布前把角色键替换成用户改定的显示名。"""
    if isinstance(value, str):
        # 长键先替换，避免「角色A10」被「角色A」截断。
        for key in sorted(names, key=len, reverse=True):
            value = value.replace(key, names[key])
        return value
    if isinstance(value, list):
        return [_replace_anchor_names(item, names) for item in value]
    if isinstance(value, dict):
        return {key: _replace_anchor_names(item, names) for key, item in value.items()}
    return value


def save_revision(db: Session, task: Task, revision: int, data: dict) -> None:
    """以 revision 做乐观锁写回审核材料，避免并发审核互相覆盖。"""
    data["revision"] = revision + 1
    result = db.execute(
        update(Task)
        .where(
            Task.id == task.id,
            Task.status == "waiting",
            Task.stage == "awaiting_report_review",
            Task.review_json["revision"].as_integer() == revision,
        )
        .values(review_json=data)
        .execution_options(synchronize_session=False)
    )
    # SQLAlchemy 标注把 Session.execute 对 DML 的返回统一标成 Result，实际是 CursorResult
    if not isinstance(result, CursorResult):
        raise TypeError("条件更新返回了意外的结果类型")
    if not result.rowcount:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    db.refresh(task)


def publish(db: Session, task: Task, revision: int) -> Show:
    """发布审核结果并落库；调用方需保证审核材料中没有 pending 项。"""
    data = deepcopy(task.review_json)
    # 发布前审核材料必须存在，防御仅为类型收窄，空分支运行期不可达
    if not isinstance(data, dict):
        raise HTTPException(409, "本次任务尚无审核材料")
    if not data["items"] or any(i["status"] == "pending" for i in data["items"]):
        raise HTTPException(409, "请先完成每张卡的人工审核")
    save_revision(db, task, revision, data)
    show = publish_review(task, db)
    show.task_id = None
    show.review_task_id = task.id
    report = show.report_json
    # build_show 一定会写入 report_json，防御仅为类型收窄
    if not isinstance(report, dict):
        raise HTTPException(500, "正式报告数据缺失")
    show.report_json = {
        **report,
        "review_evidence": {
            "media": data["media"],
            "items": {
                item["id"]: {"video_id": item["video_id"], "frames": item["frames"]}
                for item in data["items"]
            },
        },
    }
    if task.project_id:
        project = db.get(Project, task.project_id)
        if project:
            project.status = "done"
    # 审核通过后保留任务作为拆解工作记录，正式报告用 review_task_id 反查。
    task.status = "done"
    task.stage = "done"
    task.progress = 100
    task.review_json = None
    task.repair_json = {}
    task.archived = False
    task.updated_at = func.now()
    db.commit()
    return show


def publish_review(task: Task, db: Session) -> Show:
    data = task.review_json
    # 调用方已保证审核材料存在，isinstance 仅为类型收窄，空分支运行期不可达
    if not isinstance(data, dict):
        raise HTTPException(409, "本次任务尚无审核材料")
    items = data["items"]
    raw_names = data.get("anchor_names")
    names = {
        key: name
        for key, name in (raw_names.items() if isinstance(raw_names, dict) else [])
        if isinstance(key, str) and key and isinstance(name, str) and name
    }
    cards = {}
    for layer in ("L1", "L2", "L3", "L4"):
        values = [
            _replace_anchor_names(i["value"], names) if names else i["value"]
            for i in items if i["layer"] == layer
        ]
        if not values:
            continue
        if layer == "L1":
            cards["l1"] = {"cards": values}
        elif layer == "L2" and data["project"]:
            cards["l2"] = values
        else:
            cards[layer.lower()] = values[0]
    meta = data["meta"]
    source = SimpleNamespace(id=task.project_id if data["project"] else task.video_id,
                             title=data["title"], meta_json=meta, duration_s=meta.get("duration_s"))
    from apps.analyze.pipeline.p3_render.render import DEFAULT_REPORT_TEMPLATE, render_report
    from apps.analyze.pipeline.p4_library.library import build_show, ensure_default_template

    template = ensure_default_template(db)
    partial = cards.get("l4", {}).get("partial", cards.get("l3", {}).get("partial", True))
    report = render_report(source, cards, meta, partial, template_text=template.render_template or DEFAULT_REPORT_TEMPLATE)
    changes = []
    for item in items:
        if item["layer"] == "L1" and item["value"] != item["original"]:
            for key, value in item["value"].items():
                if value != item["original"].get(key):
                    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                    changes.append(f"- {item['label']} · {key}：{text}")
    if changes:
        report += "\n\n## 人工审定的场景修正\n\n" + "\n".join(changes)
    return build_show(source, cards, report, db, project_id=task.project_id, task_id=task.id, commit=False)

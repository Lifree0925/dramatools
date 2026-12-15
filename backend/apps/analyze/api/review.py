from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from apps.analyze.models.show import Show
from apps.analyze.models.video import Video
from apps.analyze.pipeline.p2_analyze.char_anchors import (
    _latest_appearance,
    load_registry,
    registry_path,
)
from apps.analyze.pipeline.p2_analyze.schemas import ArcCard, EpisodeCard, SceneCard, ShowCard
from apps.analyze.services.task_review import (
    prepare_review,
    prune_review_media,
    publish,
    review_output,
    save_revision,
)
from core.config import settings
from core.database import get_db
from core.models.task import Task

router = APIRouter(prefix="/api/tasks/{task_id}/review", tags=["review"])
MODELS = {"L1": SceneCard, "L2": EpisodeCard, "L3": ArcCard, "L4": ShowCard}


class Version(BaseModel):
    revision: int = Field(ge=1)


class Decision(Version):
    item_id: str
    value: dict
    status: Literal["confirmed", "corrected", "pending", "rejected"]
    reason: str | None = None


class BatchConfirmation(Version):
    item_ids: list[str] = Field(min_length=1, max_length=100)


class AnchorEdit(Version):
    name: str | None = None
    desc: str | None = None
    frame: str | None = None


class AnchorCreate(Version):
    video_id: int
    name: str
    frame: str
    desc: str | None = None


class AnchorConfirmation(Version):
    item_id: str
    char_key: str
    frame: str


def _published_show(db: Session, task_id: int) -> Show | None:
    return db.scalar(select(Show).where(
        Show.review_status == "approved",
        Show.review_task_id == task_id,
    ))


def _task(db, task_id):
    # 审核通过后任务会保留为工作记录，必须优先按正式报告判定已完成，
    # 否则已发布任务会继续走审核材料校验。
    show = _published_show(db, task_id)
    if show is not None:
        raise HTTPException(409, {"show_id": show.id, "message": "审核已完成，请查看正式报告"})
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    if not task.review_json:
        raise HTTPException(409, "本次任务尚无审核材料")
    if "items" not in task.review_json:
        if task.stage != "awaiting_report_review":
            raise HTTPException(409, "该任务没有保留历史审核材料")
        with db.no_autoflush:
            try:
                prepare_review(task, db)
            except (OSError, ValueError) as exc:
                raise HTTPException(409, f"无法恢复历史审核材料：{exc}") from exc
            payload = task.review_json
            db.expire(task, ["review_json"])
            db.execute(update(Task).where(Task.id == task_id, Task.stage == "awaiting_report_review",
                       Task.review_json["revision"].as_integer().is_(None)).values(review_json=payload))
        db.commit()
        prune_review_media(db)
        db.refresh(task)
    return task


def _show_id(db, task):
    return db.scalar(select(Show.id).where(Show.task_id == task.id, Show.review_status == "approved"))


def _item(data, item_id):
    item = next((item for item in data["items"] if item["id"] == item_id), None)
    if item is None:
        raise HTTPException(404, "审核项不存在")
    return item


def _review_payload(task: Task) -> dict:
    # _task 已保证审核材料存在，isinstance 仅为类型收窄，空分支运行期不可达
    review = task.review_json
    if not isinstance(review, dict):
        raise HTTPException(409, "本次任务尚无审核材料")
    return deepcopy(review)


def _save_revision(db, task, revision, data):
    # 逻辑下沉到 services，Worker 自动放行与人工审核共用同一套乐观锁
    save_revision(db, task, revision, data)


@router.get("")
def read_review(task_id: int, db: Session = Depends(get_db)):
    task = _task(db, task_id)
    return review_output(task, _show_id(db, task))


@router.get("/anchor-library")
def anchor_library(task_id: int, db: Session = Depends(get_db)):
    """新增角色的候选库：项目注册表已合并本项目所有集的角色锚点。"""
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    project_id = task.project_id
    if project_id is None and task.video_id is not None:
        # 历史单集任务不一定回填 project_id，仍可从来源视频找到所属项目。
        video = db.get(Video, task.video_id)
        project_id = video.project_id if video is not None else None
    if project_id is None:
        return {"characters": []}
    registry = load_registry(registry_path(project_id))
    return {
        "characters": [
            {
                "char_key": item["char_key"],
                "desc": item["desc"],
                "appearances": item["appearances"],
                "states": item.get("states") or [],
                "latest": _latest_appearance(item["appearances"]),
            }
            for item in registry["characters"]
        ]
    }


@router.patch("")
def save_decision(task_id: int, decision: Decision, db: Session = Depends(get_db)):
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != decision.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    item = _item(data, decision.item_id)
    original = item["original"]
    changed = decision.value != original
    if decision.status == "rejected":
        # 打回只表达「这张卡要重做」，值由模型重跑产生，不接受手工改写。
        if changed:
            raise HTTPException(422, "打回时不能修改卡片内容")
    elif decision.status != "pending" and (decision.status == "corrected") != changed:
        raise HTTPException(422, "修改原卡后请选择修正")
    if changed:
        try:
            MODELS[item["layer"]].model_validate(decision.value)
        except ValidationError as exc:
            err = exc.errors()[0]
            raise HTTPException(422, f"字段 {'.'.join(map(str, err['loc']))}：{err['msg']}") from exc
        for key in ("scene_id", "ep", "evidence"):
            if decision.value.get(key) != original.get(key):
                raise HTTPException(422, "场景与原始证据定位不能改写")
    if item["value"] != decision.value:
        # 修正底层事实后，依赖该事实的已审摘要需要再次核对。
        for downstream in data["items"]:
            if (
                downstream["layer"] > item["layer"]
                and (downstream["layer"] != "L2" or downstream["ep"] == item["ep"])
            ):
                downstream["status"] = "pending"
                downstream["needs_recheck"] = True
    item.update(value=decision.value, status=decision.status)
    if decision.status == "rejected":
        item["reason"] = decision.reason or None
    else:
        item.pop("reason", None)
    if decision.status != "pending":
        item.pop("needs_recheck", None)
    _save_revision(db, task, decision.revision, data)
    db.commit()
    return review_output(task)


# 保留兼容：前端已改用 anchor_names 改名，不再逐张确认锚点。
@router.post("/anchors/confirm")
def confirm_anchor(task_id: int, request: AnchorConfirmation, db: Session = Depends(get_db)):
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != request.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    item = _item(data, request.item_id)
    assets = data["media"].get(str(item["video_id"]), {})
    anchor = next(
        (a for a in assets.get("anchors", [])
         if a["char_key"] == request.char_key and a["frame"] == request.frame),
        None,
    )
    if anchor is None or request.frame not in assets.get("frames", {}):
        raise HTTPException(404, "该角色参照不存在")
    # 历史审核材料没有 desc 字段，确认时顺手补齐，保证 review_json 结构一致。
    anchor.setdefault("desc", "")
    anchor["confirmed"] = True
    anchor["confirmed_at"] = datetime.now(UTC).isoformat()
    _save_revision(db, task, request.revision, data)
    db.commit()
    return review_output(task)


@router.post("/confirm-batch")
def confirm_batch(task_id: int, request: BatchConfirmation, db: Session = Depends(get_db)):
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != request.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    selected = [_item(data, key) for key in dict.fromkeys(request.item_ids)]
    if any(item["layer"] != "L1" for item in selected):
        raise HTTPException(422, "仅可批量确认画面描述")
    if len({item["ep"] for item in selected}) != 1:
        raise HTTPException(422, "请选择同一组的审核项")
    for item in selected:
        value = item["value"]
        if (item["status"] != "pending" or item.get("needs_recheck") or
                value != item["original"] or value.get("review") or value.get("conflict")):
            raise HTTPException(409, "所选内容含有需要单独核对的项目")
        item["status"] = "confirmed"
    _save_revision(db, task, request.revision, data)
    db.commit()
    return review_output(task)


def _publish(task: Task, db: Session, revision: int) -> Show:
    # 统一走 services：发布序列（修订落库、Show 生成、任务收尾）只有一份实现
    return publish(db, task, revision)


@router.post("/approve")
def approve(task_id: int, request: Version, db: Session = Depends(get_db)):
    published = _published_show(db, task_id)
    if published is not None:
        return {"show_id": published.id}
    task = _task(db, task_id)
    existing = _show_id(db, task)
    if existing and task.status == "done":
        return {"show_id": existing}
    show = _publish(task, db, request.revision)
    return {"show_id": show.id}


@router.post("/submit")
def submit_review(task_id: int, request: Version, db: Session = Depends(get_db)):
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != request.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    rejected = [item for item in data["items"] if item["status"] == "rejected"]
    if rejected:
        data["rejected"] = [
            {
                "id": item["id"],
                "layer": item["layer"],
                "video_id": item.get("video_id"),
                "ep": item.get("ep"),
                "scene_id": (item.get("value") or {}).get("scene_id"),
                "label": item.get("label"),
            }
            for item in rejected
        ]
        # 修改意见要随任务留给 Worker：重跑对应集/场景时作为提示词注入模型。
        repair_notes = [
            {**entry, "reason": item.get("reason") or None}
            # 两列表由同一轮推导构造、等长同序；strict 让意外不等长立即暴露
            for item, entry in zip(rejected, data["rejected"], strict=True)
        ]
        result = db.execute(
            update(Task)
            .where(
                Task.id == task.id,
                Task.status == "waiting",
                Task.stage == "awaiting_report_review",
                Task.review_json["revision"].as_integer() == request.revision,
            )
            .values(
                status="pending",
                stage="preprocessing",
                progress=0,
                review_json=data,
                repair_json={"notes": repair_notes},
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        # SQLAlchemy 标注把 Session.execute 对 DML 的返回统一标成 Result，实际是 CursorResult
        if not isinstance(result, CursorResult):
            raise TypeError("条件更新返回了意外的结果类型")
        if not result.rowcount:
            raise HTTPException(409, "审核状态已更新，请刷新后重试")
        db.commit()
        # 让 Worker 立即领取修复任务，而不是等下一轮轮询。
        from core.tasks.worker import get_worker

        get_worker().wake()
        return {"mode": "repair", "task_id": task.id}
    if any(item["status"] == "pending" for item in data["items"]):
        raise HTTPException(409, "还有未审核项")
    show = _publish(task, db, request.revision)
    return {"mode": "published", "show_id": show.id}


def _anchor_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= 20:
        raise HTTPException(422, "角色名称需为 1-20 个字符")
    return name


def _anchor_desc(value: str) -> str:
    desc = value.strip()
    if len(desc) > 200:
        raise HTTPException(422, "角色描述不能超过 200 字")
    return desc


def _anchor_names(data: dict) -> dict:
    names = data.get("anchor_names")
    if not isinstance(names, dict):
        names = {}
        data["anchor_names"] = names
    return names


@router.patch("/anchors/{char_key}")
def edit_anchor(
    task_id: int, char_key: str, request: AnchorEdit, db: Session = Depends(get_db)
):
    if _published_show(db, task_id) is not None:
        raise HTTPException(409, "审核已完成，无法修改角色锚点")
    if request.name is None and request.desc is None and request.frame is None:
        raise HTTPException(422, "请提供要修改的角色名称、描述或参照帧")
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != request.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    matches = [
        (video_id, assets, anchor)
        for video_id, assets in data.get("media", {}).items()
        for anchor in assets.get("anchors", [])
        if anchor.get("char_key") == char_key
    ]
    if not matches:
        raise HTTPException(404, "角色锚点不存在")
    name = _anchor_name(request.name) if request.name is not None else None
    desc = _anchor_desc(request.desc) if request.desc is not None else None
    frame = request.frame
    # 同一角色可能跨集各有参照帧；换帧只落在帧集合包含该帧的那一集。
    frame_videos = {
        video_id for video_id, assets, _ in matches
        if frame is not None and frame in (assets.get("frames") or {})
    }
    if frame is not None and not frame_videos:
        raise HTTPException(422, "参照帧不属于该角色所在的视频")
    for video_id, _assets, anchor in matches:
        if name is not None:
            anchor["name"] = name
        if desc is not None:
            anchor["desc"] = desc
        if frame is not None and video_id in frame_videos:
            anchor["frame"] = frame
    if name is not None:
        _anchor_names(data)[char_key] = name
    _save_revision(db, task, request.revision, data)
    db.commit()
    return review_output(task)


@router.post("/anchors")
def create_anchor(task_id: int, request: AnchorCreate, db: Session = Depends(get_db)):
    if _published_show(db, task_id) is not None:
        raise HTTPException(409, "审核已完成，无法新增角色锚点")
    task = _task(db, task_id)
    data = _review_payload(task)
    if data["revision"] != request.revision:
        raise HTTPException(409, "审核状态已更新，请刷新后重试")
    assets = data.get("media", {}).get(str(request.video_id))
    if assets is None:
        raise HTTPException(404, "审核视频不存在")
    name = _anchor_name(request.name)
    desc = _anchor_desc(request.desc or "")
    if request.frame not in (assets.get("frames") or {}):
        raise HTTPException(422, "参照帧不属于该视频")
    anchors = assets.setdefault("anchors", [])
    names = _anchor_names(data)
    # 显示名与角色键都算重名：改过名的角色再次录入同名会让人物指代混乱。
    existing = {anchor.get("char_key") for anchor in anchors}
    existing |= {names.get(anchor.get("char_key"), anchor.get("char_key")) for anchor in anchors}
    if name in existing:
        raise HTTPException(409, "该视频已存在同名角色")
    anchors.append({
        "char_key": name, "frame": request.frame, "desc": desc, "confirmed": True,
    })
    names[name] = name
    _save_revision(db, task, request.revision, data)
    db.commit()
    return review_output(task)


def _asset(db, task_id, item_id, name=None):
    show = _published_show(db, task_id)
    if show is None:
        data = _task(db, task_id).review_json
        item = _item(data, item_id)
    else:
        report = show.report_json
        # 已发布 Show 的 report_json 必然存在，防御仅为类型收窄
        if not isinstance(report, dict):
            raise HTTPException(404, "审核项不存在")
        data = report.get("review_evidence") or {"items": {}, "media": {}}
        item = data["items"].get(item_id)
        if item is None:
            raise HTTPException(404, "审核项不存在")
    assets = data["media"].get(str(item["video_id"]), {})
    if name is None:
        blob = assets.get("video")
    else:
        allowed = set(item["frames"]) | {a["frame"] for a in assets.get("anchors", [])}
        blob = assets.get("frames", {}).get(name) if name in allowed else None
    if not blob or not (settings.data_dir / "review_media" / blob).is_file():
        raise HTTPException(404, "该项没有可用的原始素材")
    media_type = "image/jpeg" if name else assets.get("video_type", "video/mp4")
    return FileResponse(settings.data_dir / "review_media" / blob, media_type=media_type)


@router.get("/items/{item_id}/video")
def video(task_id: int, item_id: str, db: Session = Depends(get_db)):
    return _asset(db, task_id, item_id)


@router.get("/items/{item_id}/frames/{name}")
def frame(task_id: int, item_id: str, name: str, db: Session = Depends(get_db)):
    return _asset(db, task_id, item_id, name)

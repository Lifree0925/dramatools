"""项目知识缓存（从 mangatrans context_cache.rs 移植）。

知识/别名一次加载、多种窗口复用，避免每窗重复全表读取。缓存键由项目内
知识行数、最大 updated_at 与别名数组成：任何增删改都会改变签名，无需显式
失效也能读到新数据。
"""

import copy
import json
import threading
from typing import Any

from sqlalchemy import Text, cast, func, select
from sqlalchemy.orm import Session

from apps.translation.models.translation_knowledge import KnowledgeAlias, KnowledgeItem

MAX_ENTRIES = 64

CacheKey = tuple[str, int, str, int]

_CACHE: dict[CacheKey, list[dict[str, Any]]] = {}
# 参照用 RwLock；Python 侧写操作很少，RLock 同时服务读改写。
_CACHE_LOCK = threading.RLock()


def _timestamp_text(value: Any) -> str:
    # 参照拿 SQLite 原始文本做签名；这里只要求同值同文本，不做时间语义处理。
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def signature(db: Session, project_id: str) -> CacheKey:
    count = db.scalar(
        select(func.count(KnowledgeItem.id)).where(KnowledgeItem.project_id == project_id)
    )
    updated = db.scalar(
        select(func.max(KnowledgeItem.updated_at)).where(KnowledgeItem.project_id == project_id)
    )
    alias_count = db.scalar(
        select(func.count(KnowledgeAlias.id))
        .join(KnowledgeItem, KnowledgeAlias.knowledge_id == KnowledgeItem.id)
        .where(KnowledgeItem.project_id == project_id)
    )
    return (
        project_id,
        int(count or 0),
        _timestamp_text(updated),
        int(alias_count or 0),
    )


def invalidate_project_knowledge(project_id: str | None) -> None:
    with _CACHE_LOCK:
        if project_id is None:
            _CACHE.clear()
            return
        for key in [key for key in _CACHE if key[0] == project_id]:
            del _CACHE[key]


def _parse_data(raw: Any) -> Any:
    # 参照对损坏 JSON 退化为空对象；data 的类型不做额外收窄。
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return {}
    return raw if raw is not None else {}


def get_project_knowledge(db: Session, project_id: str) -> list[dict[str, Any]]:
    """返回项目已批准知识 + 别名；调用方拿到的是副本，可自由修改。"""
    key = signature(db, project_id)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached)

    # 走 Text cast 保留参照「解析失败按空对象」的行为，避免 JSON 列解码直接抛错。
    rows = db.execute(
        select(
            KnowledgeItem.id,
            KnowledgeItem.item_type,
            KnowledgeItem.canonical_key,
            cast(KnowledgeItem.data_json, Text),
        ).where(
            KnowledgeItem.project_id == project_id,
            KnowledgeItem.status.in_(("approved", "auto_approved")),
        )
    ).all()

    aliases: dict[str, list[str]] = {}
    if rows:
        alias_rows = db.execute(
            select(KnowledgeAlias.knowledge_id, KnowledgeAlias.alias)
            .join(KnowledgeItem, KnowledgeAlias.knowledge_id == KnowledgeItem.id)
            .where(
                KnowledgeItem.project_id == project_id,
                KnowledgeItem.status.in_(("approved", "auto_approved")),
            )
        ).all()
        for knowledge_id, alias in alias_rows:
            aliases.setdefault(knowledge_id, []).append(alias)

    result = [
        {
            "id": item_id,
            "item_type": item_type,
            "canonical_key": canonical_key,
            "data": _parse_data(data),
            "aliases": aliases.get(item_id, []),
        }
        for item_id, item_type, canonical_key, data in rows
    ]

    with _CACHE_LOCK:
        if len(_CACHE) >= MAX_ENTRIES:
            # 参照丢弃任意 1/4 键；dict 保持插入序，直接取最早的 1/4。
            for old_key in list(_CACHE)[: MAX_ENTRIES // 4]:
                del _CACHE[old_key]
        _CACHE[key] = copy.deepcopy(result)
    return result

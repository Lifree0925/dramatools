"""爆款库全文检索：FTS5 trigram 虚拟表（contentless，rowid 即 shows.id）。

表由 Alembic 迁移创建；ensure 兜底测试等 create_all 场景。
写入点在 build_show（重发布时整体替换旧索引）与两处删除路径同步维护。
"""

from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

# content='' 的表默认拒绝 DELETE；contentless_delete=1 才支持按 rowid 清行。
# 否则删除只能走必须提供原始文本的 'delete' 指令，重发布时无法安全替换旧内容。
_CREATE_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS shows_fts USING fts5("
    "title, account, hooks, cards, content='', contentless_delete=1, "
    "tokenize='trigram')"
)


def ensure_show_fts(db: Session) -> None:
    try:
        db.execute(text(_CREATE_SQL))
    except OperationalError as exc:
        # contentless_delete=1 需要 SQLite ≥3.43（requires-python ≥3.12 自带满足），
        # 自编译解释器可能链接旧版：给出可读错误而不是底层语法报错
        version = db.execute(text("SELECT sqlite_version()")).scalar()
        parts = tuple(int(part) for part in str(version).split(".")[:2])
        if parts < (3, 43):
            raise RuntimeError(
                f"SQLite 版本过低（{version}），爆款库全文检索需要 3.43 及以上"
            ) from exc
        raise


def sync_show_fts(
    db: Session,
    show_id: int,
    title: str,
    account: str,
    hooks: list[str],
    cards: list[dict],
) -> None:
    """先按 rowid 删除再插入：重发布时旧卡片文本不会残留在索引里。"""
    ensure_show_fts(db)
    db.execute(text("DELETE FROM shows_fts WHERE rowid = :rowid"), {"rowid": show_id})
    db.execute(
        text(
            "INSERT INTO shows_fts(rowid, title, account, hooks, cards) "
            "VALUES (:rowid, :title, :account, :hooks, :cards)"
        ),
        {
            "rowid": show_id,
            "title": title or "",
            "account": account or "",
            "hooks": " ".join(hooks),
            "cards": " ".join(json.dumps(card, ensure_ascii=False) for card in cards),
        },
    )


def drop_show_fts(db: Session, show_id: int) -> None:
    ensure_show_fts(db)
    db.execute(text("DELETE FROM shows_fts WHERE rowid = :rowid"), {"rowid": show_id})


def search_show_ids(db: Session, keyword: str) -> list[int]:
    """短语查询实现子串命中；调用方保证关键词 ≥3 字符。"""
    ensure_show_fts(db)
    phrase = '"' + keyword.replace('"', '""') + '"'
    try:
        rows = db.execute(
            text("SELECT rowid FROM shows_fts WHERE shows_fts MATCH :q"),
            {"q": phrase},
        ).scalars()
    except OperationalError:
        # 纯标点等没有可用 token 的查询是 FTS 语法错误，等价于无结果
        return []
    return sorted(set(rows))

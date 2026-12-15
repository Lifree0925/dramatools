"""卡片表：L1–L4 原始卡片按层落库，供检索与抽检。"""

import json

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from core.database import Base


class JsonText(TypeDecorator):
    """以 UTF-8 原文存 JSON 的文本列。

    默认 JSON 列会 ensure_ascii 转义中文，SQLite LIKE 无法命中卡片里的中文关键词；
    爆款库检索依赖卡片文本，因此这里自行序列化。DDL 仍是 TEXT，查询侧按字符串匹配。
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return json.loads(value)


class Card(Base):
    """一条分层卡片记录。

    L1 场景卡按 scene 拆成多行（card_index 递增）；L2–L4 每层一行。
    """

    __tablename__ = "cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    show_id: Mapped[int] = mapped_column(
        ForeignKey("shows.id", ondelete="CASCADE"), index=True
    )
    # L1 | L2 | L3 | L4
    layer: Mapped[str] = mapped_column(String(2), index=True)
    card_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    data_json: Mapped[dict] = mapped_column(JsonText)

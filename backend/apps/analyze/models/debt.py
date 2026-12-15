"""情绪债表：L3 弧卡账本条目，必须能回溯到立债集号与时间戳。"""

from sqlalchemy import JSON, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class Debt(Base):
    """一笔情绪债。

    established_at 存「EP集号 @ 秒」的可读文本，保留卡片里的可抽检引用；
    witnesses_json 保存见证人列表，SQLite 下用 JSON 列便于后续按人筛选。
    """

    __tablename__ = "debts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    show_id: Mapped[int] = mapped_column(
        ForeignKey("shows.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text)
    established_at: Mapped[str] = mapped_column(String(50))
    expected_payoff_episode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    witnesses_json: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")

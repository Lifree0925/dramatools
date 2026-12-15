"""钩子表：逐集结尾钩子的六分类统计。"""

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class Hook(Base):
    """一集一个结尾钩子；category 限定六分类，strength 为 1–5 强度。"""

    __tablename__ = "hooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    show_id: Mapped[int] = mapped_column(
        ForeignKey("shows.id", ondelete="CASCADE"), index=True
    )
    ep: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(20), index=True)
    strength: Mapped[int] = mapped_column(Integer)

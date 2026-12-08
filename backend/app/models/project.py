"""项目表：聚合多集视频，作为多集拆解编排的顶层单元。"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Project(Base):
    """一个多集项目（最多 10 集，集号约束在接口层校验）。

    status 只表达项目级编排状态，单集进度仍由 tasks 表承载；
    视频与任务的归属关系分别记在 videos.project_id / tasks.project_id。
    """

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(500))
    # draft | ready | analyzing | done
    status: Mapped[str] = mapped_column(
        String(20), default="draft", server_default="draft"
    )
    # 拆解成功时按任务快照记录 L1–L4 实际模型，项目完成后仍可追溯由哪个模型产出
    analyzed_models: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 归档项目默认不出现在工作台与项目列表，只能通过 archived=true 查询
    archived: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", index=True
    )
    # 榜单一键下载创建的项目：集数由下载任务填充，无需「导入视频」入口
    from_trending: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

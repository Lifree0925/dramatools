"""爆款库主表：承载各次拆解的数据卡与最终报告。"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Show(Base):
    """拆解入库的剧集。

    同一视频或项目的多次拆解保留各自的报告。
    report_json 保存全量卡片与报告结构化数据，供后续抽检与二次分析。
    """

    __tablename__ = "shows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[int | None] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"),
        index=True,
        nullable=True,
    )
    # 多集报告没有单一视频；单集报告保持 project_id 为 NULL
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )

    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, unique=True, index=True
    )
    # 审核任务删除后报告仍保留溯源值；不用外键避免 SET NULL 丢关联
    review_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    title: Mapped[str] = mapped_column(String(500), default="", server_default="")
    # 账号可能未公开；缺失保持 NULL，前端展示为「未公开」
    account: Mapped[str | None] = mapped_column(String(200), nullable=True)
    meta_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    report_md: Mapped[str] = mapped_column(Text, default="", server_default="")
    report_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 单集样本等降级场景为 true，统计口径只在已拆解样本内有效
    partial: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    template_version: Mapped[str] = mapped_column(
        String(20), default="v1", server_default="v1"
    )
    # 报告是过渡层：新报告先进待审核，用户 approve 后才进入默认爆款库列表
    review_status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending", index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

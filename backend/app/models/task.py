"""拆解任务表：持久化队列 + 阶段状态机。

stage 是对外展示的阶段（含 done/failed/canceled 终态），status 是 Worker 调度
用的生命周期状态（pending/running/retrying 等）。两者分开是为了让 API 的
stage 枚举始终落在前端约定的六个值内，同时让“同视频是否已有进行中任务”的
判断有明确的内部状态可查。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# 生命周期中的调度状态（waiting=等待报告审核确认），互斥检查共用
ACTIVE_TASK_STATUSES = ("pending", "running", "retrying", "waiting")


class Task(Base):
    """一条拆解任务。

    config_snapshot_json 固化任务（重）试时的模型配置：执行期间用户改设置
    不会影响已经排队的任务，断点续跑也按快照继续。
    """

    __tablename__ = "tasks"
    __table_args__ = {"sqlite_autoincrement": True}  # noqa: RUF012 SQLAlchemy 声明式会复制此字典

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 值域 teardown（爆剧拆解）| translation（剧本翻译）；旧行由列默认值归入
    # 拆解，任务列表与 Worker 按此字段分派到各自管线
    task_type: Mapped[str] = mapped_column(
        String(20), default="teardown", server_default="teardown", index=True
    )
    # 项目任务没有单一视频，video_id 为 NULL，归属记在 project_id
    video_id: Mapped[int | None] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # 多集项目任务的归属；单集任务为空。项目删除时保留任务历史。
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 完成的归档任务默认不出现在任务列表，只能通过 archived=true 查询
    archived: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", index=True
    )

    # pending | running | retrying | done | failed | canceled
    status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending", index=True
    )
    # preprocessing | analyzing | rendering | done | failed | canceled
    stage: Mapped[str] = mapped_column(
        String(32), default="preprocessing", server_default="preprocessing"
    )
    # 0-100；进入某阶段先写阶段起点，完成后再写阶段终点
    progress: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 失败原因面向用户，统一写中文
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    config_snapshot_json: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}"
    )
    # 执行期实时明细（阶段/集号/场景计数等），由 Worker 轮询写入、前端轮询展示；
    # 与 progress 的 0-100 粗进度互补，任务结束后保留最后一次快照。
    progress_detail_json: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}"
    )

    review_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # 审核打回意见清单；Worker 重跑对应集/场景时作为提示词注入，用完即清空，
    # 避免影响后续普通重跑。
    repair_json: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

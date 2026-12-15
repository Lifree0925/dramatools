"""视频表：记录 URL 下载与本地导入的视频及其落地文件。

status 由 P0 写入 downloaded/failed，P1 预处理完成后改为 preprocessed。
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from core.database import Base


class Video(Base):
    """一条导入视频。

    file_path 指向数据目录 videos/ 内的最终文件；下载失败的记录 file_path 为空串，
    保留失败行是为了让前端与任务中心能看到可重试的错误原因。
    """

    __tablename__ = "videos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    title: Mapped[str] = mapped_column(String(500), default="", server_default="")
    # url | local
    source_type: Mapped[str] = mapped_column(String(20), default="url", server_default="url")
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 本地导入时的源路径；浏览器上传没有真实路径，保持 None
    original_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str] = mapped_column(Text, default="", server_default="")

    # 项目归属可空：普通单集导入不建项目，加入项目后才写集号。
    # 项目删除时保留视频本身，只解除归属。
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 同项目内 1-10 唯一，由接口层分配与校验
    ep_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 抓到的元数据（作者、封面、TikTok video_id 等），缺失字段为 None
    meta_json: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")

    # downloaded | preprocessed | failed
    status: Mapped[str] = mapped_column(
        String(20), default="downloaded", server_default="downloaded", index=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

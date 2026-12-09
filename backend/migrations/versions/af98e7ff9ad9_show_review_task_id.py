"""shows.review_task_id 真实列：报告与审核任务的关联不再依赖 JSON 反查。"""

import sqlalchemy as sa
from alembic import op

revision = "af98e7ff9ad9"
down_revision = "b8b9f7c3145e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("shows") as batch:
        batch.add_column(sa.Column("review_task_id", sa.Integer(), nullable=True))
        batch.create_index("ix_shows_review_task_id", ["review_task_id"])
    # 存量报告从 JSON 字段回填；旧值只在发布时写入，类型为整数
    op.execute(sa.text(
        "UPDATE shows SET review_task_id = "
        "CAST(json_extract(report_json, '$.review_task_id') AS INTEGER) "
        "WHERE json_extract(report_json, '$.review_task_id') IS NOT NULL"
    ))
    # 旧版报告没有 JSON 键，但 task_id 仍指向发布任务（新版发布才置空）
    op.execute(sa.text(
        "UPDATE shows SET review_task_id = task_id "
        "WHERE review_task_id IS NULL AND task_id IS NOT NULL"
    ))


def downgrade() -> None:
    # 列值写回 JSON 后再删列，降级不丢关联
    op.execute(sa.text(
        "UPDATE shows SET report_json = "
        "json_set(report_json, '$.review_task_id', review_task_id) "
        "WHERE review_task_id IS NOT NULL"
    ))
    with op.batch_alter_table("shows") as batch:
        batch.drop_index("ix_shows_review_task_id")
        batch.drop_column("review_task_id")

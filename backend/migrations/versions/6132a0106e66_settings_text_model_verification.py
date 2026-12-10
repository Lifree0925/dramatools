"""settings text model verification

Revision ID: 6132a0106e66
Revises: 946f4790bb30
Create Date: 2026-12-10 14:52:16.846426

"""
from alembic import op
import sqlalchemy as sa


revision = '6132a0106e66'
down_revision = '946f4790bb30'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "settings",
        sa.Column(
            "text_model_verified",
            sa.Boolean(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "settings",
        sa.Column("text_model_last_error", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("settings", "text_model_last_error")
    op.drop_column("settings", "text_model_verified")

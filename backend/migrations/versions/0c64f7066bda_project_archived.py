"""project archived

Revision ID: 0c64f7066bda
Revises: c024ab9f2d28
Create Date: 2026-12-08 14:27:33.400166

"""
from alembic import op
import sqlalchemy as sa


revision = '0c64f7066bda'
down_revision = 'c024ab9f2d28'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'projects',
        sa.Column('archived', sa.Boolean(), server_default='0', nullable=False),
    )
    op.create_index(op.f('ix_projects_archived'), 'projects', ['archived'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_projects_archived'), table_name='projects')
    op.drop_column('projects', 'archived')

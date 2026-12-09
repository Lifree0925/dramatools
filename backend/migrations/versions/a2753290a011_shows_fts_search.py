"""爆款库全文检索：FTS5 trigram 虚拟表与存量回填。"""

import sqlalchemy as sa
from alembic import op

revision = "a2753290a011"
down_revision = "af98e7ff9ad9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "CREATE VIRTUAL TABLE shows_fts USING fts5("
            "title, account, hooks, cards, content='', contentless_delete=1, "
            "tokenize='trigram')"
        )
    )
    op.execute(
        sa.text(
            "INSERT INTO shows_fts(rowid, title, account, hooks, cards) "
            "SELECT s.id, COALESCE(s.title, ''), COALESCE(s.account, ''), "
            "COALESCE((SELECT group_concat(h.category, ' ') FROM hooks h "
            "WHERE h.show_id = s.id), ''), "
            "COALESCE((SELECT group_concat(c.data_json, ' ') FROM cards c "
            "WHERE c.show_id = s.id), '') "
            "FROM shows s"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS shows_fts"))

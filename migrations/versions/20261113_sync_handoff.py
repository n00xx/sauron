"""Add sync_handoff: one-time links from the storefront's "Sincronizar" page

A member who proved their password on neexy.net is handed into Quick Connect
with a single-use token; this table holds its SHA-256, its owner and whether it
was spent. New table only, nothing existing is rebuilt.

Revision ID: 20261113_sync_handoff
Revises: 20261003_seerr_perms
Create Date: 2026-11-13

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20261113_sync_handoff"
down_revision = "20261003_seerr_perms"
branch_labels = None
depends_on = None

TABLE = "sync_handoff"


def _has_table() -> bool:
    return TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    if _has_table():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_sync_handoff_token_hash"),
    )
    op.create_index("ix_sync_handoff_user_id", TABLE, ["user_id"])


def downgrade():
    if not _has_table():
        return
    op.drop_index("ix_sync_handoff_user_id", table_name=TABLE)
    op.drop_table(TABLE)

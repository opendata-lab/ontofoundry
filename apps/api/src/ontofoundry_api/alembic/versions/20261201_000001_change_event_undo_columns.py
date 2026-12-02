"""Add atomic_group_id and undone_at columns to change_events and record upgrade cutoff (MM-03, MM-15).

Revision ID: 20261201_000001
Revises: 20261125_000001
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "20261201_000001"
down_revision = "20261125_000001"
branch_labels = None
depends_on = None

DRAFT_UNDO_CUTOFF_NAME = "draft_undo"


def upgrade():
    with op.batch_alter_table("change_events") as batch:
        batch.add_column(sa.Column("atomic_group_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_change_events_atomic_group_id", "change_events", ["atomic_group_id"])

    cutoffs = op.create_table(
        "change_log_cutoffs",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cutoff_seq", sa.Integer(), nullable=True),
    )
    # Record the upgrade timestamp as the undo cutoff so pre-upgrade accepted
    # changes stay in the draft without becoming individually undoable (MM-15).
    op.bulk_insert(
        cutoffs,
        [{"name": DRAFT_UNDO_CUTOFF_NAME, "cutoff_at": datetime.now(UTC), "cutoff_seq": None}],
    )


def downgrade():
    op.drop_table("change_log_cutoffs")
    op.drop_index("ix_change_events_atomic_group_id", table_name="change_events")
    with op.batch_alter_table("change_events") as batch:
        batch.drop_column("undone_at")
        batch.drop_column("atomic_group_id")

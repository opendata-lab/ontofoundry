"""Add atomic_group_id and undone_at columns to change_events (MM-03).

Revision ID: 20261201_000001
Revises: 20261125_000001
"""

import sqlalchemy as sa
from alembic import op

revision = "20261201_000001"
down_revision = "20261125_000001"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("change_events") as batch:
        batch.add_column(sa.Column("atomic_group_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_change_events_atomic_group_id", "change_events", ["atomic_group_id"])


def downgrade():
    op.drop_index("ix_change_events_atomic_group_id", table_name="change_events")
    with op.batch_alter_table("change_events") as batch:
        batch.drop_column("undone_at")
        batch.drop_column("atomic_group_id")

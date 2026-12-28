"""Add nullable disabled_at timestamp to workspaces (WD-01).

Revision ID: 20261225_000001
Revises: 20261202_000001
"""

import sqlalchemy as sa
from alembic import op

revision = "20261225_000001"
down_revision = "20261202_000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "disabled_at")

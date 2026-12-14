"""signatures, holidays and scheduled start: a signature per mailbox, days off per campaign, start later

Revision ID: f2b7d4e8a3c1
Revises: e1a6c3d7f2b9
Create Date: 2026-12-14 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f2b7d4e8a3c1"
down_revision: str | None = "e1a6c3d7f2b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("mailboxes", sa.Column("signature", sa.Text(), nullable=False, server_default=""))
    op.add_column("campaigns", sa.Column("holidays", JSONB(), nullable=False, server_default="[]"))
    op.add_column("campaigns", sa.Column("scheduled_start_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("campaigns", sa.Column("scheduled_start", JSONB(), nullable=True))
    op.create_index(
        "ix_campaigns_scheduled_start_at",
        "campaigns",
        ["scheduled_start_at"],
        postgresql_where=sa.text("scheduled_start_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_campaigns_scheduled_start_at", table_name="campaigns")
    op.drop_column("campaigns", "scheduled_start")
    op.drop_column("campaigns", "scheduled_start_at")
    op.drop_column("campaigns", "holidays")
    op.drop_column("mailboxes", "signature")

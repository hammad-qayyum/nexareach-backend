"""sent copy reasons: why saving a copy in the Sent folder failed, per email and per mailbox

Revision ID: e1a6c3d7f2b9
Revises: d8f3a5b2c9e7
Create Date: 2026-12-04 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e1a6c3d7f2b9"
down_revision: str | None = "d8f3a5b2c9e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("mailboxes", sa.Column("sent_copy_error", sa.String(1000), nullable=True))
    op.add_column("mailboxes", sa.Column("sent_copy_error_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("campaign_recipients", sa.Column("sent_copy_error", sa.String(1000), nullable=True))
    op.add_column("follow_up_emails", sa.Column("sent_copy_error", sa.String(1000), nullable=True))


def downgrade() -> None:
    op.drop_column("follow_up_emails", "sent_copy_error")
    op.drop_column("campaign_recipients", "sent_copy_error")
    op.drop_column("mailboxes", "sent_copy_error_at")
    op.drop_column("mailboxes", "sent_copy_error")

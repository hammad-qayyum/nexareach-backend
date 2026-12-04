"""google mailboxes: sign in with Google (OAuth) or the Workspace admin's service account

Revision ID: d8f3a5b2c9e7
Revises: c7e2f4a9b1d6
Create Date: 2026-12-03 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8f3a5b2c9e7"
down_revision: str | None = "c7e2f4a9b1d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "mailboxes",
        sa.Column("auth_method", sa.String(32), server_default="PASSWORD", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_mailboxes_mailbox_auth_method"),
        "mailboxes",
        "auth_method IN ('PASSWORD', 'GOOGLE_OAUTH', 'GOOGLE_ADMIN')",
    )
    op.add_column("mailboxes", sa.Column("oauth_refresh_token_encrypted", sa.String(2000), nullable=True))
    op.add_column("mailboxes", sa.Column("oauth_account", sa.String(320), nullable=True))
    op.alter_column("mailboxes", "smtp_password_encrypted", existing_type=sa.String(1000), nullable=True)


def downgrade() -> None:
    # Google mailboxes have no password to go back to: they can't sign in after a downgrade.
    op.execute("UPDATE mailboxes SET smtp_password_encrypted = '' WHERE smtp_password_encrypted IS NULL")
    op.alter_column("mailboxes", "smtp_password_encrypted", existing_type=sa.String(1000), nullable=False)
    op.drop_column("mailboxes", "oauth_account")
    op.drop_column("mailboxes", "oauth_refresh_token_encrypted")
    op.drop_constraint(op.f("ck_mailboxes_mailbox_auth_method"), "mailboxes", type_="check")
    op.drop_column("mailboxes", "auth_method")

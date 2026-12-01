"""account_deletion_log: drop the stored user agents

Revision ID: 20261201_001300
Revises: 20261201_001200
Create Date: 2026-12-01 00:13:00.000000

The deletion log is kept after the account is erased, so it holds only what the
accountability record needs (audit 8 D10): the user id, the status and a truncated IP.
The app stopped writing the user agent; this clears the ones already stored. The IPs
were truncated at write time since the table was created. The column stays, so a
worker still running the old code during a deploy can insert.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261201_001300"
down_revision: str | None = "20261201_001200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE account_deletion_log SET user_agent = NULL WHERE user_agent IS NOT NULL;")


def downgrade() -> None:
    pass  # the values are gone

"""subscriptions.activated_at: when a row first held a live status

Revision ID: 20261216_000100
Revises: 20261203_000100
Create Date: 2026-12-16 00:01:00.000000

A refund claws back the credits its payment bought. A row that was never live
(a PayPal cancel tombstone, a cancelled duplicate) never set the user's tier, so
its refund bought nothing; without this column the refund of an automatically
cancelled duplicate debited the user's real credits (defect audit 2026-12-16).

Existing rows are backfilled as activated, which keeps their refunds clawing
back exactly as before this revision.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261216_000100"
down_revision: str | None = "20261203_000100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ;")
    op.execute(
        "UPDATE subscriptions SET activated_at = COALESCE(created_at, NOW()) "
        "WHERE activated_at IS NULL;"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS activated_at;")

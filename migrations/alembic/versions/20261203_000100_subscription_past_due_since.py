"""subscriptions.past_due_since: when a row became past due

Revision ID: 20261203_000100
Revises: 20261201_001300
Create Date: 2026-12-03 00:01:00.000000

A past-due subscriber keeps the paid tier for a grace window while the payment
provider retries (audit 8 WS3-10, domain.saas.PAST_DUE_GRACE). The window needs
its start, which no column held. Rows already past due are backfilled from the
event that made them so, so the window counts from then, not from this deploy.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261203_000100"
down_revision: str | None = "20261201_001300"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS past_due_since TIMESTAMPTZ;")
    op.execute(
        "UPDATE subscriptions SET past_due_since = COALESCE(last_event_at, updated_at, NOW()) "
        "WHERE status = 'past_due' AND past_due_since IS NULL;"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE subscriptions DROP COLUMN IF EXISTS past_due_since;")

"""subscriptions: rebuild the provider id indexes if a failed build left them INVALID

Revision ID: 20261201_001100
Revises: 20261201_001000
Create Date: 2026-12-01 00:11:00.000000

Revision 20261110_000400 built `uq_subscriptions_*` with CREATE UNIQUE INDEX CONCURRENTLY
IF NOT EXISTS. A concurrent build that fails leaves an INVALID index of that name, the
revision is then marked applied or re-run, and IF NOT EXISTS skips the name for good: the
index exists, enforces nothing, and the uniqueness the revision promised is absent (audit 8
WS6-8). 000400 now uses the shared helper; this revision repairs a database that ran the
old one. On a database where the indexes are valid it changes nothing.
"""
from collections.abc import Sequence

from reasoner.infrastructure.persistence.migration_helpers import build_index_concurrently

# revision identifiers, used by Alembic.
revision: str = "20261201_001100"
down_revision: str | None = "20261201_001000"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("stripe_sub_id", "paypal_sub_id")


def upgrade() -> None:
    for column in _COLUMNS:
        build_index_concurrently(
            f"uq_subscriptions_{column}",
            f"CREATE UNIQUE INDEX CONCURRENTLY uq_subscriptions_{column} "
            f"ON subscriptions({column}) WHERE {column} IS NOT NULL;",
        )


def downgrade() -> None:
    """Nothing to undo: 000400 owns these indexes and drops them in its own downgrade."""

"""events: drop idx_events_search

Revision ID: 20261201_001000
Revises: 20261201_000900
Create Date: 2026-12-01 00:10:00.000000

The index (a GIN over the text of every payload, or over `_blind_index` where the
store's boot DDL made it) is rewritten on every event insert, and nothing reads it:
`PostgreSQLEventStore.search_events` had no caller and is gone (audit 8 WS6-2). The
payload is ciphertext, so a full-text index over it never matched anything real.

A plain DROP INDEX, not CONCURRENTLY: Postgres refuses `DROP INDEX CONCURRENTLY` on a
partitioned index ("cannot drop partitioned index ... concurrently"). The drop is a
catalog change; it holds a lock on `events` only for that moment.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261201_001000"
down_revision: str | None = "20261201_000900"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_events_search;")


def downgrade() -> None:
    # The baseline's definition. Rebuilding it costs an insert slowdown for no reader.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_events_search "
        "ON events USING GIN (to_tsvector('english', payload::text));"
    )

"""aggregates: rebuild rows that version-0 records wrote

Revision ID: 20261217_000100
Revises: 20261216_000100
Create Date: 2026-12-17 00:01:00.000000

The aggregates rows are the read model of the replayed stream (version > 0).
Version-0 records (the bus's audit copies, a refused run's failure) used to
update them too, which left rows with no replayed event at all and runs marked
finished whose stream holds no finishing event. With terminal statuses sticky,
those never recovered. The SQLite store runs the same SQL once at start
(EventStoreConnection._rebuild_rows_from_replayed_stream).

Not reversible: the dropped rows and statuses were wrong, and nothing records
what they held.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261217_000100"
down_revision: str | None = "20261216_000100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM aggregates WHERE current_version = 0;")
    op.execute(
        """
        UPDATE aggregates SET status = 'running'
        WHERE status IN ('completed', 'failed', 'cancelled')
          AND EXISTS (SELECT 1 FROM events e
                      WHERE e.aggregate_id = aggregates.aggregate_id AND e.version > 0)
          AND NOT EXISTS (SELECT 1 FROM events e
                          WHERE e.aggregate_id = aggregates.aggregate_id AND e.version > 0
                            AND e.event_type IN
                                ('pipeline_completed', 'pipeline_failed', 'pipeline_cancelled'));
        """
    )


def downgrade() -> None:
    pass

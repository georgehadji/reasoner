"""events: one event per (aggregate, type, version)

Revision ID: 20261201_000900
Revises: 20261114_000800
Create Date: 2026-12-01 00:09:00.000000

Nothing stopped two writers appending the same version to one aggregate, so a stream
could hold two version-2 events and replay disagreed with itself (audit 8 WS1-2, WS6-7).
Version 0 is exempt: the event bus stores its audit copies there. The partition key
(aggregate_type) is part of the index, as Postgres requires on a partitioned table.

Like 000400 this never deletes rows: if duplicates exist it stops and names them. To
resolve, keep one row per (aggregate_id, aggregate_type, version) and move the others to
version 0 (they stay as audit rows outside replay):

    UPDATE events SET version = 0 WHERE id IN (
        SELECT id FROM (SELECT id, row_number() OVER (
            PARTITION BY aggregate_id, aggregate_type, version ORDER BY id) AS n
            FROM events WHERE version > 0) t WHERE n > 1);

The index is a plain CREATE UNIQUE INDEX: Postgres cannot build one CONCURRENTLY on a
partitioned table, so writers to `events` wait for the build.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261201_000900"
down_revision: str | None = "20261114_000800"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        DO $$
        DECLARE dupes text;
        BEGIN
            SELECT string_agg(aggregate_id || ' v' || version, ', ') INTO dupes FROM (
                SELECT aggregate_id, version FROM events
                WHERE version > 0
                GROUP BY aggregate_id, aggregate_type, version HAVING count(*) > 1
                LIMIT 20
            ) d;
            IF dupes IS NOT NULL THEN
                RAISE EXCEPTION
                    'duplicate (aggregate_id, version) events (first 20): %. '
                    'Resolve them first; see the docstring of revision 20261201_000900.',
                    dupes;
            END IF;
        END $$;
    """)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_aggregate_version "
        "ON events(aggregate_id, aggregate_type, version) WHERE version > 0;"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_events_aggregate_version;")

"""pipeline_owners: who owns each pipeline run, in Postgres

Revision ID: 20261201_001200
Revises: 20261201_001100
Create Date: 2026-12-01 00:12:00.000000

Ownership lived only in the SQLite event store, so a Postgres deployment kept events in
one database and the table that decides who may read, stop or erase them in a file on
one container's disk (audit 8 WS6-4). Same columns as the SQLite table. `user_id` is NULL
for an explicitly anonymous run, which is a different fact from no row at all.

The rows that SQLite file already holds are copied here, once, because the app reads only
this table from now on: a run missing from it reads as unowned, a GDPR erase does not
find it, and a client that reuses its id as client_run_id would become its owner. The
container runs `alembic upgrade head` before the workers start, against the same
EVENT_STORE_DB_PATH volume, so the copy lands before anything reads or claims a run.
The SQLite file is only read. A Postgres row is never changed (ON CONFLICT DO NOTHING).
"""
import logging
from collections.abc import Sequence

from alembic import context, op
from sqlalchemy import text

from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
    default_sqlite_path,
    read_sqlite_owners,
)

# revision identifiers, used by Alembic.
revision: str = "20261201_001200"
down_revision: str | None = "20261201_001100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_owners (
            pipeline_id TEXT PRIMARY KEY,
            user_id TEXT,
            run_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    # list_pipeline_ids_for_user filters on user_id for every GET /api/pipelines.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_pipeline_owners_user ON pipeline_owners(user_id);"
    )
    if context.is_offline_mode():
        return
    sqlite_path = default_sqlite_path()
    rows = read_sqlite_owners(sqlite_path)
    if rows:
        op.get_bind().execute(
            text(
                "INSERT INTO pipeline_owners (pipeline_id, user_id, run_id) "
                "VALUES (:pipeline_id, :user_id, :run_id) ON CONFLICT (pipeline_id) DO NOTHING"
            ),
            [{"pipeline_id": p, "user_id": u, "run_id": r} for p, u, r in rows],
        )
    logger.info("pipeline_owners: %d row(s) read from %s", len(rows), sqlite_path)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pipeline_owners;")

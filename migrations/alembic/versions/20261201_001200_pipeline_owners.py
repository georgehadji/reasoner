"""pipeline_owners: who owns each pipeline run, in Postgres

Revision ID: 20261201_001200
Revises: 20261201_001100
Create Date: 2026-12-01 00:12:00.000000

Ownership lived only in the SQLite event store, so a Postgres deployment kept events in
one database and the table that decides who may read, stop or erase them in a file on
one container's disk (audit 8 WS6-4). Same columns as the SQLite table. `user_id` is NULL
for an explicitly anonymous run, which is a different fact from no row at all.
"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261201_001200"
down_revision: str | None = "20261201_001100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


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


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pipeline_owners;")

"""Helpers for Alembic revisions that build indexes without blocking writes.

Lives under ``src`` because Alembic loads each revision file on its own, so a revision
cannot import a sibling file; ``prepend_sys_path = src`` in ``alembic.ini`` makes this
module importable from every revision. Imports only SQLAlchemy and Alembic.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

_STATE_SQL = text(
    "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(CAST(:n AS text))"
)


def build_index_concurrently(name: str, create_sql: str) -> None:
    """Run ``create_sql`` (a ``CREATE [UNIQUE] INDEX CONCURRENTLY`` for ``name``) safely.

    A concurrent build that fails (a duplicate row for a unique index, a cancelled
    migration) leaves an INVALID index behind, and ``IF NOT EXISTS`` then skips the
    name forever while the index enforces nothing. So: an invalid index of that name
    is dropped first, a valid one is left alone, and after the build the index must be
    valid or the revision raises. Safe to run again.

    ``create_sql`` must not contain ``IF NOT EXISTS`` (a leftover would hide a failed
    build) and must create exactly ``name``.
    """
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        valid = bind.execute(_STATE_SQL, {"n": name}).scalar()
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY {name}")
            valid = None
        if valid is None:
            op.execute(create_sql)
        if bind.execute(_STATE_SQL, {"n": name}).scalar() is not True:
            raise RuntimeError(
                f"index {name} is not valid after its build. Drop it "
                f"(DROP INDEX CONCURRENTLY {name}), fix the cause (for a unique index, "
                "duplicate rows) and run the migration again."
            )

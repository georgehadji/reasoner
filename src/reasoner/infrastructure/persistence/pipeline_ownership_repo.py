"""
Pipeline Ownership Repository — SQLite-backed adapter for PipelineOwnershipPort.

Persists which user_id owns a pipeline run in the ``pipeline_owners`` table,
sharing the event store's SQLite database (see event_store_connection.py) so
ownership records live in the same durable, WAL-mode store as the aggregates
they describe — rather than a JSON file in the source tree that vanishes on
any ephemeral container restart.

See core/ports/pipeline_ownership_port.py for why get_owner
distinguishes "no record" (None) from "explicitly unowned"
(OwnershipRecord(user_id=None)), and why lookup failures raise instead of
collapsing to None.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from reasoner.core.ports.pipeline_ownership_port import (
    OwnershipConflictError,
    OwnershipRecord,
)
from reasoner.infrastructure.persistence.event_store_connection import EventStoreConnection

logger = logging.getLogger(__name__)

# Default location of the retired JSON ownership store (formerly
# domain/pipeline_owner.py, deleted in Phase 3 of
# docs/plans/pipeline-ownership-authz-hardening.md). Kept only as a path
# constant so backfill_from_json() can still find pre-migration data on a
# deployment that has not yet had a process start since the cutover.
_LEGACY_PIPELINE_OWNERS_PATH = (
    Path(__file__).parent.parent.parent / "domain" / "history" / "pipeline_owners.json"
)


def default_sqlite_path() -> Path:
    """The SQLite file a bare PipelineOwnershipRepository() uses.

    Mirrors EventStore's own EVENT_STORE_DB_PATH fallback (see event_store.py), so it
    lands on the same file EventStore would use in a deployment that points it at a
    mounted volume. Before revision 20261201_001200, a Postgres deployment kept its
    ownership rows here too.
    """
    from reasoner.core.settings import settings

    return Path(settings.EVENT_STORE_DB_PATH or Path(__file__).parent.parent.parent / "events.db")


def read_sqlite_owners(db_path: Path) -> list[tuple[str, str | None, str]]:
    """Every ``(pipeline_id, user_id, run_id)`` row in a SQLite file, read-only.

    An absent file or one without the table has no rows; nothing is created.
    """
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pipeline_owners'"
        ).fetchone()
        if not has_table:
            return []
        return conn.execute("SELECT pipeline_id, user_id, run_id FROM pipeline_owners").fetchall()
    finally:
        conn.close()


class PipelineOwnershipRepository:
    """SQLite-backed pipeline ownership store, sharing the event store DB."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        # get_pipeline_ownership_repo() below still prefers the *running*
        # EventStore's actual db_path when one is available.
        self._conn = EventStoreConnection(Path(db_path or default_sqlite_path()))
        self._conn.init_db()

    async def get_owner(self, pipeline_id: str) -> OwnershipRecord | None:
        def _query() -> OwnershipRecord | None:
            row = self._conn._get_connection().execute(
                "SELECT user_id, run_id FROM pipeline_owners WHERE pipeline_id = ?",
                (pipeline_id,),
            ).fetchone()
            if row is None:
                return None
            return OwnershipRecord(user_id=row["user_id"], run_id=row["run_id"])

        return await self._conn.run_in_executor(_query)

    async def set_owner(
        self, pipeline_id: str, user_id: str | None, run_id: str, *, exclusive: bool = False
    ) -> None:
        # Insert if absent, then compare: the old upsert let a second tenant
        # on the same client_run_id take over the first one's pipeline (SEC-7).
        def _insert_if_absent() -> tuple[str | None, bool]:
            conn = self._conn._get_connection()
            inserted = conn.execute(
                """
                INSERT INTO pipeline_owners (pipeline_id, user_id, run_id)
                VALUES (?, ?, ?)
                ON CONFLICT(pipeline_id) DO NOTHING
                """,
                (pipeline_id, user_id, run_id),
            ).rowcount == 1
            conn.commit()
            row = conn.execute(
                "SELECT user_id FROM pipeline_owners WHERE pipeline_id = ?",
                (pipeline_id,),
            ).fetchone()
            owner: str | None = row["user_id"]
            return owner, inserted

        owner, inserted = await self._conn.run_in_executor(_insert_if_absent)
        if owner != user_id or (exclusive and not inserted):
            raise OwnershipConflictError(pipeline_id)

    async def delete_owner(self, pipeline_id: str) -> None:
        def _delete() -> None:
            conn = self._conn._get_connection()
            conn.execute("DELETE FROM pipeline_owners WHERE pipeline_id = ?", (pipeline_id,))
            conn.commit()

        await self._conn.run_in_executor(_delete)

    async def list_pipeline_ids_for_user(self, user_id: str) -> list[str]:
        def _query() -> list[str]:
            rows = self._conn._get_connection().execute(
                "SELECT pipeline_id FROM pipeline_owners WHERE user_id = ?",
                (user_id,),
            ).fetchall()
            return [r["pipeline_id"] for r in rows]

        return await self._conn.run_in_executor(_query)

    async def backfill_from_json(self, json_path: Path | None = None) -> int:
        """One-shot import of the legacy JSON ownership file into this table.

        Only fills gaps (INSERT OR IGNORE on the pipeline_id primary key) —
        never overwrites a row already present, so it is safe to call on
        every startup during the migration window and after cutover once the
        JSON file is gone (it then imports nothing).

        The JSON format is ``{pipeline_id: user_id | null}`` with no run_id
        recorded separately; the pipeline_id and run_id are the same value
        in practice (see api/execution/pipeline.py's
        ``_save_pipeline_owner(run_id, user_id)`` call), so run_id is
        backfilled as pipeline_id.

        Returns the number of rows inserted (0 if the JSON file is absent
        or empty).
        """
        if json_path is None:
            json_path = _LEGACY_PIPELINE_OWNERS_PATH

        if not json_path.exists():
            return 0

        try:
            mapping: dict[str, str | None] = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Pipeline ownership backfill: failed to read %s: %s", json_path, exc)
            return 0

        if not mapping:
            return 0

        def _backfill() -> int:
            conn = self._conn._get_connection()
            inserted = 0
            for pipeline_id, user_id in mapping.items():
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO pipeline_owners (pipeline_id, user_id, run_id)
                    VALUES (?, ?, ?)
                    """,
                    (pipeline_id, user_id, pipeline_id),
                )
                inserted += cur.rowcount
            conn.commit()
            return inserted

        count = await self._conn.run_in_executor(_backfill)
        if count:
            logger.info("Pipeline ownership backfill: imported %d record(s) from %s", count, json_path)
        return count

    def close(self) -> None:
        self._conn.close()


# ─────────────────────────────────────────────────────────────────────
# POSTGRES ADAPTER — same contract, ``pipeline_owners`` table (Alembic revision
# 20261201_001200). A deployment that keeps its events in Postgres keeps the table that
# decides who may read, stop or erase them in the same database, not in a SQLite file on
# one container's disk (audit 8 WS6-4). ``user_id`` is NULL for an explicitly anonymous
# run, which is a different fact from no row at all.
# ─────────────────────────────────────────────────────────────────────

_ACQUIRE_TIMEOUT_S = 10.0


class PostgresPipelineOwnershipRepository:
    """Postgres-backed pipeline ownership store on the shared per-worker pool."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def _pool(self):
        # Imported here so the SQLite path never needs asyncpg.
        from reasoner.infrastructure.persistence.pg_pool import get_shared_pool

        return await get_shared_pool(self._dsn)

    async def get_owner(self, pipeline_id: str) -> OwnershipRecord | None:
        pool = await self._pool()
        async with pool.acquire(timeout=_ACQUIRE_TIMEOUT_S) as conn:
            row = await conn.fetchrow(
                "SELECT user_id, run_id FROM pipeline_owners WHERE pipeline_id = $1",
                pipeline_id,
            )
        if row is None:
            return None
        return OwnershipRecord(user_id=row["user_id"], run_id=row["run_id"])

    async def set_owner(
        self, pipeline_id: str, user_id: str | None, run_id: str, *, exclusive: bool = False
    ) -> None:
        # First writer wins: insert if absent, then compare. A second tenant on the same
        # client_run_id must not take over the first one's pipeline (SEC-7).
        pool = await self._pool()
        async with pool.acquire(timeout=_ACQUIRE_TIMEOUT_S) as conn, conn.transaction():
            status = await conn.execute(
                "INSERT INTO pipeline_owners (pipeline_id, user_id, run_id) "
                "VALUES ($1, $2, $3) ON CONFLICT (pipeline_id) DO NOTHING",
                pipeline_id,
                user_id,
                run_id,
            )
            owner = await conn.fetchval(
                "SELECT user_id FROM pipeline_owners WHERE pipeline_id = $1", pipeline_id
            )
        # asyncpg reports "INSERT 0 <rows>"; 0 rows means the record already existed.
        if owner != user_id or (exclusive and status != "INSERT 0 1"):
            raise OwnershipConflictError(pipeline_id)

    async def delete_owner(self, pipeline_id: str) -> None:
        pool = await self._pool()
        async with pool.acquire(timeout=_ACQUIRE_TIMEOUT_S) as conn:
            await conn.execute("DELETE FROM pipeline_owners WHERE pipeline_id = $1", pipeline_id)

    async def list_pipeline_ids_for_user(self, user_id: str) -> list[str]:
        pool = await self._pool()
        async with pool.acquire(timeout=_ACQUIRE_TIMEOUT_S) as conn:
            rows = await conn.fetch(
                "SELECT pipeline_id FROM pipeline_owners WHERE user_id = $1", user_id
            )
        return [r["pipeline_id"] for r in rows]

    async def backfill_from_json(self) -> int:
        """Nothing to do: the retired JSON file never existed on a Postgres deployment,
        and revision 20261201_001200 copied the SQLite rows such a deployment had."""
        return 0

    def close(self) -> None:
        """The shared pool is closed by close_shared_pools(), not per adapter."""


# ─────────────────────────────────────────────────────────────────────
# GLOBAL SINGLETON — mirrors event_store.py's get_event_store() pattern.
# ─────────────────────────────────────────────────────────────────────

OwnershipRepo = PipelineOwnershipRepository | PostgresPipelineOwnershipRepository
_pipeline_ownership_repo: OwnershipRepo | None = None
_backfill_done = False


def get_pipeline_ownership_repo(
    db_path: str | Path | None = None,
) -> OwnershipRepo:
    """Get or create the global pipeline ownership repository.

    When db_path is not given and the event store is Postgres
    (EVENT_STORE_BACKEND=postgres with DATABASE_URL), ownership lives in the
    ``pipeline_owners`` table beside the events. Otherwise it shares the SQLite
    EventStore's file, so ownership records live alongside the aggregates they
    describe.
    """
    global _pipeline_ownership_repo
    if _pipeline_ownership_repo is None:
        if db_path is None:
            from reasoner.core.settings import settings

            if settings.EVENT_STORE_BACKEND == "postgres" and settings.DATABASE_URL:
                _pipeline_ownership_repo = PostgresPipelineOwnershipRepository(
                    settings.DATABASE_URL
                )
                return _pipeline_ownership_repo
            from reasoner.infrastructure.persistence.event_store import get_event_store
            event_store = get_event_store()
            db_path = getattr(event_store, "db_path", None)
        _pipeline_ownership_repo = PipelineOwnershipRepository(db_path=db_path)
    return _pipeline_ownership_repo


async def ensure_pipeline_ownership_backfilled() -> None:
    """Run the legacy-JSON backfill once per process.

    Idempotent and safe to call on every request: no-ops immediately once
    the first successful backfill has run. If that attempt fails (e.g. a
    transient disk error), the next call retries rather than giving up for
    the rest of the process lifetime.
    """
    global _backfill_done
    if _backfill_done:
        return
    try:
        await get_pipeline_ownership_repo().backfill_from_json()
        _backfill_done = True
    except Exception:
        logger.warning(
            "Pipeline ownership backfill failed; will retry on next access",
            exc_info=True,
        )


def reset_pipeline_ownership_repo() -> None:
    """Reset the global singleton and backfill flag (for testing)."""
    global _pipeline_ownership_repo, _backfill_done
    _pipeline_ownership_repo = None
    _backfill_done = False

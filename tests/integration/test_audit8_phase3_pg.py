"""Audit 8 phase 3 against a real Postgres: event store, migrations, ownership.

Runs only when REASONER_TEST_PG_DSN points at a disposable server, for example the local
`reasoner-pg-test` container:
    REASONER_TEST_PG_DSN=postgresql://postgres:test@127.0.0.1:55499/reasoner_test
(127.0.0.1, not localhost: on Windows localhost tries ::1 first, and where Docker's
IPv6 port forward does not answer, each connection waits 21s before falling back.)
Every scenario uses its own throwaway database.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid

import pytest

from reasoner.core.events.domain_events import PipelineEventType as T
from reasoner.core.events.domain_events import SaaSEventType, make_event
from reasoner.core.exceptions import EventVersionConflictError
from tests.integration.ownership_contract import exercise_ownership_contract
from tests.integration.test_alembic_schema_contract import (
    ROOT,
    _alembic_env,
    _alembic_upgrade,
    _fresh_database,
)

DSN = os.environ.get("REASONER_TEST_PG_DSN")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not DSN, reason="REASONER_TEST_PG_DSN not set"),
]


def _event(aggregate_id: str, version: int):
    return make_event(T.PHASE_COMPLETED, aggregate_id=aggregate_id, version=version, phase_name="p")


def _run_id() -> str:
    return f"run-{uuid.uuid4().hex[:10]}"


async def _close_pools() -> None:
    from reasoner.infrastructure.persistence.pg_pool import close_shared_pools

    await close_shared_pools()


# ── WS6-1: boot DDL under concurrency ─────────────────────────────────────────────


async def test_eight_concurrent_store_inits_each_persist_their_first_event():
    from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore

    async with _fresh_database() as dsn:
        stores = [PostgreSQLEventStore(connection_string=dsn, pool_size=2) for _ in range(8)]
        runs = [_run_id() for _ in stores]
        try:
            await asyncio.gather(
                *(s.save_events([_event(r, 1)]) for s, r in zip(stores, runs, strict=True))
            )
            counts = [len(await stores[0].get_events(r)) for r in runs]
        finally:
            for s in stores:
                await s.close()
            await _close_pools()
        assert counts == [1] * 8


# ── WS1-2 / WS6-7: one event per (aggregate, version) ─────────────────────────────


async def test_a_repeated_version_is_a_conflict_on_postgres():
    from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore

    async with _fresh_database() as dsn:
        store = PostgreSQLEventStore(connection_string=dsn, pool_size=2)
        try:
            batch_run, calls_run, audit_run = _run_id(), _run_id(), _run_id()

            with pytest.raises(EventVersionConflictError):
                await store.save_events(
                    [_event(batch_run, 1), _event(batch_run, 2), _event(batch_run, 2)]
                )
            assert await store.get_events(batch_run) == []  # the batch is all or nothing

            await store.save_events([_event(calls_run, 1), _event(calls_run, 2)])
            with pytest.raises(EventVersionConflictError):
                await store.save_events([_event(calls_run, 2)])
            assert [e.version for e in await store.get_events(calls_run)] == [1, 2]

            # Version 0 is the event bus's audit copy and may repeat.
            await store.save_events(
                [_event(audit_run, 0), _event(audit_run, 0), _event(audit_run, 1)]
            )
            assert [e.version for e in await store.get_events(audit_run)] == [1]
        finally:
            await store.close()
            await _close_pools()


# ── WS6-8: an INVALID concurrent index is replaced, not skipped ───────────────────


async def _build_with_helper(dsn: str, name: str, create_sql: str) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy.ext.asyncio import create_async_engine

    from reasoner.infrastructure.persistence.migration_helpers import build_index_concurrently

    def run(sync_conn) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            build_index_concurrently(name, create_sql)

    engine = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://", 1))
    try:
        async with engine.connect() as conn:
            await conn.run_sync(run)
    finally:
        await engine.dispose()


async def _index_valid(conn, name: str) -> bool | None:
    return await conn.fetchval(
        "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass($1)", name
    )


async def test_an_invalid_index_is_replaced_by_a_valid_one():
    import asyncpg

    create = "CREATE UNIQUE INDEX CONCURRENTLY uq_t_c ON t(c);"
    async with _fresh_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("CREATE TABLE t (c int); INSERT INTO t VALUES (1), (1);")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(create)
            assert await _index_valid(conn, "uq_t_c") is False  # the leftover IF NOT EXISTS skips

            # Duplicates still there: the build fails again and says so.
            with pytest.raises(Exception, match="uq_t_c|unique|duplicate"):
                await _build_with_helper(dsn, "uq_t_c", create)

            await conn.execute("DELETE FROM t WHERE ctid = (SELECT min(ctid) FROM t)")
            await _build_with_helper(dsn, "uq_t_c", create)
            assert await _index_valid(conn, "uq_t_c") is True

            # A valid index is left alone.
            await _build_with_helper(dsn, "uq_t_c", create)
            assert await _index_valid(conn, "uq_t_c") is True
        finally:
            await conn.close()


# ── WS6-2: the search index is gone; the migration stops on duplicate versions ────


def _alembic(dsn: str, target: str, sqlite_path: str | None = None) -> subprocess.CompletedProcess:
    env = _alembic_env(dsn, sqlite_path)
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", target],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )


async def test_upgrade_drops_the_search_index_and_builds_the_version_index():
    import asyncpg

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        conn = await asyncpg.connect(dsn)
        try:
            assert await conn.fetchval("SELECT to_regclass('idx_events_search')") is None
            version_index = await conn.fetchval("SELECT to_regclass('uq_events_aggregate_version')")
            assert version_index is not None
        finally:
            await conn.close()


async def test_the_version_migration_stops_on_duplicates_and_names_them():
    import asyncpg

    async with _fresh_database() as dsn:
        before = _alembic(dsn, "20261114_000800")
        assert before.returncode == 0, before.stderr[-1500:]
        conn = await asyncpg.connect(dsn)
        try:
            for _ in range(2):
                await conn.execute(
                    "INSERT INTO events (event_id, event_type, aggregate_id, aggregate_type, "
                    "version, timestamp, payload) "
                    "VALUES ($1, 'x', 'dup-run', 'pipeline', 2, 0, '{}')",
                    uuid.uuid4(),
                )
        finally:
            await conn.close()

        result = _alembic(dsn, "head")

        assert result.returncode != 0
        assert "dup-run v2" in result.stderr


# ── WS6-4 / WS6-5: Postgres ownership, and erase leaves nothing behind ────────────


async def test_the_ownership_revision_copies_the_sqlite_rows_once(tmp_path):
    import sqlite3

    import asyncpg

    db = tmp_path / "events.db"
    raw = sqlite3.connect(db)
    raw.execute("CREATE TABLE pipeline_owners (pipeline_id TEXT, user_id TEXT, run_id TEXT)")
    raw.execute(
        "INSERT INTO pipeline_owners VALUES ('old-run', 'u1', 'old-run'), ('anon', NULL, 'r')"
    )
    raw.commit()
    raw.close()

    async with _fresh_database() as dsn:
        result = _alembic(dsn, "head", sqlite_path=str(db))
        assert result.returncode == 0, result.stderr[-1500:]
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch("SELECT pipeline_id, user_id FROM pipeline_owners ORDER BY 1")
        finally:
            await conn.close()

    assert [tuple(r) for r in rows] == [("anon", None), ("old-run", "u1")]
    # Read-only: the SQLite rows are still there.
    raw = sqlite3.connect(db)
    assert raw.execute("SELECT count(*) FROM pipeline_owners").fetchone()[0] == 2
    raw.close()


async def test_the_postgres_ownership_repo_meets_the_port_contract():
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        PostgresPipelineOwnershipRepository,
    )

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        try:
            await exercise_ownership_contract(PostgresPipelineOwnershipRepository(dsn))
        finally:
            await _close_pools()


async def test_erase_removes_every_event_and_the_ownership_row(monkeypatch):
    import asyncpg

    from reasoner.core.settings import settings
    from reasoner.infrastructure.persistence import pipeline_ownership_repo as owners
    from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "postgres")
        monkeypatch.setattr(settings, "DATABASE_URL", dsn)
        owners.reset_pipeline_ownership_repo()
        store = PostgreSQLEventStore(connection_string=dsn, pool_size=2)
        run, user = _run_id(), f"user-{uuid.uuid4().hex[:8]}"
        try:
            await owners.get_pipeline_ownership_repo().set_owner(run, user, run)
            await store.save_events([
                _event(run, 1),
                make_event(
                    SaaSEventType.SPEND_CAP_EXCEEDED, aggregate_id=run, version=1,
                    metadata={"cap_type": "per_run", "cap_amount": 0.05, "total_cost": 0.06},
                ),
            ])
            assert await store.list_aggregate_ids_for_user(user) == [run]

            await store.delete_aggregate(run)

            conn = await asyncpg.connect(dsn)
            try:
                count = "SELECT count(*) FROM events WHERE aggregate_id = $1"
                assert await conn.fetchval(count, run) == 0
                assert await conn.fetchval(count, user) == 0
                assert await conn.fetchval("SELECT count(*) FROM pipeline_owners") == 0
            finally:
                await conn.close()
        finally:
            owners.reset_pipeline_ownership_repo()
            await store.close()
            await _close_pools()

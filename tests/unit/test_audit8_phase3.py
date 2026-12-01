"""Audit 8 phase 3: event store, Postgres and storage configuration.

Live-Postgres counterparts are in tests/integration/test_audit8_phase3_pg.py.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from reasoner.core.events.domain_events import PipelineEventType, make_event
from reasoner.core.exceptions import EventVersionConflictError

# ── WS1-2 / WS6-7: one event per (aggregate, version), SQLite side ────────────────


def _event(aggregate_id: str, version: int):
    return make_event(
        PipelineEventType.PHASE_COMPLETED,
        aggregate_id=aggregate_id,
        version=version,
        phase_name=f"p{version}",
    )


@pytest.fixture
def sqlite_store(tmp_path: Path):
    from reasoner.infrastructure.persistence.event_store import EventStore

    store = EventStore(db_path=tmp_path / "events.db")
    yield store
    store.close()


@pytest.mark.asyncio
async def test_a_repeated_version_in_one_batch_is_a_conflict(sqlite_store):
    run = "run-dup-batch"
    with pytest.raises(EventVersionConflictError):
        await sqlite_store.save_events([_event(run, 1), _event(run, 2), _event(run, 2)])
    # The failed batch is rolled back whole: replay never sees a half-written stream.
    assert await sqlite_store.get_events(run) == []


@pytest.mark.asyncio
async def test_a_repeated_version_across_calls_is_a_conflict(sqlite_store):
    run = "run-dup-calls"
    await sqlite_store.save_events([_event(run, 1), _event(run, 2)])
    with pytest.raises(EventVersionConflictError):
        await sqlite_store.save_events([_event(run, 2)])
    assert [e.version for e in await sqlite_store.get_events(run)] == [1, 2]


@pytest.mark.asyncio
async def test_version_zero_audit_copies_may_repeat(sqlite_store):
    run = "run-audit"
    await sqlite_store.save_events([_event(run, 0), _event(run, 0), _event(run, 1)])
    assert [e.version for e in await sqlite_store.get_events(run)] == [1]


def test_the_unique_index_is_created_when_the_table_is_clean(sqlite_store):
    row = sqlite_store._get_connection().execute(
        "SELECT sql FROM sqlite_master WHERE name = 'uq_events_aggregate_version'"
    ).fetchone()
    assert row is not None and "WHERE version > 0" in row[0]


def test_existing_duplicates_skip_the_index_and_do_not_stop_boot(tmp_path, caplog):
    from reasoner.infrastructure.persistence.event_store_connection import EventStoreConnection

    db = tmp_path / "old.db"
    conn = EventStoreConnection(db)
    conn.init_db()
    raw = conn._get_connection()
    raw.execute("DROP INDEX uq_events_aggregate_version")
    cols = "event_id, event_type, aggregate_id, aggregate_type, version, timestamp, payload"
    for n in range(2):
        raw.execute(
            f"INSERT INTO events ({cols}) VALUES (?, 'x', 'a1', 'pipeline', 2, 0.0, '{{}}')",
            (f"e{n}",),
        )
    raw.commit()
    conn.close()

    caplog.set_level("ERROR")
    again = EventStoreConnection(db)
    again.init_db()
    names = {r[0] for r in again._get_connection().execute("SELECT name FROM sqlite_master")}
    again.close()
    assert "uq_events_aggregate_version" not in names
    assert any("duplicate" in r.getMessage().lower() for r in caplog.records)



def test_an_existing_index_skips_the_duplicate_scan(tmp_path):
    from reasoner.infrastructure.persistence.event_store_connection import EventStoreConnection

    conn = EventStoreConnection(tmp_path / "e.db")
    conn.init_db()
    raw = conn._get_connection()
    statements: list[str] = []
    raw.set_trace_callback(statements.append)
    conn._ensure_version_unique_index(raw)
    raw.set_trace_callback(None)
    conn.close()

    assert not any("GROUP BY" in sql for sql in statements)


def test_ownership_rows_are_read_from_sqlite_without_writing(tmp_path):
    import sqlite3

    from reasoner.infrastructure.persistence.pipeline_ownership_repo import read_sqlite_owners

    db = tmp_path / "events.db"
    assert read_sqlite_owners(db) == []  # no file
    sqlite3.connect(db).close()
    assert read_sqlite_owners(db) == []  # no table
    raw = sqlite3.connect(db)
    raw.execute("CREATE TABLE pipeline_owners (pipeline_id TEXT, user_id TEXT, run_id TEXT)")
    raw.execute("INSERT INTO pipeline_owners VALUES ('p1', 'u1', 'r1'), ('p2', NULL, 'r2')")
    raw.commit()
    raw.close()

    assert sorted(read_sqlite_owners(db)) == [("p1", "u1", "r1"), ("p2", None, "r2")]


# ── WS6-4: ownership contract, SQLite repo (the Postgres repo runs it live) ───────


@pytest.mark.asyncio
async def test_sqlite_ownership_repo_meets_the_port_contract(tmp_path):
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        PipelineOwnershipRepository,
    )
    from tests.integration.ownership_contract import exercise_ownership_contract

    repo = PipelineOwnershipRepository(tmp_path / "o.db")
    try:
        await exercise_ownership_contract(repo)
    finally:
        repo.close()


def test_postgres_is_chosen_when_the_event_store_is_postgres(monkeypatch):
    from reasoner.core.settings import settings
    from reasoner.infrastructure.persistence import pipeline_ownership_repo as mod
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        PostgresPipelineOwnershipRepository,
    )

    mod.reset_pipeline_ownership_repo()
    monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "postgres")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    try:
        assert isinstance(mod.get_pipeline_ownership_repo(), PostgresPipelineOwnershipRepository)
    finally:
        mod.reset_pipeline_ownership_repo()


# ── WS6-5: the spend-cap event is keyed by the run, never by the user ─────────────


async def _halt_and_capture(monkeypatch, run_id: str, subject: str):
    from reasoner.application.event_bus import bus as bus_module
    from reasoner.domain.pipeline_state import PipelineState
    from reasoner.infrastructure.llm.executor import LLMExecutor

    captured = []

    class _Bus:
        async def publish(self, event):
            captured.append(event)

    monkeypatch.setattr(bus_module, "get_event_bus", lambda: _Bus())
    executor = LLMExecutor(router=None, phase_configs={}, token_cache=None, caching_enabled=False)
    state = PipelineState(problem="x")  # no conversation id: the old key was the user id
    state.run_id = run_id
    state.billing_subject = subject
    await executor._halt_on_cap(state, "per_run", 0.05, 0.06, subject)
    return captured


@pytest.mark.asyncio
async def test_spend_cap_event_names_the_run_and_not_the_billing_subject(monkeypatch):
    (event,) = await _halt_and_capture(monkeypatch, "run-123", "user-secret-id")

    assert event.aggregate_id == "run-123"
    assert "user-secret-id" not in repr(event)


@pytest.mark.asyncio
async def test_erasing_the_run_leaves_no_row_that_mentions_the_user(sqlite_store, monkeypatch):
    events = await _halt_and_capture(monkeypatch, "run-erase", "user-secret-id")
    await sqlite_store.save_events(events)
    conn = sqlite_store._get_connection()
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1

    await sqlite_store.delete_aggregate("run-erase")

    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


# ── WS5-12: the dead-letter repository issues no DDL ──────────────────────────────


@pytest.mark.asyncio
async def test_deadletter_repo_issues_no_ddl():
    from reasoner.infrastructure.persistence.billing_deadletter_repo import (
        PostgresBillingDeadLetterRepo,
    )

    statements: list[str] = []

    class _Conn:
        async def execute(self, sql, *args):
            statements.append(sql)
            return "DELETE 0"

        async def fetchval(self, sql, *args):
            statements.append(sql)

        async def fetch(self, sql, *args):
            statements.append(sql)
            return []

        async def fetchrow(self, sql, *args):
            statements.append(sql)

    class _Acquire:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def acquire(self, timeout=None):
            return _Acquire()

    repo = PostgresBillingDeadLetterRepo(_Pool())
    assert not hasattr(repo, "_ensure_table")
    await repo.record_failure("stripe", "invoice.paid", {"id": "evt_1"}, "boom")
    await repo.list_failures()

    ddl = [s for s in statements if s.strip().upper().startswith(("CREATE", "ALTER", "DROP"))]
    assert statements and ddl == []


# ── WS5-7: probe pool lifecycle and the connection budget ─────────────────────────


class _Pool:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False

    async def fetchval(self, _sql):
        if self.fail:
            raise ConnectionError("db down")
        return 1

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_a_failing_probe_closes_its_pool_instead_of_leaking_it(monkeypatch):
    from reasoner.application.services import health_service

    pool = _Pool(fail=True)
    monkeypatch.setattr(health_service, "_health_postgres_pool", pool)

    result = await health_service._probe_postgres("postgresql://x/y", is_admin=False)

    assert result == {"status": "error"}
    assert pool.closed is True
    assert health_service._health_postgres_pool is None


@pytest.mark.asyncio
async def test_two_probes_racing_to_create_keep_one_pool(monkeypatch):
    import asyncpg

    from reasoner.application.services import health_service

    created: list[_Pool] = []

    async def fake_create_pool(*_a, **_k):
        await asyncio.sleep(0.01)
        pool = _Pool()
        created.append(pool)
        return pool

    monkeypatch.setattr(health_service, "_health_postgres_pool", None)
    monkeypatch.setattr(asyncpg, "create_pool", fake_create_pool)

    await asyncio.gather(
        health_service._probe_postgres("postgresql://x/y", False),
        health_service._probe_postgres("postgresql://x/y", False),
    )

    assert len(created) == 2
    assert [p.closed for p in created].count(True) == 1
    assert health_service._health_postgres_pool in created
    await health_service.close_health_pool()


@pytest.mark.asyncio
async def test_a_late_failure_does_not_close_a_newer_probes_pool(monkeypatch):
    from reasoner.application.services import health_service

    old, new = _Pool(), _Pool()
    # Another probe already closed `old` and opened `new`, which it is using now.
    monkeypatch.setattr(health_service, "_health_postgres_pool", new)

    await health_service.close_health_pool(old)

    assert new.closed is False
    assert health_service._health_postgres_pool is new
    await health_service.close_health_pool()
    assert new.closed is True


@pytest.mark.parametrize(
    ("workers", "pool", "max_conn", "fits"),
    [(8, 8, 100, True), (8, 10, 100, False), (2, 8, 100, True), (1, 8, 20, False),
     (8, 8, 90, False)],
)
def test_connection_budget(workers, pool, max_conn, fits):
    from reasoner.infrastructure.persistence.pg_pool import connection_budget_problem

    problem = connection_budget_problem(workers, pool, max_conn)
    assert (problem is None) is fits
    if problem:
        assert str(workers * (pool + 2)) in problem and str(max_conn) in problem


# ── WS6-11 and WS5-7 at startup ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_production_refuses_the_sqlite_event_store(monkeypatch):
    from reasoner import api
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "sqlite")
    with pytest.raises(RuntimeError, match="sqlite"):
        await api._check_storage_config(2)


@pytest.mark.asyncio
async def test_development_may_use_sqlite(monkeypatch):
    from reasoner import api
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "sqlite")
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    await api._check_storage_config(2)


@pytest.mark.asyncio
async def test_startup_fails_when_the_connection_budget_is_exceeded(monkeypatch):
    from reasoner import api
    from reasoner.core.settings import settings
    from reasoner.infrastructure.persistence import pg_pool

    async def over_budget(_dsn, workers):
        return pg_pool.connection_budget_problem(workers, 10, 100)

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "postgres")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setattr(pg_pool, "check_connection_budget", over_budget)

    with pytest.raises(RuntimeError, match="connections"):
        await api._check_storage_config(8)


@pytest.mark.asyncio
async def test_an_unreachable_database_does_not_stop_startup_on_the_budget_check(monkeypatch):
    from reasoner import api
    from reasoner.core.settings import settings
    from reasoner.infrastructure.persistence import pg_pool

    async def unreachable(_dsn, _workers):
        raise ConnectionRefusedError("no db")

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "EVENT_STORE_BACKEND", "postgres")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setattr(pg_pool, "check_connection_budget", unreachable)

    await api._check_storage_config(8)

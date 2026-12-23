"""PostgreSQLEventStore against a real Postgres (PER-1, PER-4).

The existing Postgres tests mock the pool, so none of this ever ran. The DDL
was invalid (a unique constraint on a partitioned table without the partition
key), so the store could never initialize. Nothing initialized it anyway.

Runs only when REASONER_TEST_PG_DSN points at a disposable database, for
example:
    docker run -d -e POSTGRES_PASSWORD=test -e POSTGRES_DB=reasoner_test \
        -p 55499:5432 postgres:16
    REASONER_TEST_PG_DSN=postgresql://postgres:test@127.0.0.1:55499/reasoner_test
(127.0.0.1, not localhost: on Windows localhost tries ::1 first, and where Docker's
IPv6 port forward does not answer, each connection waits 21s before falling back.)
"""

from __future__ import annotations

import contextlib
import os
import uuid

import pytest

DSN = os.environ.get("REASONER_TEST_PG_DSN")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="REASONER_TEST_PG_DSN not set"),
]


@contextlib.asynccontextmanager
async def _store():
    """Open and close inside the test's own event loop (a fixture's teardown ran
    on a closed loop)."""
    from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore

    s = PostgreSQLEventStore(connection_string=DSN, pool_size=2)
    try:
        yield s
    finally:
        await s.close()


def _event(event_type, aggregate_id, version, **kw):
    from reasoner.core.events.domain_events import make_event

    return make_event(event_type, aggregate_id=aggregate_id, version=version, **kw)


async def _aggregate_row(store, aggregate_id):
    pool = await store._ready()
    return await pool.fetchrow(
        "SELECT status, current_version FROM aggregates WHERE aggregate_id = $1", aggregate_id
    )


@pytest.mark.asyncio
async def test_store_initializes_on_first_use_and_round_trips():
    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        # No initialize() call: the first save must set the pool up itself.
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p", preset="x")])
        await store.save_events([_event(T.PHASE_COMPLETED, run, 2, phase_name="Synthesis")])

        events = await store.get_events(run)
        assert [e.version for e in events] == [1, 2]
        assert events[0].problem == "p"


@pytest.mark.asyncio
async def test_initialize_is_idempotent():
    async with _store() as store:
        await store.initialize()
        pool = store._pool
        await store.initialize()
        assert store._pool is pool, "a second initialize must not open a second pool"


@pytest.mark.asyncio
async def test_saving_the_same_event_twice_stores_it_once():
    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        ev = _event(T.PIPELINE_STARTED, run, 1, problem="p")
        await store.save_events([ev])
        await store.save_events([ev])
        assert len(await store.get_events(run)) == 1


@pytest.mark.asyncio
async def test_saas_events_have_a_partition():
    async with _store() as store:
        from reasoner.core.events.domain_events import SaaSEventType

        await store.save_events([_event(SaaSEventType.USER_REGISTERED, f"user-{uuid.uuid4().hex[:8]}", 1)])


@pytest.mark.asyncio
async def test_a_late_event_does_not_reopen_a_completed_run():
    async with _store() as store:
        """PER-4: the upsert overwrote status with "running" and the version with a lower one."""
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p")])
        await store.save_events([_event(T.PIPELINE_COMPLETED, run, 5)])
        await store.save_events([_event(T.PHASE_COMPLETED, run, 3, phase_name="late")])

        row = await _aggregate_row(store, run)
        assert row["status"] == "completed"
        assert row["current_version"] == 5


@pytest.mark.asyncio
async def test_a_late_start_copy_does_not_reopen_a_completed_run():
    async with _store() as store:
        """Audit 4 F3: the bus's version-0 copy of PipelineStarted, landing after
        completion, set the row back to running."""
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p")])
        await store.save_events([_event(T.PIPELINE_COMPLETED, run, 2)])
        await store.save_events([_event(T.PIPELINE_STARTED, run, 0, problem="")])

        assert (await _aggregate_row(store, run))["status"] == "completed"


@pytest.mark.asyncio
async def test_version_zero_records_leave_the_row_alone():
    async with _store() as store:
        """The row follows the replayed stream only: a refused run's version-0
        failure marked another caller's live run failed, and the bus's copies
        made rows for aggregate ids that never had a stream."""
        from reasoner.core.events.domain_events import PipelineEventType as T

        run, orphan = (f"run-{uuid.uuid4().hex[:8]}" for _ in range(2))
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p")])
        await store.save_events([_event(T.PIPELINE_FAILED, run, 0, error="refused")])
        await store.save_events([_event(T.PHASE_STARTED, orphan, 0, phase_name="x")])

        assert (await _aggregate_row(store, run))["status"] == "running"
        assert await _aggregate_row(store, orphan) is None


@pytest.mark.asyncio
async def test_audit_rows_pruned_and_versioned_rows_kept():
    """Audit-5 decision Q6: version-0 audit rows age out; replayable rows stay."""
    from datetime import UTC, datetime, timedelta

    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p", preset="x")])
        await store.save_events([_event(T.PHASE_COMPLETED, run, 0, phase_name="audit")])
        future = datetime.now(tz=UTC) + timedelta(days=1)

        assert await store.count_eligible_audit_events(future) >= 1
        while await store.prune_audit_events_before(future, batch_size=500):
            pass

        assert await store.count_eligible_audit_events(future) == 0
        assert [e.version for e in await store.get_events(run)] == [1]


@pytest.mark.asyncio
async def test_prune_removes_a_crashed_runs_history_and_keeps_a_live_one():
    """A run still "running" long past retention crashed; one active now is kept."""
    from datetime import UTC, datetime, timedelta

    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        crashed, live = (f"run-{uuid.uuid4().hex[:8]}" for _ in range(2))
        for run in (crashed, live):
            started = _event(T.PIPELINE_STARTED, run, 1, problem="p", preset="x")
            await store.save_events([started])
        pool = await store._ready()
        await pool.execute(
            "UPDATE aggregates SET updated_at = '2000-01-01' WHERE aggregate_id = $1", crashed
        )

        cutoff = datetime.now(tz=UTC) - timedelta(days=1)
        while await store.prune_events_before(cutoff, batch_size=500):
            pass

        assert await store.get_events(crashed) == []
        assert await _aggregate_row(store, crashed) is None
        assert [e.version for e in await store.get_events(live)] == [1]
        assert (await _aggregate_row(store, live))["status"] == "running"


@pytest.mark.asyncio
async def test_prune_takes_whole_runs_so_no_version_gap_is_left():
    """Batches cut by row left a run half pruned, which replay rejects (I14)."""
    from datetime import UTC, datetime, timedelta

    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        runs = [f"run-{uuid.uuid4().hex[:8]}" for _ in range(2)]
        for run in runs:
            await store.save_events(
                [_event(T.PIPELINE_STARTED, run, v, problem="p", preset="x") for v in (1, 2, 3)]
            )
        pool = await store._ready()
        await pool.execute(
            "UPDATE aggregates SET updated_at = '2000-01-01' WHERE aggregate_id = ANY($1)", runs
        )
        cutoff = datetime.now(tz=UTC) - timedelta(days=1)
        while True:
            deleted = await store.prune_events_before(cutoff, batch_size=2)
            for run in runs:
                assert len(await store.get_events(run)) in (0, 3)
            if deleted < 2:
                break
        assert [await store.get_events(run) for run in runs] == [[], []]


@pytest.mark.asyncio
async def test_aggregate_state_and_event_count_match_the_sqlite_store():
    """Neither existed on Postgres: the GDPR export raised, and a resumed run
    numbered from 1 so every append conflicted (infrastructure audit I3, I5)."""
    async with _store() as store:
        from reasoner.core.events.domain_events import PipelineEventType as T

        run = f"run-{uuid.uuid4().hex[:8]}"
        assert await store.get_aggregate_state(run) is None
        assert await store.count_events(run) == 0
        await store.save_events([_event(T.PIPELINE_STARTED, run, 1, problem="p", preset="x")])
        await store.save_events([_event(T.PHASE_COMPLETED, run, 2, phase_name="Synthesis")])

        state = await store.get_aggregate_state(run)
        assert state["version"] == 2 and state["problem"] == "p"
        assert await store.count_events(run) == 2


@pytest.mark.asyncio
async def test_dead_lettered_webhooks_can_be_listed_for_replay():
    """asyncpg returns jsonb as text and dict() of a str raised ValueError, so the
    admin replay could never read a failed webhook back (infrastructure audit I2)."""
    from pathlib import Path

    import asyncpg

    from reasoner.infrastructure.persistence.billing_deadletter_repo import (
        PostgresBillingDeadLetterRepo,
    )

    ddl = Path(__file__).resolve().parents[2] / "migrations" / "004_failed_webhook_events.sql"
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=1)
    try:
        await pool.execute(ddl.read_text(encoding="utf-8"))
        provider = f"test-{uuid.uuid4().hex[:8]}"
        repo = PostgresBillingDeadLetterRepo(pool)
        await repo.record_failure(provider, "checkout.session.completed", {"id": "evt_1", "n": 2}, "boom")

        [row] = await repo.list_failures(provider=provider)
        assert row.payload == {"id": "evt_1", "n": 2}
    finally:
        await pool.execute("DELETE FROM failed_webhook_events WHERE provider LIKE 'test-%'")
        await pool.close()

"""Audit 4: event replay, the event bus and the Postgres pool.

F1 the bus's audit copy kept the problem and the answer; F2 a version gap
raised a bare ValueError the resume route returned as a 200; F3 a late audit
copy reopened a finished run's row; F4 a failed copy was swallowed; F5 stop()
lost the in-flight event and leaked lanes after a worker crash; F6 publish
tasks had no strong reference; F7 a failed schema init was never retried;
F8 a replaced pool's connections leaked; F10 a renamed snapshot field raised.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from reasoner.core.aggregates.pipeline import PipelineAggregate
from reasoner.core.events.domain_events import DomainEvent, EventType, make_event
from reasoner.core.events.domain_events import PipelineEventType as T
from reasoner.core.exceptions import EventStoreCorruptionError
from reasoner.infrastructure.persistence import event_store as es_mod

pytestmark = pytest.mark.unit


def _use_store(monkeypatch, store):
    monkeypatch.setattr(
        "reasoner.infrastructure.persistence.event_store.get_event_store",
        lambda *a, **k: store,
    )


# F1
@pytest.mark.asyncio
async def test_audit_copy_drops_problem_and_answer(monkeypatch):
    saved: list = []

    async def _save(events):
        saved.extend(events)

    _use_store(monkeypatch, SimpleNamespace(save_events=_save))
    started = make_event(T.PIPELINE_STARTED, aggregate_id="unknown", version=1,
                         problem="SECRET QUESTION", preset="p")
    done = make_event(T.PIPELINE_COMPLETED, aggregate_id="unknown", version=1,
                      solution={"core_solution": "SECRET ANSWER"})

    await es_mod.persist_all_events(started)
    await es_mod.persist_all_events(done)

    assert saved[0].problem == "" and saved[0].preset == "p" and saved[0].version == 0
    assert saved[1].solution == {}
    assert started.problem == "SECRET QUESTION", "the live event is not modified"


# F4
@pytest.mark.asyncio
async def test_failed_audit_copy_reaches_the_bus(monkeypatch):
    _use_store(monkeypatch, SimpleNamespace(save_events=AsyncMock(side_effect=OSError("db down"))))
    with pytest.raises(OSError):
        await es_mod.persist_all_events(
            make_event(T.PHASE_STARTED, aggregate_id="r", version=1, phase_name="x")
        )


# F2
def test_version_gap_is_corruption_not_a_value_error():
    history = [
        make_event(T.PIPELINE_STARTED, aggregate_id="r", version=1, problem="p"),
        make_event(T.PHASE_COMPLETED, aggregate_id="r", version=3, phase_name="x"),
    ]
    with pytest.raises(EventStoreCorruptionError):
        PipelineAggregate(aggregate_id="r").load_from_history(history)


# F10
def test_snapshot_with_a_retired_field_still_loads():
    from reasoner.infrastructure.persistence.snapshots import SnapshotStrategy

    strategy = SnapshotStrategy.__new__(SnapshotStrategy)
    state = strategy._deserialize_state({"status": "completed", "retired_field": 1})
    assert state.status == "completed"


# F3
@pytest.mark.asyncio
async def test_late_audit_copy_does_not_reopen_a_finished_run(tmp_path):
    store = es_mod.EventStore(tmp_path / "events.db")
    await store.save_events(
        [make_event(T.PIPELINE_STARTED, aggregate_id="r", version=1, problem="p")]
    )
    await store.save_events([make_event(T.PIPELINE_COMPLETED, aggregate_id="r", version=2)])
    # The bus's copy of the start event, persisted late at version 0.
    await store.save_events(
        [make_event(T.PIPELINE_STARTED, aggregate_id="r", version=0, problem="")]
    )

    assert (await store.get_aggregate_state("r"))["status"] == "completed"


@pytest.mark.asyncio
async def test_row_status_comes_only_from_the_replayed_stream(tmp_path):
    """A version-0 record is outside replay, so it must not set the row either.

    The handler writes PipelineFailed at version 0 when execute_run raises
    before its run starts (another caller owns the id, or the id is already
    running). The row said failed while replay, and the run really holding the
    id, said running; with terminal statuses sticky the row never recovered.
    """
    store = es_mod.EventStore(tmp_path / "events.db")
    await store.save_events(
        [make_event(T.PIPELINE_STARTED, aggregate_id="r", version=1, problem="p")]
    )
    await store.save_events([make_event(T.PIPELINE_FAILED, aggregate_id="r", version=0,
                                        error="refused")])
    history = await store.get_events("r")
    aggregate = PipelineAggregate(aggregate_id="r")
    aggregate.load_from_history(history)

    row = await store.get_aggregate_state("r")
    assert row["status"] == aggregate.state_data.status == "running"


@pytest.mark.asyncio
async def test_audit_copies_create_no_pipeline_row(tmp_path):
    """The bus's copies of runs with no conversation id made an "unknown" row."""
    store = es_mod.EventStore(tmp_path / "events.db")
    await store.save_events([make_event(T.PHASE_STARTED, aggregate_id="unknown", version=0,
                                        phase_name="x")])

    assert await store.get_aggregate_state("unknown") is None
    assert await store.count_pipelines() == 0


def test_rows_written_by_version_zero_records_are_rebuilt_once(tmp_path):
    """Rows made before the read model followed replay only: a phantom row with
    no replayed event, and a live run a refused caller marked failed."""
    import sqlite3

    from reasoner.infrastructure.persistence.event_store_connection import EventStoreConnection

    db = tmp_path / "events.db"
    EventStoreConnection(db).init_db()
    conn = sqlite3.connect(db)
    rows = [("unknown", 0, "running"), ("live", 1, "failed"), ("done", 2, "completed")]
    conn.executemany(
        "INSERT INTO aggregates (aggregate_id, aggregate_type, current_version, status, "
        "created_at, updated_at) VALUES (?, 'pipeline', ?, ?, datetime('now'), datetime('now'))",
        rows,
    )
    events = [("e1", "pipeline_started", "live", 1), ("e2", "pipeline_failed", "live", 0),
              ("e3", "pipeline_started", "done", 1), ("e4", "pipeline_completed", "done", 2)]
    conn.executemany(
        "INSERT INTO events (event_id, event_type, aggregate_id, version, timestamp, payload, "
        "created_at) VALUES (?, ?, ?, ?, 0, '{}', datetime('now'))",
        events,
    )
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()

    EventStoreConnection(db).init_db()

    conn = sqlite3.connect(db)
    status = dict(conn.execute("SELECT aggregate_id, status FROM aggregates").fetchall())
    conn.close()
    assert status == {"live": "running", "done": "completed"}


@pytest.mark.asyncio
async def test_refused_run_records_nothing_under_the_owners_id(monkeypatch):
    """execute_run raises OwnershipConflictError before anything runs: the id
    is another caller's pipeline. The handler stored and published a
    PipelineFailed under it, telling every subscriber that run had failed."""
    from reasoner.application.commands import RunPipelineCommand
    from reasoner.application.handlers import handlers as handlers_mod
    from reasoner.core.ports.pipeline_ownership_port import OwnershipConflictError

    published: list = []

    async def _publish(event):
        published.append(event.event_type)

    store = SimpleNamespace(save_events=AsyncMock())
    executor = SimpleNamespace(execute_run=AsyncMock(side_effect=OwnershipConflictError("p1")))
    monkeypatch.setattr(handlers_mod, "_get_event_bus", lambda: SimpleNamespace(publish=_publish))
    monkeypatch.setattr(handlers_mod, "ProviderRouter", MagicMock, raising=False)
    handler = handlers_mod.RunPipelineCommandHandler(
        llm_router=MagicMock(), event_store=store, pipeline_executor=executor
    )
    command = RunPipelineCommand(command_id="p1", timestamp=0.0, problem="q", preset="x")

    with pytest.raises(OwnershipConflictError):
        await handler.handle(command, sse_emit=AsyncMock())

    assert T.PIPELINE_FAILED not in published
    store.save_events.assert_not_called()


def _bus_event() -> DomainEvent:
    return DomainEvent(event_id="e1", event_type=EventType.RESEARCH_STEP_EMITTED,
                       aggregate_id="r", version=1, timestamp=1704067200.0)


# F5
@pytest.mark.asyncio
async def test_stop_dead_letters_the_event_it_cancels(monkeypatch):
    from reasoner.application.event_bus.bus import EventBus

    bus = EventBus()
    await bus.start()
    dead: list[str] = []

    async def _dead_letter(event, error_message, handler_name=""):
        dead.append(error_message)

    monkeypatch.setattr(bus, "_log_to_dead_letter", _dead_letter)
    started = asyncio.Event()

    async def stuck(event):
        started.set()
        await asyncio.sleep(3600)

    bus.subscribe(EventType.RESEARCH_STEP_EMITTED, stuck)
    await bus.publish(_bus_event())
    await asyncio.wait_for(started.wait(), 2)
    monkeypatch.setattr(bus, "drain", AsyncMock())  # skip the 5s drain wait
    await bus.stop()

    assert "Cancelled during shutdown" in dead


@pytest.mark.asyncio
async def test_stop_cancels_lanes_after_a_worker_crash():
    from reasoner.application.event_bus.bus import EventBus

    bus = EventBus()
    bus._dead_letter_enabled = False
    await bus.start()

    async def handler(event):
        pass

    bus.subscribe(EventType.RESEARCH_STEP_EMITTED, handler)
    await bus.publish(_bus_event())
    await asyncio.sleep(0.05)
    lanes = [t for _, t in bus._lanes.values()]
    assert lanes
    bus._running = False  # what _on_worker_exit sets when the worker dies
    await bus.stop()

    assert all(t.done() for t in lanes)


# F6
@pytest.mark.asyncio
async def test_fire_and_forget_publish_is_held_until_done(monkeypatch):
    from reasoner.application.event_bus import bus as bus_mod
    from reasoner.infrastructure.billing import webhooks

    release = asyncio.Event()

    async def _publish(event):
        await release.wait()

    monkeypatch.setattr(bus_mod, "get_event_bus", lambda: SimpleNamespace(publish=_publish))
    monkeypatch.setattr(webhooks, "_get_dead_letter_repo", AsyncMock(return_value=None))

    await webhooks._record_webhook_failure("paypal", "evt", {}, "boom")
    assert len(webhooks._PUBLISH_TASKS) == 1
    release.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert not webhooks._PUBLISH_TASKS


# F7
@pytest.mark.asyncio
async def test_failed_schema_init_is_retried(monkeypatch):
    from reasoner.infrastructure.persistence import postgres_store

    monkeypatch.setattr(postgres_store, "get_shared_pool", AsyncMock(return_value=object()))
    store = postgres_store.PostgreSQLEventStore.__new__(postgres_store.PostgreSQLEventStore)
    store.connection_string = "postgresql://x"
    store._pool = store._read_pool = None
    store.use_read_replica = False
    store._init_schema = AsyncMock(side_effect=OSError("schema"))

    with pytest.raises(OSError):
        await store.initialize()
    assert store._pool is None, "the next _ready() call must initialize again"


def test_pool_is_taken_again_on_a_new_loop(monkeypatch):
    """A pool is bound to its loop: a store reused across asyncio.run() calls
    must take the shared pool for the new loop, not keep the dead loop's."""
    from reasoner.infrastructure.persistence import postgres_store

    monkeypatch.setattr(
        postgres_store, "get_shared_pool", AsyncMock(side_effect=lambda dsn: object())
    )
    store = postgres_store.PostgreSQLEventStore("postgresql://x", circuit_breaker_enabled=False)
    store._init_schema = AsyncMock()

    first = asyncio.run(store._ready())
    old_read, old_lock = MagicMock(), store._init_lock
    store._read_pool = old_read
    second = asyncio.run(store._ready())
    assert first is not second
    old_read.terminate.assert_called_once()
    assert store._read_pool is None
    assert store._init_lock is not old_lock, "the old lock may be bound to the dead loop"

    injected = object()
    store._pool, store._pool_loop = injected, None
    assert asyncio.run(store._ready()) is injected, "a pool set from outside is kept"


@pytest.mark.asyncio
async def test_pool_is_not_handed_out_before_the_schema_exists(monkeypatch):
    """A second caller during first use waits for the schema instead of
    writing to tables that do not exist yet."""
    from reasoner.infrastructure.persistence import postgres_store

    pool = object()
    monkeypatch.setattr(postgres_store, "get_shared_pool", AsyncMock(return_value=pool))
    store = postgres_store.PostgreSQLEventStore("postgresql://x", circuit_breaker_enabled=False)
    gate = asyncio.Event()

    async def init_schema(p):
        await gate.wait()

    store._init_schema = init_schema
    first = asyncio.create_task(store._ready())
    for _ in range(5):
        await asyncio.sleep(0)
    second = asyncio.create_task(store._ready())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not second.done(), "the pool was handed out before the schema existed"

    gate.set()
    assert await first is pool
    assert await second is pool


# F8
def test_replaced_pool_is_terminated(monkeypatch):
    from reasoner.infrastructure.persistence import pg_pool

    old, new = MagicMock(), MagicMock()
    task = MagicMock()
    task.cancelled.return_value = False
    task.exception.return_value = None
    task.result.return_value = new
    slot = pg_pool._Slot(pool=old, loop=object(), task=task)
    monkeypatch.setitem(pg_pool._slots, "dsn", slot)

    pg_pool._on_task_done("dsn", task)

    assert slot.pool is new
    old.terminate.assert_called_once()

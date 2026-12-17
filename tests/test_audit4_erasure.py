"""Audit 4 follow-up: the erasure path.

A live run wrote its events, history and cache back after an erase; a failed
store let later stores remove what the retry needed (the rows webhook dead
letters are found by, the upload list vectors are found through, the sign-in
the user repeats the delete with); and stored audit copies and the SQLite
dead-letter queue kept text from the user's runs.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from reasoner.application.services.data_eraser import UserDataEraser
from reasoner.core.events.domain_events import PipelineEventType as T
from reasoner.core.events.domain_events import make_event
from reasoner.infrastructure.persistence import event_store as es_mod

pytestmark = pytest.mark.unit


class _Store:
    def __init__(self, name, log, *, fail=False, requires=frozenset()):
        self.name, self._log, self._fail, self.requires = name, log, fail, requires

    async def export(self, user_id):
        return None

    async def erase(self, user_id):
        self._log.append(self.name)
        if self._fail:
            raise OSError("down")


@pytest.mark.asyncio
async def test_a_store_is_skipped_when_what_it_requires_failed():
    log: list = []
    stores = [
        _Store("webhook_dead_letter", log, fail=True),
        _Store("events", log),
        _Store("subscriptions", log, requires=frozenset({"webhook_dead_letter"})),
        _Store("identity", log, requires="*"),
    ]

    receipt = await UserDataEraser(stores).erase("u1")

    assert log == ["webhook_dead_letter", "events"]
    assert [f["store"] for f in receipt["failed"]] == [
        "webhook_dead_letter", "subscriptions", "identity",
    ]
    assert receipt["status"] == "partial"


def test_the_registry_declares_what_each_store_needs_first():
    from reasoner.api.user_data import _IdentityStore
    from reasoner.infrastructure.persistence.user_data_local import UploadsStore
    from reasoner.infrastructure.persistence.user_data_pg import pg_user_data_stores

    pg = {s.name: s for s in pg_user_data_stores(lambda: None)}
    assert "webhook_dead_letter" in pg["subscriptions"].requires
    assert pg["profile"].requires == "*" and pg["api_keys"].requires == "*"
    assert UploadsStore.requires == frozenset({"vectors"})
    assert _IdentityStore.requires == "*"


@pytest.fixture
def one_live_run(monkeypatch):
    from reasoner.infrastructure.redis import run_state

    async def _count(owner):
        return 1

    monkeypatch.setattr(run_state._run_state_manager, "count_run_slots", _count)


@pytest.mark.asyncio
async def test_data_erase_is_refused_while_a_run_is_live(one_live_run, monkeypatch):
    from reasoner.api import user_data
    from reasoner.api.routes import gdpr

    log: list = []
    monkeypatch.setattr(user_data, "user_data_stores", lambda: [_Store("events", log)])

    with pytest.raises(HTTPException) as exc:
        await gdpr.erase_user_data(SimpleNamespace(id=uuid.uuid4()))

    assert exc.value.status_code == 409
    assert log == [], "nothing is erased while a run can still write"


@pytest.mark.asyncio
async def test_account_delete_is_refused_while_a_run_is_live(one_live_run, monkeypatch):
    from reasoner.api import saas_router
    from reasoner.infrastructure.persistence import quota_repo_postgres

    def _no_db(*a, **k):
        raise AssertionError("refused before any subscription or log is touched")

    monkeypatch.setattr(quota_repo_postgres, "PostgresQuotaRepository", _no_db)

    with pytest.raises(HTTPException) as exc:
        await saas_router.delete_account(
            SimpleNamespace(client=None, headers={}, state=SimpleNamespace()),
            SimpleNamespace(id=uuid.uuid4()),
            None,
        )

    assert exc.value.status_code == 409


def test_in_flight_count_falls_back_to_this_worker():
    from reasoner.infrastructure.redis.in_memory import RunStateStore

    store = RunStateStore()
    assert store.acquire_owner_slot("u1", "ref-a", limit=5, ttl=60)
    assert store.acquire_owner_slot("u1", "ref-b", limit=5, ttl=-1)  # already expired

    assert store.count_owner_slots("u1") == 1
    assert store.count_owner_slots("someone-else") == 0


@pytest.mark.asyncio
async def test_audit_copy_drops_error_and_option_text(monkeypatch):
    saved: list = []

    async def _save(events):
        saved.extend(events)

    monkeypatch.setattr(
        "reasoner.infrastructure.persistence.event_store.get_event_store",
        lambda *a, **k: SimpleNamespace(save_events=_save),
    )
    failed = make_event(T.PIPELINE_FAILED, aggregate_id="conv-1", version=3,
                        error="cannot parse 'SECRET QUESTION'", phase_at_failure="2")
    started = make_event(T.PIPELINE_STARTED, aggregate_id="conv-1", version=1,
                         problem="SECRET", options={"context": "SECRET"}, preset="p")

    await es_mod.persist_all_events(failed)
    await es_mod.persist_all_events(started)

    assert saved[0].error == "" and saved[0].phase_at_failure == "2"
    assert saved[1].options == {} and saved[1].preset == "p"


@pytest.mark.asyncio
async def test_deleting_a_pipeline_removes_its_dead_letters(tmp_path):
    """Both payload forms the DLQ writes, an id with a quote in it, and no
    over-match: deleting pipeline "p" keeps another run whose preset is 'p'."""
    def event(agg):
        return make_event(T.PIPELINE_STARTED, aggregate_id=agg, version=1,
                          problem="SECRET", preset="p")

    payloads = [
        str(vars(event("run-1"))),   # the serialization-error path
        str(event("bob's-run")),     # the unexpected-error path (dataclass repr)
        str(event("p")),
        str(vars(event("run-2"))),   # another pipeline, preset 'p'
    ]
    store = es_mod.EventStore(tmp_path / "events.db")
    conn = store._get_connection()
    for payload in payloads:
        conn.execute(
            "INSERT INTO dead_letter_queue (event_id, event_type, raw_payload, error) "
            "VALUES (?, ?, ?, ?)",
            ("e", "pipeline_started", payload, "x"),
        )
    conn.commit()

    for agg in ("run-1", "bob's-run", "p"):
        await store.delete_aggregate(agg)

    left = [r[0] for r in conn.execute("SELECT raw_payload FROM dead_letter_queue")]
    assert left == [payloads[3]]


class _FakeRedis:
    """Just enough of Redis for the slot scripts: one set of members per key."""

    def __init__(self):
        self.sets: dict[str, set] = {}

    async def eval(self, script, nkeys, key, *args):
        from reasoner.infrastructure.redis import run_state

        if script == run_state._COUNT_SLOTS_LUA:
            return len(self.sets.get(key, ()))
        self.sets.setdefault(key, set()).add(args[-1])  # the acquire script's member
        return 1


@pytest.mark.asyncio
async def test_in_flight_count_reads_the_key_admission_writes_plus_local_slots():
    from reasoner.infrastructure.redis.run_state import RunStateManager

    runs = RunStateManager()
    runs._redis = _FakeRedis()
    await runs.acquire_run_slot("u1", "ref-a", limit=5, worker_limit=50)
    assert await runs.count_run_slots("u1") == 1

    # A slot taken while Redis was down lives only in this worker's memory.
    runs._store().acquire_owner_slot("u1", "ref-b", limit=5, ttl=60)
    assert await runs.count_run_slots("u1") == 2

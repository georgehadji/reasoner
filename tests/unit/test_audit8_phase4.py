"""Audit 8, phase 4: retention, erase and the maintenance loop.

See docs/plans/audit-remediation-8-2026-11-23.md, Phase 4. The Postgres side
(prunes, the advisory try-lock, export columns, the user-agent scrub) is in
tests/integration/test_audit8_phase4_pg.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from reasoner.api import maintenance
from reasoner.core.settings import settings

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


# ── WS6-3 / WS6-10: what one maintenance pass runs ──────────────────────────────


async def test_one_pass_runs_compaction_neuro_and_every_retention_prune():
    from reasoner.api import cron

    names = {site: job for site, job in maintenance._jobs()}

    assert names["maintenance.event_compaction"] is cron.run_compaction
    assert names["maintenance.neuro"] is cron.run_neuro_maintenance
    for prune in ("query_log_prune", "auth_audit_prune", "processed_webhooks_prune"):
        assert f"maintenance.{prune}" in names


async def test_each_job_runs_once_per_pass(monkeypatch):
    calls: list[str] = []

    def make(site):
        async def job():
            calls.append(site)
            return {}

        return job

    sites = [site for site, _ in maintenance._jobs()]
    monkeypatch.setattr(maintenance, "_jobs", lambda: [(s, make(s)) for s in sites])

    await maintenance._run_jobs()

    assert calls == sites


async def test_the_prunes_report_unavailable_without_a_database(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "", raising=False)

    assert await maintenance._prune_query_log() == {"available": False}
    assert await maintenance._prune_auth_audit() == {"available": False}


# ── WS5-15: Valkey down falls back to a Postgres try-lock ────────────────────────


class _DownPool:
    async def set(self, *args, **kwargs):
        raise ConnectionError("valkey down")


async def test_valkey_down_lets_only_one_worker_run_the_jobs_at_a_time(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://x/y", raising=False)
    monkeypatch.setattr(
        "reasoner.infrastructure.valkey.client.get_valkey_pool", lambda: _DownPool()
    )

    held = asyncio.Lock()

    @asynccontextmanager
    async def fake_try_lock(dsn, key):
        # pg_try_advisory_lock: take it if free, never wait.
        got = not held.locked()
        if got:
            await held.acquire()
        try:
            yield got
        finally:
            if got:
                held.release()

    monkeypatch.setattr(
        "reasoner.infrastructure.persistence.pg_pool.try_advisory_lock", fake_try_lock
    )

    running = 0
    peak = 0
    bodies = 0

    async def job():
        nonlocal running, peak, bodies
        running += 1
        bodies += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {}

    monkeypatch.setattr(maintenance, "_jobs", lambda: [("maintenance.slow", job)])

    await asyncio.gather(*(maintenance.run_maintenance_once() for _ in range(4)))

    assert peak == 1
    assert bodies == 1  # the other three found the lock taken and skipped


async def test_a_broken_postgres_lock_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://x/y", raising=False)
    monkeypatch.setattr(
        "reasoner.infrastructure.valkey.client.get_valkey_pool", lambda: _DownPool()
    )

    @asynccontextmanager
    async def broken(dsn, key):
        raise OSError("postgres down")
        yield  # pragma: no cover

    monkeypatch.setattr("reasoner.infrastructure.persistence.pg_pool.try_advisory_lock", broken)
    ran: list[str] = []

    async def job():
        ran.append("job")
        return {}

    monkeypatch.setattr(maintenance, "_jobs", lambda: [("maintenance.x", job)])

    await maintenance.run_maintenance_once()

    assert ran == []


async def test_the_loop_waits_a_random_jitter_before_its_first_pass(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    passes: list[int] = []

    async def once():
        passes.append(len(sleeps))

    monkeypatch.setattr(maintenance.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(maintenance.secrets, "randbelow", lambda n: 42)
    monkeypatch.setattr(maintenance, "run_maintenance_once", once)

    with pytest.raises(asyncio.CancelledError):
        await maintenance.maintenance_loop()

    assert sleeps == [42.0, maintenance.MAINTENANCE_INTERVAL_SECONDS]
    assert passes == [1]  # the first pass ran after the jitter, not before


# ── WS6-13: erase reaches every per-user Valkey key ─────────────────────────────


class _Valkey:
    def __init__(self, keys):
        self.data = dict.fromkeys(keys, "1")

    async def scan_iter(self, match="*"):
        import fnmatch

        for key in list(self.data):
            if fnmatch.fnmatchcase(key, match):
                yield key

    async def unlink(self, *keys):
        for key in keys:
            self.data.pop(key, None)


def _keys_for(uid: str) -> list[str]:
    from reasoner.api.run_admission import gate_allowance_key
    from reasoner.infrastructure.persistence.cached_subscription_repo import subscription_key

    return [
        gate_allowance_key(uid, "2026-11-30"),
        gate_allowance_key(uid, "2026-12-01"),
        subscription_key(uid),
        f"rate_limit:user:{uid}:tokens",
        f"rate_limit:strict:user:{uid}:minute",
    ]


async def test_valkey_erase_removes_gate_subscription_and_rate_limit_keys():
    from reasoner.api.run_admission import gate_allowance_key_pattern
    from reasoner.infrastructure.persistence.user_data_local import ValkeyStore

    uid, other = str(uuid.uuid4()), str(uuid.uuid4())
    client = _Valkey(_keys_for(uid) + _keys_for(other))

    await ValkeyStore(lambda: client, extra_patterns=(gate_allowance_key_pattern,)).erase(uid)

    assert set(client.data) == set(_keys_for(other))


async def test_the_registered_valkey_store_carries_the_gate_pattern():
    from reasoner.api.user_data import user_data_stores
    from reasoner.infrastructure.persistence.user_data_local import ValkeyStore

    store = next(s for s in user_data_stores() if isinstance(s, ValkeyStore))
    uid = str(uuid.uuid4())
    client = _Valkey(_keys_for(uid))
    store._client = lambda: client

    await store.erase(uid)

    assert client.data == {}


# ── WS5-10: dead letters, per worker, in a configurable directory ───────────────


async def test_the_dead_letter_file_is_per_worker_under_the_configured_dir(monkeypatch, tmp_path):
    from reasoner.application.event_bus import bus

    monkeypatch.setattr(settings, "DEAD_LETTER_DIR", str(tmp_path), raising=False)

    path = bus._dead_letter_path()

    assert path.parent == tmp_path
    assert str(os.getpid()) in path.name


async def test_replay_lists_events_from_every_worker_file(tmp_path):
    from reasoner.application.services.deadletter_replay_service import EventBusReplayService

    def write(name, event_id):
        (tmp_path / name).write_text(
            json.dumps({"event_id": event_id, "event_type": "x"}) + "\n", encoding="utf-8"
        )

    write("dead_letter_events-101.jsonl", "a")
    write("dead_letter_events-202.jsonl", "b")
    write("dead_letter_events-101-20261130_120000.jsonl", "c")

    listed = await EventBusReplayService(dead_letter_dir=tmp_path).list_events()

    assert {e["event_id"] for e in listed["events"]} == {"a", "b", "c"}
    assert listed["total"] == 3


# ── WS5-8: recall reads its indexes off the event loop ─────────────────────────


async def test_recall_does_not_scan_hot_l1_or_l2_on_the_event_loop(tmp_path, monkeypatch):
    import hashlib

    import reasoner.neuro.server as ns
    from reasoner.neuro.config import NeuroConfig, _apply_defaults
    from reasoner.neuro.server import RecallRequest

    class _Embed:
        active_label = "fake"
        status = {"provider": "fake"}

        async def health_check(self):
            return True

        async def embed(self, text, **_):
            return [b / 255.0 for b in hashlib.sha256(text.encode()).digest()[:16]]

        async def generate(self, *a, **k):
            return "{}"

    monkeypatch.setattr(ns.settings, "COHERE_RERANK_ENABLED", False, raising=False)
    monkeypatch.setattr(ns, "create_resilient_embedding", lambda c: _Embed())
    monkeypatch.setattr(ns, "create_resilient_reasoning", lambda c: _Embed())
    cfg = _apply_defaults(NeuroConfig())
    cfg.data_dir = str(tmp_path)
    service = ns.NeuroService(cfg)

    owner = "user-1"
    tenant = await service.tenants.get(ns.tenant_key(owner, None))
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def spy(name, target, attr):
        real = getattr(target, attr)

        def wrapper(*a, **k):
            seen[name] = threading.get_ident()
            return real(*a, **k)

        setattr(target, attr, wrapper)

    spy("hot", tenant["sessions"], "search_hot")
    spy("l1", tenant["l1"], "search")
    spy("l2", tenant["l2"], "search")

    await service.recall_chunks(RecallRequest(prompt="anything", max_results=5), owner=owner)

    assert set(seen) == {"hot", "l1", "l2"}
    assert loop_thread not in seen.values()


# ── D10: the deletion log keeps no user agent ──────────────────────────────────


async def test_delete_account_logs_a_truncated_ip_and_no_user_agent(monkeypatch):
    from reasoner.api import saas_router, user_data
    from reasoner.infrastructure.persistence import quota_repo_postgres

    executed: list[tuple[str, tuple]] = []

    class _Pool:
        async def fetch(self, sql, *args):
            return []

        async def execute(self, sql, *args):
            executed.append((sql, args))

    class _Repo:
        def __init__(self, dsn, pool_size=2):
            pass

        async def _get_pool(self):
            return _Pool()

    monkeypatch.setattr(quota_repo_postgres, "PostgresQuotaRepository", _Repo)
    monkeypatch.setattr(user_data, "user_data_stores", lambda: [])
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://x/y", raising=False)
    request = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.77"),
        headers={"user-agent": "Mozilla/5.0 (fingerprint)"},
        state=SimpleNamespace(),
    )

    await saas_router.delete_account(request, SimpleNamespace(id=uuid.uuid4()), None)

    (sql, args), = [e for e in executed if "INSERT INTO account_deletion_log" in e[0]]
    assert not any("user_agent" in s for s, _ in executed if "account_deletion_log" in s)
    assert "user_agent" not in sql
    assert "203.0.113.0" in args and "203.0.113.77" not in args
    assert not any("Mozilla" in str(a) for a in args)


# ── Past-due grace job: one bad user is skipped, an outage stops the pass ─────


def _grace_job(monkeypatch, users, failing):
    """Run the grace job over ``users``; resyncs of ``failing`` raise. Returns the
    users whose resync was attempted."""
    from reasoner.domain.saas import SubscriptionTier
    from reasoner.infrastructure.persistence import cached_subscription_repo, subscription_repo

    attempted: list[str] = []

    class _Repo:
        def __init__(self, dsn):
            pass

        async def users_past_grace_with_paid_quota(self, cutoff):
            return users

        async def get_subscription_by_user(self, user_id):
            return SimpleNamespace(user_id=user_id)

        async def sync_quota_for_subscription(self, sub):
            attempted.append(sub.user_id)
            if sub.user_id in failing:
                raise RuntimeError("boom")
            # "paid" recovered its payment after the query: it keeps its tier.
            return SubscriptionTier.PRO if sub.user_id == "paid" else SubscriptionTier.FREE

    async def _invalidate(user_id):
        pass

    monkeypatch.setattr(subscription_repo, "PostgresSubscriptionRepository", _Repo)
    monkeypatch.setattr(cached_subscription_repo, "invalidate_subscription", _invalidate)
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://x/y", raising=False)
    return attempted


async def test_grace_job_skips_a_failing_user_and_counts_real_downgrades(monkeypatch, caplog):
    attempted = _grace_job(monkeypatch, ["a", "bad", "paid", "b"], failing={"bad"})

    with caplog.at_level("WARNING"):
        result = await maintenance._expire_past_due_grace()

    assert attempted == ["a", "bad", "paid", "b"]
    assert result == {"downgraded": 2}  # not "bad" (failed), not "paid" (kept its tier)
    assert "user bad" in caplog.text


async def test_grace_job_stops_when_every_resync_fails(monkeypatch):
    users = [f"u{i}" for i in range(10)]
    attempted = _grace_job(monkeypatch, users, failing=set(users))

    with pytest.raises(RuntimeError):
        await maintenance._expire_past_due_grace()

    assert attempted == users[: maintenance._GRACE_MAX_CONSECUTIVE_FAILURES]

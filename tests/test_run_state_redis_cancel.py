"""Stop reaches a run when Redis is healthy (RUN-2).

With Redis up, ``RunStateManager.add`` and ``request_cancel`` each built a
throwaway in-memory store. The run's cancel Event lived only in the first
one, so ``request_cancel`` could never set it, and ``is_active`` read a store
that raises in production. The existing suites run without Redis and only
saw the fallback path.
See docs/plans/audit-remediation-2026-10-20.md, RUN-2.
"""

from __future__ import annotations

import pytest

from reasoner.core.settings import settings
from reasoner.infrastructure.redis.run_state import RunStateManager


class _FakeRedis:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.sets: dict[str, set[str]] = {}
        self.values: dict[str, str] = {}

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    async def sadd(self, key, member):
        self._check()
        self.sets.setdefault(key, set()).add(member)

    async def srem(self, key, member):
        self._check()
        self.sets.setdefault(key, set()).discard(member)

    async def sismember(self, key, member):
        self._check()
        return member in self.sets.get(key, set())

    async def zadd(self, key, scores):
        self._check()
        self.sets.setdefault(key, set()).update(scores)

    async def zrem(self, key, *members):
        self._check()
        self.sets.get(key, set()).difference_update(members)

    async def zremrangebyscore(self, key, low, high):
        self._check()

    async def expire(self, key, ttl):
        self._check()

    async def set(self, key, value, ex=None):
        self._check()
        self.values[key] = value

    async def get(self, key):
        self._check()
        return self.values.get(key)

    async def delete(self, *keys):
        self._check()
        for key in keys:
            self.values.pop(key, None)


def _manager(redis: _FakeRedis) -> RunStateManager:
    mgr = RunStateManager()
    mgr._redis = redis
    return mgr


@pytest.mark.asyncio
async def test_stop_sets_the_run_cancel_event_with_redis_up():
    redis = _FakeRedis()
    mgr = _manager(redis)

    event = await mgr.add("run-1", user_id="u1")
    assert mgr.is_active("run-1")
    assert mgr.get_owner("run-1") == "u1"

    assert await mgr.request_cancel("run-1") is True
    assert event.is_set(), "the run's own cancel event must fire"
    assert "run-1" in redis.sets["cancelled_runs"], "other workers see the flag"

    await mgr.remove("run-1")
    assert not mgr.is_active("run-1")


@pytest.mark.asyncio
async def test_stop_works_in_production_when_redis_is_down(monkeypatch):
    """The local events never needed Redis; only idempotency does."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    mgr = _manager(_FakeRedis(fail=True))

    event = await mgr.add("run-2")
    assert mgr.is_active("run-2")
    assert await mgr.request_cancel("run-2") is True
    assert event.is_set()


@pytest.mark.asyncio
async def test_releases_reach_redis_during_the_breaker_cooldown():
    """A run ending within 5s of any Redis error had its ZREM and owner delete
    skipped by the cooldown: the slot stayed held 15 minutes and run_owner an
    hour (defect audit D10). Releases now make one attempt regardless."""
    import time

    redis = _FakeRedis()
    removed: list[tuple[str, str]] = []

    async def zrem(key, member):
        removed.append((key, member))

    redis.zrem = zrem
    mgr = _manager(redis)
    await mgr.add("run-3", user_id="u3")
    assert "run_owner:run-3" in redis.values

    # Breaker tripped a moment ago: an ordinary op would not even try Redis.
    mgr._redis_ok = False
    mgr._redis_last_fail = time.monotonic()
    assert not mgr._should_try_redis()

    await mgr.release_run_slot("owner-3", "ref-3")
    await mgr.remove("run-3")
    assert removed and removed[0][1] == "ref-3"
    assert "run_owner:run-3" not in redis.values


@pytest.mark.asyncio
async def test_a_forced_release_gives_up_quickly_on_a_hung_redis():
    """Forcing past the cooldown must not hold every teardown for the client's
    socket timeouts during an outage (review of defect audit D10)."""
    import asyncio
    import time

    redis = _FakeRedis()

    async def zrem(key, member):
        await asyncio.sleep(30)

    redis.zrem = zrem
    mgr = _manager(redis)
    started = time.monotonic()
    await mgr.release_run_slot("owner-4", "ref-4")
    assert time.monotonic() - started < 2
    assert mgr._redis_ok is False  # the timeout counts as a Redis failure


@pytest.mark.asyncio
async def test_idempotency_still_refuses_the_fallback_in_production(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    mgr = _manager(_FakeRedis(fail=True))
    mgr._redis_ok = False
    with pytest.raises(RuntimeError):
        await mgr.try_register("client-1")


@pytest.mark.asyncio
async def test_claim_release_and_complete_reach_redis_during_the_cooldown():
    """release() and complete() were not forced: a run ending within 5s of any
    Redis error left its claim "in progress" for the active TTL, so the retry of a
    failed run got 409 instead of running."""
    import time

    redis = _FakeRedis()
    scripts: list[str] = []

    async def eval_(script, numkeys, key, *args):
        scripts.append(key)

    redis.eval = eval_
    mgr = _manager(redis)
    mgr._redis_ok = False
    mgr._redis_last_fail = time.monotonic()
    assert not mgr._should_try_redis()

    await mgr.release("k1", "tok")
    await mgr.complete("k2", "tok")

    assert scripts == ["run:k1", "run:k2"]

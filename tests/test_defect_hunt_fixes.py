"""Regression tests for defects found during autonomous defect hunt V7.

Each test reproduces the original defect (fails without the fix, passes with it).
"""
from __future__ import annotations

import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("CSRF_SECRET", "test-secret-that-is-long-enough-32chars")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key-long-enough-32chars")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-long-enough-32chars")


# ── D1: DegradedLLMResponse.tokens_total and to_dict referenced nonexistent attrs ──

def test_degraded_response_tokens_total() -> None:
    """D1: tokens_total must return sum from metadata, not crash with AttributeError."""
    from reasoner.infrastructure.llm.ports import DegradedLLMResponse

    resp = DegradedLLMResponse(
        text="fallback",
        metadata={"input_tokens": 100, "output_tokens": 50, "model": "m", "finish_reason": "stop"},
        degraded=True,
        error="all failed",
    )
    assert resp.tokens_total == 150


def test_degraded_response_to_dict() -> None:
    """D1: to_dict must use actual dataclass fields, not nonexistent ones."""
    from reasoner.infrastructure.llm.ports import DegradedLLMResponse

    resp = DegradedLLMResponse(
        text="fallback",
        metadata={"input_tokens": 10, "output_tokens": 5, "model": "m", "finish_reason": "stop"},
    )
    d = resp.to_dict()
    assert d["content"] == "fallback"
    assert d["model_used"] == "m"
    assert d["tokens"]["total"] == 15
    assert d["finish_reason"] == "stop"


def test_degraded_response_empty_metadata() -> None:
    """D1 boundary: empty metadata yields zero tokens and 'unknown' model."""
    from reasoner.infrastructure.llm.ports import DegradedLLMResponse

    resp = DegradedLLMResponse()
    assert resp.tokens_total == 0
    d = resp.to_dict()
    assert d["model_used"] == "unknown"


# ── D2: Global provider cache key collision across different extra_body configs ──

def test_cache_key_distinguishes_extra_body() -> None:
    """D2: resolve() must not return a cached provider with different extra_body."""
    from reasoner.infrastructure.llm.router import _GLOBAL_RESOLVED_CACHE, ProviderRouter
    from reasoner.infrastructure.llm.base import BaseLLMProvider

    class Fake(BaseLLMProvider):
        def __init__(self, model: str, extra_body: dict | None = None) -> None:
            self.model = model
            self.extra_body = extra_body
            self.max_retries = 3

        async def complete(self, *a, **kw) -> str:
            return ""

        async def stream_complete(self, *a, **kw):
            yield ""

    _GLOBAL_RESOLVED_CACHE.clear()
    try:
        p1 = Fake("m", extra_body={"effort": "high"})
        p2 = Fake("m", extra_body={"effort": "low"})
        r1 = ProviderRouter(primary=p1, routing_table={"g": p1})
        r2 = ProviderRouter(primary=p2, routing_table={"g": p2})

        assert r1.resolve("g").extra_body == {"effort": "high"}
        assert r2.resolve("g").extra_body == {"effort": "low"}
    finally:
        _GLOBAL_RESOLVED_CACHE.clear()


# ── D5: Stream retry after partial yield produces duplicate content ──

@pytest.mark.asyncio
async def test_stream_no_retry_after_partial_yield() -> None:
    """D5: stream_complete_with_retry must not retry after chunks were already yielded."""
    from reasoner.infrastructure.llm.base import BaseLLMProvider

    class PartialFail(BaseLLMProvider):
        def __init__(self) -> None:
            self.model = "t"
            self.max_retries = 2
            self.calls = 0

        async def complete(self, *a, **kw) -> str:
            return ""

        async def stream_complete(self, *a, **kw):
            self.calls += 1
            yield "A"
            raise ConnectionError("mid-stream")

    p = PartialFail()
    chunks: list[str] = []
    with pytest.raises(ConnectionError):
        async for c in p.stream_complete_with_retry("s", "u"):
            chunks.append(c)

    assert p.calls == 1, "must not retry after partial yield"
    assert chunks == ["A"]


def test_degraded_response_is_falsy():
    """A failure object must not read as success to a naive caller.

    router.call returns ``str | DegradedLLMResponse``, and a dataclass instance
    is truthy by default, so ``if not response:`` used to pass straight over a
    total provider failure. The production path uses isinstance checks and was
    never fooled; the e2e suite's ``assert response`` was.
    """
    from reasoner.infrastructure.llm.ports import DegradedLLMResponse

    degraded = DegradedLLMResponse(text="", error="all providers down")
    assert not degraded
    assert bool(degraded) is False
    # isinstance-based detection must keep working unchanged
    assert isinstance(degraded, DegradedLLMResponse)
    assert degraded.degraded is True
    assert degraded.error == "all providers down"


# ── The two BaseLLMProvider / LLMError pairs must not be confusable ──

def test_one_error_tree_reaches_the_router():
    """Every LLMError spelling must resolve to something the router catches.

    Two unrelated LLMError classes used to live here: base.LLMError (a
    ReasonerError) and exceptions.LLMError (an InfrastructureError), neither a
    subclass of the other. The router caught the base one, so an
    exceptions.LLMError raised from a provider walked straight past the
    fallback chain -- the same defect as the raw SDK exceptions fixed in
    4af087e.

    P2 (docs/plans/root-cause-remediation-2026-09-07.md) collapsed them:
    base.LLMError descends from core.exceptions.ProviderError, which is what
    the router catches, and the infrastructure module is gone.
    """
    from reasoner.core.exceptions import ProviderError
    from reasoner.infrastructure.llm import LLMError as exported
    from reasoner.infrastructure.llm.base import LLMError as base_error

    assert exported is base_error
    assert issubclass(base_error, ProviderError), (
        "the router catches ProviderError; an LLMError outside that tree "
        "escapes the fallback chain entirely"
    )


def test_every_provider_error_subclass_reaches_the_router():
    """Each leaf the adapters can raise must be caught by the router's except.

    ProviderCreditsExhaustedError is the one this is really about: it lived in
    the infrastructure tree, so a 402 escaped ProviderRouter._execute_call and
    was caught only by the `except Exception` in flows/runner.py (D5).
    """
    from reasoner.core.exceptions import (
        AuthenticationError,
        ModelNotFoundError,
        ProviderCreditsExhaustedError,
        ProviderError,
        ProviderTimeoutError,
        ProviderUnavailableError,
        RateLimitError,
    )

    for cls in (
        AuthenticationError, RateLimitError, ModelNotFoundError,
        ProviderTimeoutError, ProviderUnavailableError,
        ProviderCreditsExhaustedError,
    ):
        assert issubclass(cls, ProviderError), cls.__name__


def test_package_exports_the_provider_base_the_router_can_call():
    """The exported BaseLLMProvider must be the one ProviderRouter can drive.

    ports.BaseLLMProvider is a different interface (complete(messages, config)
    -> LLMResponse) with no complete_with_retry(), which is what the router
    calls. Exporting it produced routers that raised AttributeError on their
    first call.
    """
    from reasoner.infrastructure.llm import BaseLLMProvider as exported
    from reasoner.infrastructure.llm.base import BaseLLMProvider as router_expects

    assert exported is router_expects
    assert hasattr(exported, "complete_with_retry")
    # P2 deleted the other one outright, so the trap can no longer be sprung.
    import reasoner.infrastructure.llm.ports as ports
    assert not hasattr(ports, "BaseLLMProvider")


def test_noop_provider_serves_a_router_instead_of_raising():
    """The no-API-key path must return its canned message, not AttributeError.

    api/__init__.py falls back to NoopProvider when no provider is available
    and feeds it to ProviderRouter. NoopProvider subclassed ports, so every
    call raised:

        AttributeError: 'NoopProvider' object has no attribute 'complete_with_retry'
    """
    from reasoner.infrastructure.llm.providers.noop import NoopProvider
    from reasoner.infrastructure.llm.router import ProviderRouter

    router = ProviderRouter(primary=NoopProvider(model="dummy"))
    response, metadata = asyncio.run(
        router.call(
            role="classification",
            system_prompt="s",
            user_prompt="u",
            max_tokens=32,
            temperature=0.1,
        )
    )
    assert response == "Dummy provider - configure API keys"
    assert metadata["model"] == "dummy"


def test_ports_defines_neither_errors_nor_a_second_provider_base():
    """ports.py holds DegradedLLMResponse. Nothing else.

    It used to carry a third LLMError tree (dead: nothing imported it, not even
    this module) and a second BaseLLMProvider with an incompatible interface
    and no complete_with_retry(). Both are deleted in P2. Its unused data types
    and LLMProvider Protocol followed in the backend dead-code cut.
    """
    from reasoner.infrastructure.llm import ports

    for gone in ("BaseLLMProvider", "LLMError", "AuthenticationError",
                 "ProviderUnavailableError", "is_retryable"):
        assert not hasattr(ports, gone), f"ports.{gone} is back"
    assert hasattr(ports, "DegradedLLMResponse"), "ports.DegradedLLMResponse went missing"


# ── Infrastructure audit 2026-12-18, LOW items I12-I31 ──────────────────────


def _stripe_refund(monkeypatch, code):
    import stripe

    def _refuse(**_kw):
        raise stripe.InvalidRequestError("no", param=None, code=code)

    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda _id: {"latest_invoice": "in_1"})
    monkeypatch.setattr(
        stripe.InvoicePayment, "list",
        lambda **_kw: {"data": [{"payment": {"payment_intent": "pi_1"}}]},
    )
    monkeypatch.setattr(stripe.Refund, "create", _refuse)


@pytest.mark.asyncio
async def test_i12_a_charge_already_refunded_counts_as_done(monkeypatch):
    import stripe

    from reasoner.infrastructure.billing.stripe_adapter import StripeBillingAdapter

    adapter = StripeBillingAdapter.__new__(StripeBillingAdapter)
    _stripe_refund(monkeypatch, "charge_already_refunded")
    await adapter.refund_latest_charge("sub_1")

    _stripe_refund(monkeypatch, "resource_missing")
    with pytest.raises(stripe.InvalidRequestError):
        await adapter.refund_latest_charge("sub_1")


@pytest.mark.asyncio
async def test_i13_a_paypal_event_without_custom_id_reaches_the_row_owner(monkeypatch):
    from uuid import uuid4

    from reasoner.application.services.billing_service import BillingService
    from reasoner.domain.saas import Subscription, SubscriptionStatus, SubscriptionTier
    from reasoner.infrastructure.persistence import cached_subscription_repo
    from reasoner.infrastructure.persistence.subscription_repo import PostgresSubscriptionRepository

    owner, invented = uuid4(), uuid4()
    invalidate, apply_webhook = AsyncMock(), AsyncMock()
    monkeypatch.setattr(cached_subscription_repo, "invalidate_subscription", invalidate)
    monkeypatch.setattr(BillingService, "_apply_webhook", apply_webhook)
    monkeypatch.setattr(
        PostgresSubscriptionRepository, "get_user_by_paypal_sub_id",
        AsyncMock(return_value=str(owner)),
    )
    port = MagicMock()
    port.sync_subscription = AsyncMock(return_value=Subscription(
        id=uuid4(), user_id=invented, tier=SubscriptionTier.FREE,
        status=SubscriptionStatus.CANCELLED, paypal_subscription_id="I-1",
    ))
    await BillingService(port).handle_webhook({"event_type": "BILLING.SUBSCRIPTION.CANCELLED"})

    assert apply_webhook.await_args.args[1].user_id == owner
    invalidate.assert_awaited_once_with(str(owner))


def _stored(aggregate_id, version):
    from reasoner.core.events.domain_events import PipelineEventType, make_event

    return make_event(
        PipelineEventType.PIPELINE_STARTED, aggregate_id=aggregate_id, version=version,
        problem="p", preset="x",
    )


@pytest.mark.asyncio
async def test_i14_pruning_never_leaves_a_run_with_a_version_gap(tmp_path):
    from datetime import UTC, datetime, timedelta

    from reasoner.infrastructure.persistence.event_store import EventStore

    store = EventStore(tmp_path / "e.db")
    for run in ("a", "b", "c"):
        await store.save_events([_stored(run, v) for v in (1, 2, 3)])
    cutoff = datetime.now(tz=UTC) + timedelta(days=1)

    assert await store.prune_events_before(cutoff, batch_size=2) == 3  # one whole run
    left = {r: [e.version for e in await store.get_events(r)] for r in ("a", "b", "c")}
    assert sorted(left.values()) == [[], [1, 2, 3], [1, 2, 3]]
    while await store.prune_events_before(cutoff, batch_size=2):
        pass
    assert [await store.get_events(r) for r in ("a", "b", "c")] == [[], [], []]


@pytest.mark.asyncio
async def test_i15_pages_of_runs_created_in_one_second_do_not_overlap(tmp_path):
    from datetime import datetime

    from reasoner.infrastructure.persistence.event_store import EventStore

    store = EventStore(tmp_path / "e.db")
    runs = [f"r{i}" for i in (3, 1, 4, 0, 2)]
    for run in runs:
        await store.save_events([_stored(run, 1)])
    conn = store._get_connection()
    conn.execute("UPDATE aggregates SET created_at = '2026-12-01 10:00:00'")
    conn.commit()

    seen = []
    for offset in range(5):
        seen += await store.list_pipelines(limit=1, offset=offset)
    assert [a["aggregate_id"] for a in seen] == sorted(runs)
    assert datetime.fromisoformat(seen[0]["created_at"]).tzinfo is not None


@pytest.mark.asyncio
async def test_i16_history_export_survives_an_unreadable_entry():
    from reasoner.infrastructure.persistence.user_data_local import HistoryStore

    files = [None if i in (3, 700) else {"id": i} for i in range(1200)]

    class _Repo:
        async def list(self, owner, limit, offset):
            return [f for f in files[offset:offset + limit] if f], len(files)

    out = await HistoryStore(lambda: _Repo()).export("u")
    assert [e["id"] for e in out] == [f["id"] for f in files if f]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["snapshot", "read_model"])
async def test_i17_a_corrupt_row_reports_an_audit_event(read):
    from contextlib import asynccontextmanager

    from reasoner.infrastructure.persistence.postgres_store import PostgreSQLEventStore

    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"version": 7, "state": "{bad", "data": "{bad"})

    @asynccontextmanager
    async def _acquire(**_kw):
        yield conn

    store = PostgreSQLEventStore.__new__(PostgreSQLEventStore)
    store.use_read_replica, store._read_pool = False, None
    store._ready = AsyncMock(return_value=MagicMock(acquire=_acquire))
    store._publish_error_or_persist = AsyncMock()
    if read == "snapshot":
        assert await store.get_snapshot("run") is None
    else:
        assert await store.get_read_model("m", "k") is None
    event = store._publish_error_or_persist.await_args.args[0]
    assert (event.version, event.error_type) == (0, "JSONDecodeError")


@pytest.mark.asyncio
async def test_i18_a_reply_without_choices_is_still_booked():
    from types import SimpleNamespace

    from reasoner.infrastructure.llm.providers.openai_compat import OpenAICompatibleProvider
    from reasoner.infrastructure.llm.router import ProviderRouter

    def _provider(model, response):
        p = OpenAICompatibleProvider(api_key="k", base_url="https://x.test/v1", model=model)
        p.client = MagicMock()
        p.client.chat.completions.create = AsyncMock(return_value=response)
        return p

    def _usage(tokens):
        return SimpleNamespace(prompt_tokens=tokens, completion_tokens=0, total_tokens=tokens)

    filtered = SimpleNamespace(choices=[], usage=_usage(900))
    answer = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop"
        )],
        usage=_usage(10),
    )
    router = ProviderRouter(
        _provider("primary-i18", answer), {"r": _provider("filtered-i18", filtered)}
    )
    text, meta = await router.call("r", "s", "u")
    assert text == "ok"
    assert meta["discarded_input_tokens"] == 900


@pytest.mark.asyncio
async def test_i19_a_cached_fallback_answer_names_the_model_that_wrote_it(tmp_path):
    from types import SimpleNamespace

    from reasoner.domain.pipeline_state import PipelineState
    from reasoner.infrastructure.llm.executor import LLMExecutor
    from reasoner.infrastructure.token_cache import TokenAwareCache

    class _Router:
        def get(self, role):
            return SimpleNamespace(model="primary")

        async def call(self, **_kw):
            return "answer", {"model": "fallback", "input_tokens": 1, "output_tokens": 1}

    async def _ask(cache):
        ex = LLMExecutor(router=_Router(), phase_configs={}, token_cache=cache, caching_enabled=True)
        return await ex.execute(
            role="r", system_prompt="S", user_prompt="P", state=PipelineState(problem="q")
        )

    cache = TokenAwareCache(max_tokens=1000, cache_dir=tmp_path)
    await _ask(cache)
    for c in (cache, TokenAwareCache(max_tokens=1000, cache_dir=tmp_path)):  # and from disk
        text, meta = await _ask(c)
        assert (text, meta["cached"], meta["model"]) == ("answer", True, "fallback")


@pytest.mark.asyncio
async def test_i20_the_retry_counter_never_reaches_the_router():
    from types import SimpleNamespace

    from reasoner.domain.pipeline_state import PipelineState
    from reasoner.infrastructure.llm.executor import LLMExecutor

    seen = {}

    class _Router:
        def get(self, role):
            return SimpleNamespace(model="m")

        async def call(self, **kw):
            seen.update(kw)
            return "a", {"model": "m"}

    ex = LLMExecutor(router=_Router(), phase_configs={}, token_cache=None, caching_enabled=False)
    await ex.execute(
        role="r", system_prompt="S", user_prompt="P", state=PipelineState(problem="q"),
        temperature=0.4, _retry_attempt=2,
    )
    assert "_retry_attempt" not in seen


@pytest.mark.asyncio
async def test_i21_a_print_flood_is_killed_at_the_output_cap():
    from reasoner.core.ports.code_executor import ExecutionLimits
    from reasoner.infrastructure.execution.subprocess_executor import SubprocessExecutor

    limits = ExecutionLimits(timeout_ms=20_000, max_output_bytes=4096)
    out = await SubprocessExecutor().execute("while True:\n    print('x' * 1000)", limits=limits)
    assert out.truncated and not out.success and not out.timed_out
    assert len(out.stdout) <= 4096


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
@pytest.mark.asyncio
async def test_i21_kill_reaches_the_childs_own_children():
    from reasoner.infrastructure.execution.subprocess_executor import _kill

    proc = await asyncio.create_subprocess_exec(
        "sh", "-c", "sleep 60 & wait", stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )
    await asyncio.sleep(0.2)
    _kill(proc)
    # EOF only once the grandchild, which holds the pipe too, is dead.
    assert await asyncio.wait_for(proc.stdout.read(), 5) == b""
    await proc.wait()


def test_i22_a_non_ascii_worker_token_is_401(monkeypatch):
    from fastapi import HTTPException

    from reasoner.infrastructure.execution.sandbox_worker import app

    monkeypatch.setattr(app, "_TOKEN", "expected")
    with pytest.raises(HTTPException) as err:
        app._require_token("Bearer caf\u00e9")
    assert err.value.status_code == 401


@pytest.mark.asyncio
async def test_i23_subscribe_after_the_connection_left_adds_nothing():
    from reasoner.infrastructure.websocket.manager import WebSocketManager

    manager = WebSocketManager()
    lock = manager._connection_locks["c"] = asyncio.Lock()
    async with lock:  # a stalled send
        task = asyncio.create_task(manager.subscribe("c", "run"))
        await asyncio.sleep(0)
    await task
    assert "c" not in manager.subscriptions.get("run", set())


@pytest.mark.asyncio
async def test_i24_replay_buffers_are_bounded_in_bytes(monkeypatch):
    from reasoner.infrastructure.websocket import manager as ws

    monkeypatch.setattr(ws, "WS_MAX_REPLAY_BYTES", 5000)
    manager = ws.WebSocketManager()

    async def _send(run):
        await manager.broadcast_to_pipeline(run, ws.WebSocketMessage("e", {"t": "x" * 1000}, run))

    for run in ("old", "new"):
        for _ in range(3):
            await _send(run)
    assert "old" not in manager._replay_buffers and len(manager._replay_buffers["new"]) == 3
    held = sum(m.size() for b in manager._replay_buffers.values() for m in b)
    assert manager._replay_bytes == sum(manager._replay_sizes.values()) == held

    monkeypatch.setattr(ws, "WS_MAX_REPLAY_BYTES", 10**9)
    for _ in range(manager._max_replay_events + 5):  # past the deque's own limit
        await _send("new")
    assert manager._replay_bytes == sum(m.size() for m in manager._replay_buffers["new"])


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get("REASONER_TEST_VALKEY_URL"), reason="REASONER_TEST_VALKEY_URL not set"
)
def test_i25_a_late_success_neither_closes_the_circuit_nor_frees_a_slot():
    from pathlib import Path

    import valkey

    from reasoner.infrastructure import valkey as adapter

    client = valkey.Valkey.from_url(os.environ["REASONER_TEST_VALKEY_URL"], decode_responses=True)
    script = client.register_script(
        (Path(adapter.__file__).parent / "scripts" / "circuit_breaker.lua").read_text("utf-8")
    )
    key = "cb:test-i25"

    def _op(name, now, *args):
        return script(keys=[key], args=[name, now, *args])

    try:
        client.delete(key)
        _op("record_failure", 1000, 1)  # OPEN
        assert _op("can_execute", 5000, 1000, 3)[0] == 1  # one probe out
        _op("release", 5001)
        _op("record_success", 5002, 1)  # started before the circuit opened
        assert client.hgetall(key)["state"] == "HALF_OPEN"
        assert client.hget(key, "half_open_calls") == "0"

        assert _op("can_execute", 5003, 1000, 3)[0] == 1
        assert _op("can_execute", 5004, 1000, 3)[0] == 1
        _op("record_failure", 5005, 1)
        assert client.hmget(key, "state", "half_open_calls") == ["OPEN", "0"]
    finally:
        client.delete(key)


@pytest.mark.asyncio
async def test_i26_memory_mode_is_not_an_outage(monkeypatch):
    from reasoner.infrastructure import rate_limiter as rl

    monkeypatch.setattr(rl, "_REDIS_RATE_LIMITER_ENABLED", False)
    monkeypatch.setattr(rl.settings, "RATE_LIMITER_REDIS_FAILURE_MODE", "fail_closed")
    limiter = rl.RateLimiter(rl.RateLimitConfig())
    assert (await limiter.is_allowed("c"))[0]
    assert (await limiter.is_allowed_for_user("c", "free"))[0]


@pytest.mark.asyncio
async def test_i27_i31_active_runs_expire_one_by_one_and_stop_all_keeps_new_ones(monkeypatch):
    import time

    from reasoner.infrastructure.redis import run_state as rs

    class _Pipe:
        def __init__(self, redis):
            self.redis, self.ops = redis, []

        def sadd(self, key, *members):
            self.ops.append(lambda: self.redis.cancelled.update(members))

        def expire(self, *_a):
            pass

        def zrem(self, key, *members):
            self.ops.append(lambda: [self.redis.active.pop(m, None) for m in members])

        async def execute(self):
            self.redis.active["late"] = time.time() + 60  # another worker adds a run
            for op in self.ops:
                op()

    class _Redis:
        def __init__(self):
            self.active, self.cancelled = {}, set()

        async def set(self, *_a, **_kw):
            pass

        async def srem(self, *_a):
            pass

        async def expire(self, *_a):
            pass

        async def zadd(self, _key, scores):
            self.active.update(scores)

        async def zremrangebyscore(self, _key, _low, high):
            self.active = {m: s for m, s in self.active.items() if s > high}

        async def zrangebyscore(self, _key, low, _high):
            return [m for m, s in self.active.items() if s >= low]

        def pipeline(self):
            return _Pipe(self)

    redis = _Redis()
    redis.active["leaked"] = time.time() - 1
    manager = rs.RunStateManager()
    manager._redis = redis
    await manager._add_redis("r1", "u")
    assert set(redis.active) == {"r1"}  # a new run no longer keeps the leaked one

    redis.active["leaked"] = time.time() - 1
    await manager._cancel_all_redis()
    assert redis.cancelled == {"r1"}
    assert "late" in redis.active


@pytest.mark.asyncio
async def test_i28_a_slot_whose_reply_was_lost_is_not_held_twice():
    from reasoner.infrastructure.redis import run_state as rs

    held = set()

    class _Redis:
        async def eval(self, _script, _n, _key, _limit, _ttl, member):
            held.add(member)
            raise ConnectionError("reply lost")

        async def zrem(self, _key, member):
            held.discard(member)

    manager = rs.RunStateManager()
    manager._redis = _Redis()
    assert await manager.acquire_run_slot("o", "m", limit=2, worker_limit=9) == rs.SLOT_OK
    assert held == set()


@pytest.mark.asyncio
async def test_i29_only_probes_count_toward_closing():
    from reasoner.infrastructure.circuit_breaker import (
        CircuitBreaker,
        CircuitBreakerConfig,
        CircuitState,
    )

    class _Clock:
        t = 1000.0

        def monotonic(self):
            return self.t

        time = monotonic

    clock = _Clock()
    cb = CircuitBreaker(
        "t", CircuitBreakerConfig(failure_threshold=1, success_threshold=2, timeout_seconds=30),
        clock=clock,
    )
    await cb.record_failure()
    await cb.record_success()  # a call that began before the circuit opened
    clock.t += 31
    assert await cb.can_execute()
    await cb.record_success()
    assert cb.state is CircuitState.HALF_OPEN


@pytest.mark.asyncio
async def test_i30_the_least_recently_seen_client_is_evicted_first():
    from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

    limiter = RateLimiter(RateLimitConfig())
    for client in ("busy", "idle", "busy"):
        await limiter._in_memory_is_allowed_for_user(client, 1.0, 1)
    assert list(limiter._buckets) == ["idle", "busy"]

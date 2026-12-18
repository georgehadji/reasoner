"""LLM retry and accounting (docs/plans/defect-audit-2026-12-16-fix-plan.md, PR C).

2.  An error retry sent the identical prompt, so the token cache replayed the
    reply that had just failed.
8.  A cancelled cascading call left its prompt cost unbooked.
9.  A degraded translation of the enhanced problem still turned the pivot on.
10. With no router fallback, the direct-provider lane was never tried.
11. A truncation retry dropped the first call's discarded spend.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.application.flows.base import PhaseStep
from reasoner.application.flows.runner import WorkflowRunner
from reasoner.application.flows.services import PipelineWorkflowServices, error_retry_phase
from reasoner.application.pipeline import ReasonerPipeline
from reasoner.core.exceptions import (
    EmptyReplyError,
    ProviderCreditsExhaustedError,
    ProviderUnavailableError,
    is_run_fatal,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.llm import executor as executor_mod
from reasoner.infrastructure.llm import router as router_mod
from reasoner.infrastructure.llm.executor import LLMExecutor
from reasoner.infrastructure.llm.ports import DegradedLLMResponse
from reasoner.infrastructure.llm.pricing_resolver import call_cost_usd
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.quality.criteria import PhaseQualityResult

# ── 2: error retry skips the cache ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_error_retry_bypasses_the_cache(monkeypatch):
    calls: list[dict] = []

    async def _call_llm_cached(**kwargs):
        calls.append(kwargs)
        return "{}", {"model": "fake"}

    pipeline = SimpleNamespace(router=None, _call_llm_cached=_call_llm_cached, _log=lambda *a: None)
    runner = WorkflowRunner(PipelineWorkflowServices(pipeline))

    async def _evaluate(name, state, attempt=1):
        return PhaseQualityResult(passed=True, score=8.0, reason="ok")

    monkeypatch.setattr(runner.monitor, "evaluate", _evaluate)
    monkeypatch.setattr("reasoner.application.flows.runner.reset_phase_state", lambda n, s: None)

    attempts = iter([True, False])

    async def _phase(state, svc, **kwargs):
        await svc.call_llm(role="dialectical", system_prompt="S", user_prompt="BASE", state=state)
        if next(attempts):
            raise EmptyReplyError("empty thesis", 2, "Thesis")

    state = PipelineState(problem="q")
    assert await runner.run_phase(PhaseStep(2, "Thesis", _phase, lambda s: {}), state)

    first, retry = calls
    assert "bypass_cache_read" not in first
    assert retry["bypass_cache_read"] is True
    assert retry["user_prompt"] == "BASE"  # no hint: an error retry is the same request
    assert error_retry_phase.get() is None  # cleared when the phase ended


@pytest.mark.asyncio
async def test_error_retry_mark_is_cleared_when_the_retry_is_cancelled(monkeypatch):
    pipeline = SimpleNamespace(router=None, _call_llm_cached=AsyncMock(), _log=lambda *a: None)
    runner = WorkflowRunner(PipelineWorkflowServices(pipeline))
    monkeypatch.setattr("reasoner.application.flows.runner.reset_phase_state", lambda n, s: None)
    attempts = iter([EmptyReplyError("empty thesis", 2, "Thesis"), asyncio.CancelledError()])

    async def _phase(state, svc, **kwargs):
        raise next(attempts)

    with pytest.raises(asyncio.CancelledError):
        await runner.run_phase(PhaseStep(2, "Thesis", _phase, lambda s: {}), PipelineState(problem="q"))

    assert error_retry_phase.get() is None  # a later phase named Thesis reads the cache


@pytest.mark.asyncio
async def test_failed_attempt_takes_back_its_cache_writes(monkeypatch):
    """A reply the phase raised on must not be replayed by the next run."""
    from reasoner.infrastructure.token_cache import TokenAwareCache

    cache = TokenAwareCache(max_tokens=10_000, ttl_seconds=3600)
    ex = LLMExecutor(router=MagicMock(), phase_configs={}, token_cache=cache, caching_enabled=True)
    key = {"problem": "q", "phase": "Thesis", "model_id": "m", "agent_id": ""}

    async def _call_llm_cached(*, user_prompt, **kwargs):
        await ex._cache_store(**key, prompt=user_prompt, response=user_prompt, tokens_used=1)
        return user_prompt, {"model": "m"}

    pipeline = SimpleNamespace(router=None, _call_llm_cached=_call_llm_cached, _log=lambda *a: None)
    runner = WorkflowRunner(PipelineWorkflowServices(pipeline))

    async def _evaluate(name, state, attempt=1):
        return PhaseQualityResult(passed=True, score=8.0, reason="ok")

    monkeypatch.setattr(runner.monitor, "evaluate", _evaluate)
    monkeypatch.setattr("reasoner.application.flows.runner.reset_phase_state", lambda n, s: None)
    prompts = iter(["BAD", "GOOD"])

    async def _phase(state, svc, **kwargs):
        reply, _ = await svc.call_llm(role="r", system_prompt="S", user_prompt=next(prompts), state=state)
        if reply == "BAD":
            raise EmptyReplyError("empty thesis", 2, "Thesis")

    assert await runner.run_phase(PhaseStep(2, "Thesis", _phase, lambda s: {}), PipelineState(problem="q"))

    assert await cache.get(**key, prompt="BAD") is None
    assert await cache.get(**key, prompt="GOOD") == "GOOD"


class _Router:
    """Standard-path router: one model, counts real calls."""

    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    def get(self, role):
        return SimpleNamespace(model="m")

    async def call(self, **kwargs):
        self.calls += 1
        return self.reply, {"model": "m", "input_tokens": 1, "output_tokens": 1}


@pytest.mark.asyncio
async def test_a_replayed_reply_the_attempt_raised_on_is_evicted():
    from reasoner.core import cache_scope
    from reasoner.infrastructure.token_cache import TokenAwareCache

    router = _Router("BAD")
    ex = LLMExecutor(router=router, phase_configs={},
                     token_cache=TokenAwareCache(max_tokens=10_000, ttl_seconds=3600),
                     caching_enabled=True)
    state = PipelineState(problem="p")
    await ex.execute("critic", "S", "U", state)  # cached outside any attempt

    token = cache_scope.begin()
    await ex.execute("critic", "S", "U", state)  # replayed from the cache
    assert router.calls == 1
    await cache_scope.discard()  # the attempt raised on that reply
    cache_scope.end(token)

    await ex.execute("critic", "S", "U", state)
    assert router.calls == 2


@pytest.mark.asyncio
async def test_undo_keeps_an_entry_a_concurrent_run_replaced():
    from reasoner.infrastructure.token_cache import TokenAwareCache

    cache = TokenAwareCache(max_tokens=10_000, ttl_seconds=3600)
    key = {"problem": "q", "phase": "ph", "model_id": "m", "prompt": "P", "agent_id": ""}
    await cache.set(**key, response="NEW", tokens_used=1)
    await cache.delete(**key, response="OLD")
    assert await cache.get(**key) == "NEW"


@pytest.mark.asyncio
async def test_nested_scope_hands_kept_writes_to_its_parent_and_bad_undo_is_skipped():
    from reasoner.core import cache_scope

    undone: list[str] = []

    def _undo(name, fail=False):
        async def run():
            if fail:
                raise OSError("disk")
            undone.append(name)
        return run

    outer = cache_scope.begin()
    cache_scope.record(_undo("outer"))
    inner = cache_scope.begin()
    cache_scope.record(_undo("inner"))
    cache_scope.record(_undo("broken", fail=True))
    cache_scope.end(inner)  # the sub-phase succeeded
    await cache_scope.discard()  # then the enclosing phase raised
    cache_scope.end(outer)

    assert sorted(undone) == ["inner", "outer"]


@pytest.mark.asyncio
async def test_a_provider_fault_keeps_the_attempts_good_replies(monkeypatch):
    from reasoner.infrastructure.token_cache import TokenAwareCache

    cache = TokenAwareCache(max_tokens=10_000, ttl_seconds=3600)
    ex = LLMExecutor(router=MagicMock(), phase_configs={}, token_cache=cache, caching_enabled=True)
    key = {"problem": "q", "phase": "Thesis", "model_id": "m", "agent_id": ""}

    async def _call_llm_cached(*, user_prompt, **kwargs):
        await ex._cache_store(**key, prompt=user_prompt, response="OK", tokens_used=1)
        return "OK", {"model": "m"}

    pipeline = SimpleNamespace(router=None, _call_llm_cached=_call_llm_cached, _log=lambda *a: None)
    runner = WorkflowRunner(PipelineWorkflowServices(pipeline))
    monkeypatch.setattr("reasoner.application.flows.runner.reset_phase_state", lambda n, s: None)

    async def _phase(state, svc, **kwargs):
        await svc.call_llm(role="r", system_prompt="S", user_prompt="P1", state=state)
        raise ProviderUnavailableError("provider down")

    try:  # the outcome is the retry policy's business; only the cache matters here
        await runner.run_phase(PhaseStep(2, "Thesis", _phase, lambda s: {}), PipelineState(problem="q"))
    except ProviderUnavailableError:
        pass

    assert await cache.get(**key, prompt="P1") == "OK"


# ── 8: cancelled cascading call books its prompt ────────────────────────────


@pytest.mark.asyncio
async def test_cancelled_cascading_call_counts_its_prompt_cost(monkeypatch):
    started = asyncio.Event()

    class _Blocking:
        def __init__(self, primary=None, **kwargs):
            self.model = getattr(primary, "model", "m")

        async def call(self, **kwargs):
            started.set()
            await asyncio.sleep(60)

    monkeypatch.setattr(executor_mod, "ProviderRouter", _Blocking)
    monkeypatch.setattr(
        "reasoner.infrastructure.llm.registry.build_provider",
        lambda model_id: SimpleNamespace(model=model_id),
    )
    ex = LLMExecutor(
        router=_Blocking(), phase_configs={}, token_cache=None, caching_enabled=False,
        cascading_routing={"perspective": ["anthropic/claude-sonnet-5"]},
        cascading_quality_check=False,
    )
    state = PipelineState(problem="p")
    task = asyncio.create_task(ex.execute("perspective", "s" * 4000, "u" * 4000, state))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.total_cost_usd > 0


# ── 9: degraded enhanced-problem translation ────────────────────────────────


@pytest.mark.asyncio
async def test_degraded_enhanced_translation_leaves_the_pivot_off():
    class _Translator:
        async def translate(self, text, target_lang, source_lang):
            if text == "Erweiterte Frage":
                return SimpleNamespace(
                    degraded=True, text=text, degraded_reason="all translators failed",
                    detected_source_language="DE", cost_usd=0.0,
                )
            return SimpleNamespace(
                degraded=False, text="Question", degraded_reason=None,
                detected_source_language="DE", cost_usd=0.0,
            )

    state = PipelineState(problem="Frage")
    state.enhanced_problem = "Erweiterte Frage"
    state.language = "German"
    fake_self = SimpleNamespace(router=None, _log=lambda *a, **k: None, _add_cost=AsyncMock())
    with patch(
        "reasoner.infrastructure.translation.get_composite_translator",
        return_value=_Translator(),
    ):
        await ReasonerPipeline._phase_cross_language_translate_in(fake_self, state)

    assert not state.pivot_active
    assert state.language == "German"
    assert state.problem == "Frage" and state.enhanced_problem == "Erweiterte Frage"
    assert any("translation-in error" in w for w in state.phase_warnings)


# ── 10: direct lane when the role has no router fallback ────────────────────


async def _call_failing_router(router, failure):
    """router.call with every provider failing; the direct lane's walker is mocked."""
    from reasoner.core.settings import settings

    walk = AsyncMock(return_value=("direct answer", {"model": "direct-model"}))
    with patch.object(settings, "MULTI_PROVIDER_FALLBACK_ENABLED", True), \
            patch.object(router_mod, "_call_with_circuit", side_effect=failure), \
            patch.object(router_mod, "_walk_direct_fallback_chain", walk):
        raw, meta = await router.call(role="primary", system_prompt="s", user_prompt="u")
    return raw, meta, walk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [TimeoutError("timed out"), ProviderUnavailableError("upstream down")],
)
async def test_no_router_fallback_still_tries_the_direct_lane(failure):
    router = ProviderRouter(primary=SimpleNamespace(model="only-model"))

    raw, meta, walk = await _call_failing_router(router, failure)

    assert raw == "direct answer"
    assert meta["model"] == "direct-model"
    walk.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_cascade_entry_leaves_the_failure_to_its_caller():
    router = ProviderRouter(primary=SimpleNamespace(model="model-a"), direct_fallback=False)

    raw, _meta, walk = await _call_failing_router(router, TimeoutError("timed out"))

    assert isinstance(raw, DegradedLLMResponse)  # the cascade moves on to model-b
    walk.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_credits_are_not_answered_by_another_vendor():
    router = ProviderRouter(primary=SimpleNamespace(model="only-model"))

    raw, _meta, walk = await _call_failing_router(
        router, ProviderCreditsExhaustedError("402 insufficient credits"),
    )

    assert isinstance(raw, DegradedLLMResponse)
    assert is_run_fatal(raw.cause)  # the runner still stops the run
    walk.assert_not_awaited()


# ── 11: truncation retry keeps the discarded spend ──────────────────────────


@pytest.mark.asyncio
async def test_truncation_retry_keeps_the_first_calls_discarded_spend():
    ex = LLMExecutor.__new__(LLMExecutor)
    ex.router = MagicMock()
    ex.router.call = AsyncMock(return_value=(
        "full answer", {"model": "m", "cost_usd": 0.1, "input_tokens": 10, "output_tokens": 20},
    ))
    first = {
        "model": "m", "cost_usd": 0.2, "input_tokens": 30, "output_tokens": 5,
        "discarded_cost_usd": 0.5, "discarded_input_tokens": 20, "discarded_output_tokens": 0,
    }
    with patch("reasoner.infrastructure.llm.executor._requests_strict_json", return_value=True):
        raw, meta = await ex._retry_after_truncation(
            "role", "json", "u", {"max_tokens": 100}, "cut", first,
        )

    assert raw == "full answer"
    assert call_cost_usd(meta) == pytest.approx(0.8)  # retry + first + first's discarded


@pytest.mark.asyncio
async def test_degraded_truncation_retry_keeps_its_discarded_spend():
    ex = LLMExecutor.__new__(LLMExecutor)
    ex.router = MagicMock()
    degraded = DegradedLLMResponse(
        text="", error="timed out",
        metadata={"model": "m", "cost_usd": 0.1, "discarded_cost_usd": 0.4},
    )
    ex.router.call = AsyncMock(return_value=(degraded, {}))
    with patch("reasoner.infrastructure.llm.executor._requests_strict_json", return_value=True):
        raw, meta = await ex._retry_after_truncation(
            "role", "json", "u", {"max_tokens": 100}, "cut", {"model": "m", "cost_usd": 0.2},
        )

    assert raw == "cut"
    assert call_cost_usd(meta) == pytest.approx(0.7)  # first + retry + retry's discarded


@pytest.mark.asyncio
async def test_truncation_retry_prices_a_first_call_that_reported_no_cost():
    first = {"model": "anthropic/claude-sonnet-5", "input_tokens": 8000, "output_tokens": 500}
    first_cost = call_cost_usd(dict(first))
    assert first_cost > 0
    ex = LLMExecutor.__new__(LLMExecutor)
    ex.router = MagicMock()
    ex.router.call = AsyncMock(return_value=(
        "full answer", {"model": "m", "cost_usd": 0.01, "input_tokens": 10, "output_tokens": 20},
    ))
    with patch("reasoner.infrastructure.llm.executor._requests_strict_json", return_value=True):
        _raw, meta = await ex._retry_after_truncation(
            "role", "json", "u", {"max_tokens": 100}, "cut", first,
        )

    assert call_cost_usd(meta) == pytest.approx(0.01 + first_cost)


@pytest.mark.asyncio
async def test_cancel_during_truncation_retry_books_the_first_call():
    started = asyncio.Event()

    class _Blocking:
        model = "m"

        async def call(self, **kwargs):
            started.set()
            await asyncio.sleep(60)

    ex = LLMExecutor(router=_Blocking(), phase_configs={}, token_cache=None, caching_enabled=False)
    state = PipelineState(problem="p")
    with patch("reasoner.infrastructure.llm.executor._requests_strict_json", return_value=True):
        task = asyncio.create_task(ex._retry_after_truncation(
            "role", "json", "u", {"max_tokens": 100}, "cut",
            {"model": "m", "cost_usd": 0.2}, state=state,
        ))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert state.total_cost_usd >= 0.2


# ── Infrastructure audit I6, I8: run-fatal errors stop every fallback ───────


@pytest.mark.asyncio
async def test_exhausted_credits_on_the_router_fallback_skip_the_direct_lane():
    """The primary timed out, the router fallback got a 402, and the 402 was then
    answered on the direct vendors' keys: the guard covered only the lane used
    when there is no router fallback."""
    router = ProviderRouter(
        primary=SimpleNamespace(model="model-a"),
        fallback_table={"primary": SimpleNamespace(model="model-b")},
    )

    raw, _meta, walk = await _call_failing_router(
        router, [TimeoutError("timed out"), ProviderCreditsExhaustedError("402 insufficient credits")],
    )

    assert isinstance(raw, DegradedLLMResponse)
    assert is_run_fatal(raw.cause)
    walk.assert_not_awaited()


@pytest.mark.asyncio
async def test_exhausted_credits_on_the_primary_skip_the_router_fallback():
    router = ProviderRouter(
        primary=SimpleNamespace(model="model-a"),
        fallback_table={"primary": SimpleNamespace(model="model-b")},
    )
    fell_back = MagicMock()
    router.on_fallback = fell_back

    raw, _meta, walk = await _call_failing_router(
        router, ProviderCreditsExhaustedError("402 insufficient credits"),
    )

    assert is_run_fatal(raw.cause)
    fell_back.assert_not_called()
    walk.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_fatal_cascade_failure_does_not_bill_the_next_model(monkeypatch):
    """The cascade moved on after a 402, billing every later model, and a later
    model's RuntimeError then hid the 402 from the runner."""
    tried: list[str] = []

    class _Failing:
        def __init__(self, primary=None, **kwargs):
            self.model = getattr(primary, "model", "m")

        async def call(self, **kwargs):
            tried.append(self.model)
            raise ProviderCreditsExhaustedError("402 insufficient credits")

    monkeypatch.setattr(executor_mod, "ProviderRouter", _Failing)
    monkeypatch.setattr(
        "reasoner.infrastructure.llm.registry.build_provider",
        lambda model_id: SimpleNamespace(model=model_id),
    )
    ex = LLMExecutor(
        router=_Failing(), phase_configs={}, token_cache=None, caching_enabled=False,
        cascading_routing={"perspective": ["model-a", "model-b"]},
        cascading_quality_check=False,
    )

    with pytest.raises(ProviderCreditsExhaustedError):
        await ex.execute("perspective", "s", "u", PipelineState(problem="p"))
    assert tried == ["model-a"]

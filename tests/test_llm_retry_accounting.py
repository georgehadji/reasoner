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
from reasoner.core.exceptions import EmptyReplyError, ProviderUnavailableError
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.llm import executor as executor_mod
from reasoner.infrastructure.llm import router as router_mod
from reasoner.infrastructure.llm.executor import LLMExecutor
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [TimeoutError("timed out"), ProviderUnavailableError("upstream down")],
)
async def test_no_router_fallback_still_tries_the_direct_lane(failure):
    router = ProviderRouter(primary=SimpleNamespace(model="only-model"))
    direct = AsyncMock(return_value=("direct answer", {"model": "direct-model"}))

    with patch.object(router_mod, "_call_with_circuit", side_effect=failure), \
            patch.object(router_mod, "_try_direct_fallback", direct):
        raw, meta = await router.call(role="primary", system_prompt="s", user_prompt="u")

    assert raw == "direct answer"
    assert meta["model"] == "direct-model"
    direct.assert_awaited_once()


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
    assert meta["discarded_cost_usd"] == pytest.approx(0.5)
    assert call_cost_usd(meta) == pytest.approx(0.8)  # retry + first + first's discarded

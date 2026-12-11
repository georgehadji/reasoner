"""Method audit 3, shared machinery: one test per finding.

Behaviour under test: the CLI language pivot sees the question's language,
translate-out covers the blueprint keys finalize_solution writes, phase
warnings in state.pending_events reach the SSE stream, a fatal run is not
reported as completed, the web driver carries the tier's augmentation methods,
critical first phases refuse empty output, and Iterative Critique's best answer
comes from a reviewed round.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.domain.pipeline_state import PipelineState


class _StopError(Exception):
    pass


@pytest.mark.asyncio
async def test_a_fresh_greek_run_pivots_to_english():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    seen: dict[str, str] = {}

    async def _translate_in(_self, st):
        seen["language"] = st.language
        raise _StopError

    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget",
        enhance_prompt=False,
    )
    with (
        patch.object(settings, "LANGUAGE_PIVOT_ENABLED", True),
        patch.object(ReasonerPipeline, "_phase_cross_language_translate_in", _translate_in),
        pytest.raises(_StopError),
    ):
        await pipeline.run("Πρέπει να αλλάξω δουλειά φέτος;")

    assert seen["language"] == "Greek"


@pytest.mark.asyncio
async def test_translate_out_covers_the_blueprint_keys_synthesis_writes():
    from reasoner.application.pipeline import ReasonerPipeline

    class _Translator:
        async def translate(self, text, target_lang, source_lang):
            return SimpleNamespace(text=f"[{target_lang}]{text}", cost_usd=0.0, degraded=False)

    state = PipelineState(problem="q")
    state.pivot_active = True
    state.output_language = "Greek"
    state.final_solution = SimpleNamespace(
        core_solution="answer", critical_insights=[], open_questions=[],
        action_blueprint=[{"step": "1", "action": "a", "time_horizon": "now",
                           "go_criteria": "ok", "fallback": "stop"}],
        meta_audit=None, sources=[],
    )
    fake_self = SimpleNamespace(router=MagicMock(), _log=lambda *a, **k: None)
    with patch(
        "reasoner.infrastructure.translation.get_composite_translator",
        return_value=_Translator(),
    ):
        await ReasonerPipeline._phase_cross_language_translate_out(fake_self, state)

    step = state.final_solution.action_blueprint[0]
    for key in ("time_horizon", "go_criteria", "fallback"):
        assert step[key].startswith("[EL]"), (key, step[key])


@pytest.mark.asyncio
async def test_phase_warnings_reach_the_stream_and_the_done_errors():
    from reasoner.api.execution.sse_observer import SseRunObserver

    frames: list[dict] = []

    async def _emit(frame):
        frames.append(frame)

    stream = SimpleNamespace(emit=_emit, both=AsyncMock())
    emitter = MagicMock()
    emitter.pop_pending_events.return_value = []
    observer = SseRunObserver(stream, router=MagicMock(), emitter=emitter, preset_name="p")
    observer._persist = AsyncMock()
    observer._observe_duration = lambda *a, **k: None

    state = PipelineState(problem="q")
    state.pending_events.append({"type": "phase_warning", "message": "scorer failed"})
    state.pending_events.append({"type": "research_step_emitted", "queries": ["q"]})
    step = SimpleNamespace(num=3, name="Critique", serializer=lambda s: None)

    await observer.on_phase_complete(step, state, 1.0, None)

    assert [f["type"] for f in frames] == ["phase_warning", "research_step_emitted"]
    assert state.pending_events == []
    assert "scorer failed" in state.errors


@pytest.mark.asyncio
async def test_a_fatal_cli_run_is_published_as_failed():
    from reasoner.application.commands import RunPipelineCommand
    from reasoner.application.handlers.handlers import RunPipelineCommandHandler
    from reasoner.core.events.domain_events import EventType

    state = PipelineState(problem="p")
    state.errors.append("Draft Answer failed")
    state._run_fatal = True
    published: list = []

    class _Bus:
        async def publish(self, event):
            published.append(event.event_type)

    handler = RunPipelineCommandHandler(llm_router=MagicMock(), event_store=None)
    handler.event_bus = _Bus()
    with patch(
        "reasoner.application.services.pipeline_service.PipelineService.create_pipeline",
        return_value=SimpleNamespace(run=AsyncMock(return_value=state)),
    ):
        await handler.handle(RunPipelineCommand(command_id="c1", timestamp=0.0, problem="p"))

    assert EventType.PIPELINE_FAILED in published
    assert EventType.PIPELINE_COMPLETED not in published


def test_web_runs_carry_the_tier_augmentation_methods():
    from reasoner.api.execution.pipeline import _seed_state
    from reasoner.api.schemas import RunRequest
    from reasoner.domain.saas import SubscriptionTier

    req = RunRequest(problem="Write about tides")
    for methods in ([], ["hyde", "step_back"]):
        preflight = SimpleNamespace(
            effective_preset_name="auto-budget", recalled_chunks=None,
            auto_selected_method=None, augmentation_methods=methods,
        )
        state, _ = _seed_state(req, preflight, None, None, SubscriptionTier.FREE)
        assert state.meta.augmentation_methods == methods


def _llm_returning(text: str):
    return SimpleNamespace(
        log=lambda *a, **k: None,
        call_llm=AsyncMock(return_value=(text, {"model": "m"})),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "reply"),
    [
        ("run_cove_draft_phase", '{"draft_answer": "", "claims": []}'),
        ("run_sot_skeleton_phase", '{"sub_problems": []}'),
        ("run_sd_implement_phase", '{"module_outputs": [], "final_answer": ""}'),
    ],
)
async def test_critical_first_phases_refuse_empty_output(phase, reply):
    from reasoner.application.flows import cognitive_phases
    from reasoner.core.exceptions import PhaseError

    state = PipelineState(problem="q")
    with pytest.raises(PhaseError):
        await getattr(cognitive_phases, phase)(state, _llm_returning(reply))
    assert state.candidates == []


def test_ic_best_answer_skips_unreviewed_rounds():
    from reasoner.application.flows.iterative_critique_phases import AdversarialRound
    from reasoner.domain.core_types import CriticDimensionScore
    from reasoner.phases.iterative_critique import _get_best_answer

    def _round(n, answer, score, degraded):
        return AdversarialRound(
            round_number=n, answer=answer, critic_model="c",
            critic_score=CriticDimensionScore(score, score, score, score),
            flaws_identified=[], verdict="REVISE", degraded=degraded,
        )

    state = PipelineState(problem="q")
    state.adversarial_rounds = [
        _round(1, "REVIEWED A", 4.0, False),
        _round(2, "UNREVIEWED B", 5.0, True),
    ]
    assert _get_best_answer(state) == "REVIEWED A"

"""Method audit 3, shared machinery: one test per finding.

Behaviour under test: a fresh run pivots a non-English question to English,
the web observer translates the answer before the Synthesis frame,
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

    pivoted: list[str] = []

    async def _translate_in(_self, st):
        pivoted.append(st.language)

    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget",
        enhance_prompt=False,
    )
    with (
        patch.object(settings, "LANGUAGE_PIVOT_ENABLED", True),
        patch.object(ReasonerPipeline, "_phase_cross_language_translate_in", _translate_in),
        patch.object(ReasonerPipeline, "_phase_fusion", side_effect=_StopError),
        pytest.raises(_StopError),
    ):
        await pipeline.run("Πρέπει να αλλάξω δουλειά φέτος;")

    assert pivoted == ["Greek"]


@pytest.mark.asyncio
async def test_a_native_method_does_not_pivot():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    pipeline = ReasonerPipeline(router=MagicMock(), top_k=3, verbose=False)
    state = PipelineState(problem="Πρέπει να αλλάξω δουλειά φέτος;")
    with (
        patch.object(settings, "LANGUAGE_PIVOT_ENABLED", True),
        patch.object(ReasonerPipeline, "_phase_cross_language_translate_in") as translate_in,
    ):
        await pipeline._phase_pivot_in(state, "writing")
    translate_in.assert_not_called()
    assert state.language == "Greek"


@pytest.mark.asyncio
async def test_the_web_observer_translates_before_the_synthesis_frame():
    from reasoner.api.execution.sse_observer import SseRunObserver

    order: list[str] = []

    async def _translate_out(st):
        order.append("translate")

    def _serialize(st):
        order.append("serialize")
        return None

    stream = SimpleNamespace(emit=AsyncMock(), both=AsyncMock())
    emitter = MagicMock()
    emitter.pop_pending_events.return_value = []
    observer = SseRunObserver(
        stream, router=MagicMock(), emitter=emitter, preset_name="p",
        before_synthesis_frame=_translate_out,
    )
    observer._persist = AsyncMock()
    observer._observe_duration = lambda *a, **k: None
    observer._stream_synthesis_sentences = AsyncMock()

    state = PipelineState(problem="q")
    await observer.on_phase_complete(
        SimpleNamespace(num=3, name="Critique", serializer=_serialize), state, 1.0, None
    )
    await observer.on_phase_complete(
        SimpleNamespace(num=5, name="Synthesis", serializer=_serialize), state, 1.0, None
    )
    assert order == ["serialize", "translate", "serialize"]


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
    fake_self = SimpleNamespace(
        router=MagicMock(), _log=lambda *a, **k: None, _add_cost=AsyncMock()
    )
    with patch(
        "reasoner.infrastructure.translation.get_composite_translator",
        return_value=_Translator(),
    ):
        await ReasonerPipeline._phase_cross_language_translate_out(fake_self, state)

    step = state.final_solution.action_blueprint[0]
    for key in ("time_horizon", "go_criteria", "fallback"):
        assert step[key].startswith("[EL]"), (key, step[key])


@pytest.mark.asyncio
async def test_phase_warnings_reach_the_stream_but_not_state_errors():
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

    state.errors.append("Critique failed")  # the runner's message, written first
    await observer.on_phase_complete(step, state, 1.0, None)

    assert [f["type"] for f in frames] == ["phase_warning", "research_step_emitted"]
    assert state.pending_events == []
    # errors sets the history status and a phase's degraded mark, and its last
    # entry is a fatal run's reason: a warning belongs in none of those.
    assert state.phase_warnings == ["scorer failed"]
    assert state.errors == ["Critique failed"]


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

    store = MagicMock()
    store.save_events = AsyncMock()
    handler = RunPipelineCommandHandler(llm_router=MagicMock(), event_store=store)
    handler.event_bus = _Bus()
    with patch(
        "reasoner.application.services.pipeline_service.PipelineService.create_pipeline",
        return_value=SimpleNamespace(run=AsyncMock(return_value=state)),
    ):
        await handler.handle(RunPipelineCommand(command_id="c1", timestamp=0.0, problem="p"))

    assert EventType.PIPELINE_FAILED in published
    assert EventType.PIPELINE_COMPLETED not in published
    # Off the SSE path the handler is the only writer: the start event and the
    # terminal one are both stored, so the run does not look unfinished.
    saved = [e.event_type for call in store.save_events.await_args_list for e in call.args[0]]
    assert saved == [EventType.PIPELINE_STARTED, EventType.PIPELINE_FAILED]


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


# ── Review of PR 327 ───────────────────────────────────────────────────


def test_done_frame_lists_phase_warnings_with_the_errors():
    import inspect

    from reasoner.api.execution.sse_observer import RunStream

    assert "phase_warnings" in inspect.getsource(RunStream.done)


def test_article_answer_card_keeps_metrics_and_traceability():
    from reasoner.application.services.serializers_synthesis import _ser_5

    state = PipelineState(problem="q")
    state.writing_state.update({
        "humanized_article": "Body.", "final_article": "Body.", "title": "T",
        "metrics": {"word_count": 1}, "claim_traceability": [{"claim": "c"}],
    })
    ws = _ser_5(state)["writing_state"]
    assert ws["metrics"] == {"word_count": 1}
    assert ws["claim_traceability"] == [{"claim": "c"}]
    assert ws["title"] == "T"


@pytest.mark.asyncio
async def test_empty_copy_edit_keeps_the_edited_draft():
    from reasoner.application.flows.article_phases import run_article_style_copy_edit_phase

    services = MagicMock()
    services.call_llm = AsyncMock(return_value=("   ", {"model": "m"}))
    state = PipelineState(problem="q")
    state.writing_state["final_article"] = "The edited draft."
    await run_article_style_copy_edit_phase(state, services)

    assert state.writing_state["final_article"] == "The edited draft."
    assert state.writing_state["humanized_article"] == "The edited draft."
    assert any(d.startswith("article.copy_edit") for d in state.degradations)
    assert not any("copy edit" in e.lower() for e in state.errors)


@pytest.mark.asyncio
async def test_coding_spec_maps_or_drops_file_entries_without_a_path():
    import json as _json

    from reasoner.application.flows.coding_phases import run_coding_spec_phase

    spec = {"files": [
        "a.py", {"file": "b.py", "purpose": "x"}, {"name": "c.py"}, {"purpose": "no path"}, "",
    ]}
    services = MagicMock()
    services.call_llm = AsyncMock(return_value=(_json.dumps(spec), {"model": "m"}))
    state = PipelineState(problem="q")
    await run_coding_spec_phase(state, services)

    files = state.coding_state["files_to_generate"]
    assert [f["path"] for f in files] == ["a.py", "b.py", "c.py"]
    assert files[1]["purpose"] == "x"


@pytest.mark.asyncio
async def test_jury_unscored_critic_gets_the_mean_weight():
    from reasoner.application.flows.jury_phases import run_jury_weighted_ranking_phase
    from reasoner.domain.core_types import CriticScore, MetaEvaluation

    def _critic(cid, g1, g2):
        return CriticScore(
            critic_id=cid, critic_model="m", ranking=[], dissenting_note="",
            candidate_scores={"g1": SimpleNamespace(total=g1), "g2": SimpleNamespace(total=g2)},
        )

    state = PipelineState(problem="q")
    state.critic_scores = [_critic("critic_1", 6.0, 5.0), _critic("critic_2", 2.0, 8.0)]
    state.meta_evaluation = MetaEvaluation(
        critic_reliability={"critic_1": 9, "critic_2": {"note": "ok"}},
        bias_analysis={}, agreement_rate=None, most_reliable_critic="",
        least_reliable_critic="", meta_insight="",
    )
    await run_jury_weighted_ranking_phase(state, SimpleNamespace(log=lambda *a, **k: None))

    # Weighted 9 and 9 (the mean), g2 leads 6.5 to 4. The old 1.0 fallback
    # muted critic_2, so critic_1's narrow preference for g1 won.
    assert state.jury_weighted_ranking == ["g2", "g1"]


def test_cli_jury_table_shows_a_refuted_tag():
    import importlib

    from rich.console import Console

    from reasoner.domain.core_types import ClaimLabel, VerificationResult

    # The package re-exports the function under the module's name.
    render = importlib.import_module("reasoner.application.services.renderers._render_jury")

    state = PipelineState(problem="q")
    state.verification_results = [VerificationResult(
        claim="The moon is cheese", source_generator="g1", verdict=ClaimLabel.UNKNOWN,
        evidence="[REFUTED] It is rock.", confidence=None,
    )]
    out = Console(record=True, width=200)
    with patch.object(render, "console", out):
        render._render_jury(state)
    assert "REFUTED" in out.export_text()


# ── Not-checked items of PR 327 ────────────────────────────────────────


def _synthesis_runs():
    """Each method that sets the final answer itself, as (module, runner)."""
    from reasoner.application.flows import (
        brainstorming_phases,
        iterative_critique_phases,
        self_refine,
    )
    from reasoner.application.flows.iterative_critique_phases import AdversarialRound
    from reasoner.domain.core_types import CriticDimensionScore

    async def _sr(state, services):
        state.self_refine_state["rounds"] = [
            {"round": 1, "answer": "a1", "flaws": [], "score": 9.0, "degraded": False}
        ]
        await self_refine.SelfRefineFlow()._run_synthesis(state, services)

    async def _ic(state, services):
        state.adversarial_rounds = [AdversarialRound(
            round_number=1, answer="a1", critic_model="c",
            critic_score=CriticDimensionScore(8, 8, 8, 8),
            flaws_identified=[], verdict="ACCEPT",
        )]
        await iterative_critique_phases.run_synthesis_phase(state, services)

    async def _vs(state, services):
        state.brainstorming_state["developments"] = [{"title": "idea"}]
        await brainstorming_phases.run_brainstorm_synthesis_phase(state, services)

    return [(self_refine, _sr), (iterative_critique_phases, _ic), (brainstorming_phases, _vs)]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(3), ids=["self_refine", "iterative_critique", "brainstorm"])
async def test_direct_synthesis_records_answerability(index):
    """The web path never reaches ReasonerPipeline.run, so these three methods
    must record answerability themselves, after the final answer is set."""
    import json as _json

    module, run = _synthesis_runs()[index]
    seen: list = []
    services = MagicMock()
    services.call_llm = AsyncMock(return_value=(
        _json.dumps({"core_solution": "Answer.", "critical_insights": ["i"]}), {"model": "m"}
    ))
    state = PipelineState(problem="q")
    with patch.object(module, "record_answerability", lambda s: seen.append(s.final_solution)):
        await run(state, services)

    assert seen and seen[-1] is state.final_solution is not None


def test_every_translated_method_has_a_synthesis_step():
    """The web driver translates the answer back when "Synthesis" completes.

    A method that pivots but has no such step would answer in English.
    """
    from reasoner.application.flows.factory import WorkflowFactory
    from reasoner.core.constants_limits import NATIVE_LANGUAGE_METHODS
    from reasoner.domain.preset_registry import PRESETS

    factory = WorkflowFactory()
    missing = [
        method
        for method in sorted({p["method"] for p in PRESETS.values()} - NATIVE_LANGUAGE_METHODS)
        if "Synthesis" not in [
            s.name for s in factory.get_strategy(method).get_phases(PipelineState(problem="q"))
        ]
    ]
    assert missing == []

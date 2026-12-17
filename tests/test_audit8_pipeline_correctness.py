"""Audit 8 Phase 5, pipeline correctness: one test per finding.

Behaviour under test: the critical flags of the cognitive, dialectical, article
and iterative-critique flows (WS2-1), finalize_solution (WS2-2, WS2-8), the
stress-test parse (WS2-3), iterative-critique flaws (WS2-4), the CLI resume
(WS2-5), the FinalSolution save/load (WS2-6), the jury parsing and ranking
(WS2-7), the per-run translator with its cost (WS3-4, WS3-2), and uploaded
attachment text reaching the problem every phase reads (WS12-3).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.application.flows.article import ArticleFlow
from reasoner.application.flows.base import PhaseStep
from reasoner.application.flows.cognitive import (
    CoVEFlow,
    PoTFlow,
    SelfDiscoverFlow,
    SoTFlow,
    ToTFlow,
)
from reasoner.application.flows.dialectical import (
    AnalogicalFlow,
    BayesianFlow,
    DialecticalFlow,
    PreMortemFlow,
    ScientificFlow,
    SocraticFlow,
)
from reasoner.application.flows.factory import WorkflowFactory
from reasoner.application.flows.iterative_critique import IterativeCritiqueFlow
from reasoner.application.flows.runner import WorkflowRunner
from reasoner.core.exceptions import PhaseError
from reasoner.domain.core_types import (
    CriticDimensionScore,
    CriticScore,
    EvidenceBundle,
    FinalSolution,
    MetaCognitiveAudit,
    SolutionCandidate,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._context import to_context_dict

pytestmark = pytest.mark.unit


class _Services:
    router = None

    def __init__(self, reply: str = "{}"):
        self.reply = reply
        self.logs: list[str] = []

    def log(self, tag, message, state=None):
        self.logs.append(message)

    async def call_llm(self, role, system_prompt, user_prompt, state, **kwargs):
        return self.reply, {"model": "fake"}


# ── WS2-1: a failed generating phase stops the run ─────────────────────────────

_FLOWS = [
    CoVEFlow, SoTFlow, ToTFlow, PoTFlow, SelfDiscoverFlow,
    ScientificFlow, SocraticFlow, PreMortemFlow, BayesianFlow, DialecticalFlow, AnalogicalFlow,
    IterativeCritiqueFlow,
]


def _phase_lists():
    for cls in _FLOWS:
        yield pytest.param(cls().get_phases(PipelineState(problem="q")), id=cls.__name__)
    flow = ArticleFlow()
    yield pytest.param(flow._get_phases_legacy(PipelineState(problem="q")), id="Article-legacy")
    yield pytest.param(flow._get_phases_adapter(PipelineState(problem="q")), id="Article-adapter")


@pytest.mark.parametrize("steps", _phase_lists())
def test_generating_phase_and_synthesis_are_critical(steps):
    assert steps[-1].name == "Synthesis" and steps[-1].critical
    # IterativeCritique's debate loop stays non-critical, so a timeout keeps the
    # rounds it finished; its Synthesis refuses to run with none (tested below).
    assert sum(s.critical for s in steps) >= (1 if len(steps) == 2 else 2)


def test_every_registered_flow_has_a_critical_phase():
    """A flow with no critical phase finishes a run whose every phase failed."""
    factory = WorkflowFactory()
    missing = [
        method for method in factory._strategies
        if not any(s.critical for s in factory.get_strategy(method).get_phases(
            PipelineState(problem="q")
        ))
    ]
    assert missing == []


@pytest.fixture
def _layer_b_off(monkeypatch):
    import reasoner.application.services.egress_policy as policy

    monkeypatch.setattr(
        policy, "resolve_egress_policy", lambda *a, **k: SimpleNamespace(layer_b_enabled=False)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", _phase_lists())
async def test_first_critical_phase_failing_stops_the_run(steps, _layer_b_off):
    """The real runner: the failure is fatal and no later phase is paid for."""
    first = next(s for s in steps if s.critical)
    ran: list[str] = []

    def fake(step):
        async def fn(state, services, **kwargs):
            ran.append(step.name)
            if step is first:
                raise ValueError("model returned nothing")
        return fn

    strategy = SimpleNamespace(get_phases=lambda state: [
        PhaseStep(s.num, s.name, fake(s), s.serializer, critical=s.critical) for s in steps
    ])
    monitor = MagicMock()
    monitor.evaluate = AsyncMock(return_value=SimpleNamespace(passed=True, score=1.0, reason=""))
    services = SimpleNamespace(router=None, log=lambda *a, **k: None)
    runner = WorkflowRunner(services, monitor=monitor)
    services.run_phase = runner.run_phase
    state = PipelineState(problem="q")

    await runner.run(strategy, state)

    assert ran == [s.name for s in steps[: steps.index(first) + 1]]
    assert state._run_fatal is True


@pytest.mark.asyncio
async def test_ic_synthesis_refuses_a_debate_with_no_round():
    from reasoner.application.flows.iterative_critique_phases import run_synthesis_phase

    services = _Services()
    services.call_llm = AsyncMock()
    with pytest.raises(PhaseError):
        await run_synthesis_phase(PipelineState(problem="q"), services)
    services.call_llm.assert_not_called()


# ── WS2-2 and WS2-8: finalize_solution ────────────────────────────────────────

def test_high_stakes_answer_has_scope_and_missing_facts(monkeypatch):
    from reasoner.application.flows.synthesis_phase import finalize_solution
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "STAKES_POLICY_MODE", "active")
    state = PipelineState(problem="What is the max dosage of ibuprofen?")

    fs = finalize_solution('{"core_solution": "Ask a doctor."}', state, _Services())

    assert set(fs.scope) == {"jurisdiction", "as_of"}
    assert fs.open_questions, "the gate's missing-facts questions are surfaced"


def test_dict_core_solution_and_string_insights_do_not_break_synthesis():
    from reasoner.application.flows.synthesis_phase import finalize_solution

    raw = json.dumps({"core_solution": {"text": "x"}, "critical_insights": "one insight"})
    fs = finalize_solution(raw, PipelineState(problem="q"), _Services())

    assert "- one insight" in fs.core_solution
    assert "- o\n" not in fs.core_solution
    assert fs.critical_insights == ["one insight"]


# ── WS2-3: one bad stress entry loses only itself ──────────────────────────────

@pytest.mark.asyncio
async def test_malformed_stress_entries_keep_the_valid_ones():
    from reasoner.application.flows.perspective_phases import run_stress_test_phase

    entries = [
        {"scenario": "optimal", "survival_rate": 0.8, "failure_mode": "a"},
        {"scenario": "adversarial", "survival_rate": "40%", "failure_mode": "b"},
        {"scenario": "optimal", "survival_rate": None, "failure_mode": None},
        {"scenario": "optimal", "survival_rate": "inf", "failure_mode": "c"},
        {"scenario": "optimal", "survival_rate": 90, "failure_mode": "d"},
        "not an entry",
    ]
    state = PipelineState(problem="q")
    state.top_candidates = [SolutionCandidate("constructive", "answer", [], "m")]

    await run_stress_test_phase(state, _Services(json.dumps({"stress_tests": entries})))

    assert [r.survival_rate for r in state.stress_results] == [0.8, 0.0, 0.0, 0.0, 1.0]
    assert state.errors == []


# ── WS2-4: string flaws do not crash convergence ───────────────────────────────

@pytest.mark.asyncio
async def test_string_flaws_become_dicts_before_convergence():
    from reasoner.application.flows import iterative_critique_phases as icp

    rounds = []
    for n in range(1, 4):
        reply = json.dumps({
            "flaws_identified": ["vague", "wrong"],
            "scores": {"factuality": n * 3},  # spread, so the flaw check is reached
            "verdict": "REVISE",
        })
        rounds.append(
            await icp._llm_critic_round(PipelineState(problem="q"), _Services(reply), "a", n)
        )

    # Kept, not dropped (a REVISE with its flaws dropped restarted the answer);
    # as dicts, so check_convergence can index them: same top flaw x3 is a stalemate.
    assert all(r.flaws_identified == [{"flaw": "vague"}, {"flaw": "wrong"}] for r in rounds)
    assert icp.check_convergence(rounds) == (True, "stalemate_detected")


# ── WS2-5: resume does not double the candidates ───────────────────────────────

@pytest.mark.asyncio
async def test_resume_runs_from_a_fresh_state(tmp_path):
    from reasoner.application.orchestrator import PreflightDecision
    from reasoner.main import main
    from reasoner.models import save

    path = tmp_path / "state.json"
    save(PipelineState(problem="saved problem"), str(path))
    args = MagicMock()
    args.list_presets = args.list_models = args.benchmark = args.benchmark_all = False
    args.resume = str(path)
    args.force_pipeline = True
    args.output = args.save_state = ""

    with patch("reasoner.main.PipelineOrchestrator") as orch, \
         patch("reasoner.application.services.pipeline_service.ReasonerPipeline") as pipeline, \
         patch("reasoner.main.render_pipeline_result"), \
         patch("reasoner.main.export_to_json"):
        orch.return_value.preflight = AsyncMock(return_value=PreflightDecision(
            action="pipeline", router=MagicMock(), effective_preset_name="multi-perspective-budget",
        ))
        pipeline.return_value.run = AsyncMock(return_value=PipelineState(problem="p"))
        await main(args)

    assert orch.return_value.preflight.call_args.args[1] is None
    assert pipeline.call_args.kwargs.get("initial_state") is None


# ── WS2-6: a saved FinalSolution comes back whole ──────────────────────────────

def test_final_solution_round_trip_keeps_every_field(tmp_path):
    from reasoner.models import load, save

    fs = FinalSolution(
        core_solution="answer",
        critical_insights=["i"],
        action_blueprint=[{"step": "1", "action": "a"}],
        open_questions=["q"],
        claim_labels={},
        meta_audit=MetaCognitiveAudit("a", "b", "c", "d", "e"),
        sources=[{"title": "t", "url": "https://x.example"}],
        layout_hints={"layout": "list"},
        verification_audit={"verdict": "ok"},
        evidence={"claim": EvidenceBundle(label="VERIFIED", checks_run=["ran"], source="sensor")},
        scope={"jurisdiction": "GR", "as_of": "2026-12-01"},
        reliability={"level": "refer", "reasons": ["r"]},
    )
    state = PipelineState(problem="q")
    state.final_solution = fs
    path = tmp_path / "s.json"

    save(state, str(path))

    assert load(str(path)).final_solution == fs


# ── WS2-7: jury parsing and ranking ───────────────────────────────────────────

def test_jury_generation_with_text_confidence_survives():
    from reasoner.application.flows.jury_phases import _create_generation_candidate

    c = _create_generation_candidate(
        {"solution": "s", "confidence": "high", "key_claims": None}, "generator_1", "m"
    )

    assert (c.solution, c.confidence, c.key_claims) == ("s", 0.0, [])


@pytest.mark.asyncio
async def test_jury_ranking_is_a_mean_not_a_sum():
    """Summed, three critics at 8 outranked one critic at 9."""
    from reasoner.application.flows.jury_phases import run_jury_weighted_ranking_phase

    def dims(v):
        return CriticDimensionScore(v, v, v, v)

    state = PipelineState(problem="q")
    state.critic_scores = [
        CriticScore("critic_1", "m", {"generator_1": dims(8), "generator_2": dims(9)}, [], ""),
        CriticScore("critic_2", "m", {"generator_1": dims(8)}, [], ""),
        CriticScore("critic_3", "m", {"generator_1": dims(8)}, [], ""),
    ]

    await run_jury_weighted_ranking_phase(state, _Services())

    assert state.jury_weighted_ranking == ["generator_2", "generator_1"]


@pytest.mark.asyncio
async def test_jury_list_reliability_does_not_break_ranking():
    from reasoner.application.flows.jury_phases import (
        run_jury_verify_and_meta_eval_phase,
        run_jury_weighted_ranking_phase,
    )

    state = PipelineState(problem="q")
    state.critic_scores = [
        CriticScore("critic_1", "m", {"generator_1": CriticDimensionScore(5, 5, 5, 5)}, [], "")
    ]
    services = _Services(json.dumps({"critic_reliability": ["critic_1"], "verifications": "x"}))

    await run_jury_verify_and_meta_eval_phase(state, services)
    await run_jury_weighted_ranking_phase(state, services)

    assert state.meta_evaluation.critic_reliability == {}
    assert state.jury_weighted_ranking == ["generator_1"]


# ── WS3-4, WS3-2: each run translates with its own router, and pays for it ─────

class _Router:
    def __init__(self, name: str):
        self.name = name

    async def call(self, role, system_prompt, user_prompt, **kwargs):
        return f"translated by {self.name}", {"cost_usd": 0.002}


@pytest.fixture
def _no_deepl(monkeypatch):
    from reasoner.infrastructure.translation import composite

    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    composite.reset_composite_translator()
    yield composite
    composite.reset_composite_translator()


@pytest.mark.asyncio
async def test_each_run_translates_with_its_own_router(_no_deepl):
    await _no_deepl.get_composite_translator(router=_Router("A")).translate("x", "EN")
    b = await _no_deepl.get_composite_translator(router=_Router("B")).translate("x", "EN")

    assert b.text == "translated by B"
    assert b.cost_usd == 0.002


@pytest.mark.asyncio
async def test_translation_cost_reaches_the_run_total(_no_deepl):
    from reasoner.application.pipeline import ReasonerPipeline

    state = PipelineState(problem="Hallo Welt", language="German")
    async def _add_cost(st, cost_usd):  # ReasonerPipeline._add_cost minus the cap check
        st.total_cost_usd += cost_usd

    fake_self = SimpleNamespace(
        router=_Router("run"), _log=lambda *a, **k: None, _add_cost=_add_cost
    )

    await ReasonerPipeline._phase_cross_language_translate_in(fake_self, state)

    assert state.pivot_active is True
    assert state.total_cost_usd == pytest.approx(0.002)


# ── WS12-3: uploaded text reaches every phase ────────────────────────────────

_FILE_TEXT = "The launch moved to March."
_ATTACHMENT = {
    "file_id": "0a1b2c3d",
    "filename": "notes.txt",
    "mime_type": "text/plain",
    "extracted_text": _FILE_TEXT,
}


class _StopBeforeFusionError(Exception):
    pass


def test_seed_state_carries_the_request_attachments():
    from reasoner.api.execution.pipeline import _seed_state
    from reasoner.api.schemas import RunRequest
    from reasoner.domain.saas import SubscriptionTier

    req = RunRequest(problem="Summarise the attachment", attachments=[_ATTACHMENT])
    preflight = SimpleNamespace(
        effective_preset_name="auto-budget", recalled_chunks=None, auto_selected_method=None
    )

    state, _ = _seed_state(req, preflight, None, None, SubscriptionTier.FREE)

    assert state.attachments[0]["extracted_text"] == _FILE_TEXT


@pytest.mark.asyncio
async def test_attachment_text_is_in_the_problem_before_the_first_phase():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    state = PipelineState(problem="Summarise the attachment")
    state.attachments = [dict(_ATTACHMENT)]
    seen: dict[str, str] = {}

    async def _fusion(_self, st):
        seen["problem"], seen["enhanced"] = st.problem, st.enhanced_problem
        raise _StopBeforeFusionError

    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget",
        enhance_prompt=False, initial_state=state,
    )
    with (
        patch.object(settings, "DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED", False),
        patch.object(ReasonerPipeline, "_phase_fusion", _fusion),
        pytest.raises(_StopBeforeFusionError),
    ):
        await pipeline.run(state.problem)

    for text in (seen["problem"], seen["enhanced"]):
        assert text.startswith("Summarise the attachment")
        assert "<<<EXTERNAL_CONTENT>>>" in text and _FILE_TEXT in text


@pytest.mark.asyncio
async def test_synthesis_gets_the_attachment_once_and_without_delimiter_noise():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings
    from reasoner.phases._universal import synthesis_prompt

    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget"
    )
    with patch.object(settings, "DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED", False):
        block = await pipeline._build_attachment_context([dict(_ATTACHMENT)])
    # The state as ReasonerPipeline.run leaves it for the phases.
    state = PipelineState(problem=f"Summarise the attachment\n\n{block}")
    state.attachments = [dict(_ATTACHMENT)]

    assert to_context_dict(state, phase="synthesis")["problem"] == "Summarise the attachment"
    prompt = synthesis_prompt(state)
    assert prompt.count(_FILE_TEXT) == 1
    assert "[delimiter removed]" not in prompt


@pytest.mark.asyncio
async def test_attach_files_does_not_append_the_block_twice():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget"
    )
    state = PipelineState(problem="Summarise the attachment")
    state.enhanced_problem = state.problem
    state.attachments = [dict(_ATTACHMENT)]

    with patch.object(settings, "DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED", False):
        await pipeline._attach_files(state)
        await pipeline._attach_files(state)  # a seeded state that already has it

    assert state.problem.count(_FILE_TEXT) == 1
    assert state.enhanced_problem.count(_FILE_TEXT) == 1


@pytest.mark.asyncio
async def test_an_attached_medical_text_does_not_make_the_run_high_stakes(monkeypatch):
    from reasoner.application.flows.synthesis_phase import finalize_solution
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "STAKES_POLICY_MODE", "active")
    monkeypatch.setattr(settings, "DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED", False)
    pipeline = ReasonerPipeline(
        router=MagicMock(), top_k=3, verbose=False, preset_name="auto-budget"
    )
    state = PipelineState(problem="Fix the citation formatting in this file.")
    state.attachments = [{**_ATTACHMENT, "extracted_text": "What is the max dosage of ibuprofen?"}]
    await pipeline._attach_files(state)

    fs = finalize_solution('{"core_solution": "Done."}', state, _Services())

    assert fs.scope == {}
    assert not fs.open_questions

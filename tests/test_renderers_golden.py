# ruff: noqa: E501
"""Golden-output tests for the 16 method renderers (audit 8 WS7-7).

Each renderer prints through the shared module-level rich ``console``. The
fixture below points that console at a StringIO with a fixed width, no colour
and no legacy-Windows box substitution, so the output is identical on every
platform. Expected output lives in ``tests/golden/renderers/<name>.txt``;
regenerate with ``UPDATE_GOLDEN=1 pytest tests/test_renderers_golden.py``.
"""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reasoner.application.services.renderers import (
    RendererService,
    _render_analogical,
    _render_bayesian,
    _render_cove,
    _render_debate,
    _render_delphi,
    _render_dialectical,
    _render_jury,
    _render_multi_perspective,
    _render_pot,
    _render_pre_mortem,
    _render_research,
    _render_scientific,
    _render_self_discover,
    _render_socratic,
    _render_sot,
    _render_tot,
    _shared,
    renderer_service,
)
from reasoner.domain.core_types import (
    Assumption,
    CriticDimensionScore,
    CriticScore,
    CritiqueScore,
    Decomposition,
    FinalSolution,
    GenerationCandidate,
    MetaCognitiveAudit,
    MetaEvaluation,
    ScenarioType,
    SolutionCandidate,
    StressTestResult,
    SubProblem,
    VerificationResult,
)
from reasoner.domain.models import ClaimLabel, PerspectiveType, TaskType
from reasoner.domain.pipeline_state import PipelineState

GOLDEN_DIR = Path(__file__).parent / "golden" / "renderers"


@pytest.fixture
def out(monkeypatch):
    """Redirect the shared console into a buffer; returns a getter for the text."""
    buf = io.StringIO()
    con = _shared.console
    monkeypatch.setattr(con, "file", buf)
    monkeypatch.setattr(con, "_width", 100)
    monkeypatch.setattr(con, "_color_system", None)
    monkeypatch.setattr(con, "legacy_windows", False)
    monkeypatch.setattr(con, "no_color", True)
    return lambda: "\n".join(line.rstrip() for line in buf.getvalue().replace("\r\n", "\n").split("\n"))


def check_golden(name: str, text: str) -> None:
    path = GOLDEN_DIR / f"{name}.txt"
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    assert path.exists(), f"missing golden {path}; run with UPDATE_GOLDEN=1"
    expected = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert text == expected


# ── state builders ───────────────────────────────────────────────────

BLUEPRINT = [
    {"step": 1, "action": "Ship pilot", "time_horizon": "30d", "go_criteria": "p95 < 2s", "fallback": "Roll back"},
    "Plain string step",
]
META = MetaCognitiveAudit(
    most_dangerous_assumption="Demand is stable",
    dominant_bias="Anchoring",
    remaining_uncertainty="Vendor pricing",
    assumption_failure_impact="Margin collapses",
    non_obvious_insight="Churn leads signups",
)


def _final(**kw) -> FinalSolution:
    base = dict(
        core_solution="Adopt the staged rollout.",
        critical_insights=["Insight one", "Insight two"],
        action_blueprint=list(BLUEPRINT),
        open_questions=["Who owns rollback?"],
        claim_labels={"Claim A": ClaimLabel.VERIFIED, "Claim B": ClaimLabel.UNKNOWN},
        meta_audit=META,
    )
    base.update(kw)
    return FinalSolution(**base)


def _base() -> PipelineState:
    s = PipelineState(problem="Should we migrate?", preset_name="test")
    # Fixed offset keeps the "(12.0s)" rule title stable (tolerance 0.05s).
    s.started_at = datetime.now(UTC) - timedelta(seconds=12.02)
    s.phase_models = {
        "classification": "model/a",
        "scoring": "model/b",
        "custom_role": "perplexity/sonar-pro",
    }
    s.errors = ["something degraded"]
    s.final_solution = _final()
    return s


def _stress() -> list[StressTestResult]:
    return [
        StressTestResult(ScenarioType.OPTIMAL, 0.9, "none", "n/a"),
        StressTestResult(ScenarioType.CONSTRAINT_VIOLATION, 0.5, "budget cut", "descope"),
        StressTestResult(ScenarioType.ADVERSARIAL, 0.2, "attacker", "isolate"),
    ]


def _scores() -> list[CritiqueScore]:
    return [
        CritiqueScore(PerspectiveType.CONSTRUCTIVE, 8, 7, 6, 9, ["optimism", "anchoring", "x"], "steel"),
        CritiqueScore(PerspectiveType.DESTRUCTIVE, 5, 6, 7, 4, [], "steel"),
    ]


def _cand(p: PerspectiveType, text: str) -> SolutionCandidate:
    return SolutionCandidate(p, text, ["key a", "key b"], "model/x")


def multi_perspective() -> PipelineState:
    s = _base()
    s.task_type = TaskType.STRATEGIC
    s.task_type_rationale = "Trade-offs dominate"
    s.decomposition = Decomposition(
        [SubProblem("SP1", "Estimate cost", [], [], [])],
        [Assumption("Traffic doubles", ClaimLabel.HYPOTHESIS), Assumption("Budget fixed", ClaimLabel.VERIFIED)],
        [],
    )
    s.scores = _scores()
    s.top_candidates = [_cand(PerspectiveType.CONSTRUCTIVE, "c")]
    s.stress_results = _stress()
    return s


def debate() -> PipelineState:
    s = _base()
    s.phase_models.update({"constructive": "pro/model", "destructive": "con/model"})
    s.task_type = TaskType.ANALYTICAL
    s.task_type_rationale = "Contested claim"
    s.candidates = [
        _cand(PerspectiveType.CONSTRUCTIVE, "Yes, migrate."),
        _cand(PerspectiveType.DESTRUCTIVE, "No, stay."),
    ]
    s.scores = _scores()
    s.stress_results = _stress()
    return s


def research() -> PipelineState:
    s = _base()
    s.decomposition = {  # dict branch of the renderer
        "sub_problems": [{"id": "RQ1", "description": "What is known?", "constraints": ["peer reviewed", "post-2020"]}],
        "assumptions": [{"label": ClaimLabel.HYPOTHESIS, "text": "Sources agree", "rationale": "Untested"}],
    }
    s.scores = _scores()
    s.top_candidates = [_cand(PerspectiveType.CONSTRUCTIVE, "c")]
    s.stress_results = _stress()
    return s


def jury() -> PipelineState:
    s = _base()
    s.generation_candidates = [
        GenerationCandidate("generator_1", "m/one", "sol", 0.75, ["c"], "A short approach"),
        GenerationCandidate("generator_2", "", "sol", 0.3, ["c"], "An approach summary that runs well past sixty characters in length"),
    ]
    dims = CriticDimensionScore(8, 7, 6, 9)
    s.critic_scores = [
        CriticScore("critic_1", "m/c1", {"generator_1": dims}, ["generator_1"], "Disagrees on scope"),
        CriticScore("critic_2", "m/c2", {"generator_2": dims}, ["generator_2"], ""),
    ]
    s.verification_results = [
        VerificationResult("A short claim", "generator_1", ClaimLabel.VERIFIED, "ev", 0.9),
        VerificationResult("A claim that is considerably longer than forty characters", "generator_2", ClaimLabel.UNKNOWN, "ev", 0.4),
    ]
    s.meta_evaluation = MetaEvaluation(
        {"critic_1": 8.5, "critic_2": {"score": 6}, "critic_3": {"score": "n/a"}, "critic_4": "junk"},
        {},
        0.65,
        "critic_1",
        "critic_2",
        "Critics split on risk",
    )
    s.final_solution = _final(
        generator_attribution={"generator_1": "Core plan"},
        critic_weighting={"critic_1": 0.6, "critic_2": 0.4},
    )
    return s


def scientific() -> PipelineState:
    s = _base()
    s.scientific_state = {
        "hypotheses": [{"id": 1, "statement": "Latency drives churn", "logic": "Slow means leave", "falsifiability": "A/B test"}],
        "test_results": [
            {"hypothesis_id": 1, "result": "SUPPORTED", "experiment": "A/B", "reasoning": "p<0.05"},
            {"hypothesis_id": 2, "result": "REFUTED", "experiment": "Cohort", "reasoning": "No effect"},
        ],
    }
    s.stress_results = _stress()
    return s


def socratic() -> PipelineState:
    s = _base()
    s.socratic_state = {
        "questions": [{"id": 1, "target_concept": "justice", "question": "What is fair?"}],
        "answers": [
            {"question_id": 1, "answer": "Equal share", "contradiction_found": "Fails for need", "insight": "Fairness is contextual"},
            {"question_id": 2, "answer": "Merit", "insight": "Merit is circular"},
        ],
    }
    return s


def pre_mortem() -> PipelineState:
    s = _base()
    s.pre_mortem_state = {
        "failure_narrative": {"scenario": "Launch failed", "what_happened": "Outage hit.", "immediate_triggers": ["Bad deploy"]},
        "root_cause": {
            "pivot_decision": "Skipped canary",
            "decision_point": "Week 3",
            "why_it_seemed_reasonable": "Deadline pressure",
            "cascade": ["Deploy", "Outage"],
        },
        "early_signals": [{"day": 3, "signal": "Error spike", "how_to_detect": "Dashboard", "action_threshold": ">1%"}],
        "hardened_solution": "Use canary releases.",
        "safeguards": ["Auto rollback"],
    }
    return s


def bayesian() -> PipelineState:
    s = _base()
    s.bayesian_state = {
        "hypotheses_with_priors": [
            {"id": "H1", "statement": "Demand holds", "prior_probability": 0.6, "reasoning": "Past data"},
            {"id": "H2", "statement": "Demand falls", "prior_probability": 0.4, "reasoning": "Macro"},
        ],
        "posteriors": [
            {"hypothesis_id": "H1", "posterior_probability": 0.8, "explanation": "Evidence favours"},
            {"hypothesis_id": "H2", "posterior_probability": 0.2, "explanation": "Weak"},
        ],
        "most_probable": "H1",
        "sensitivity_results": [
            {"assumption": "Prior of H1", "posterior_shift": "large", "importance": "high"},
            {"assumption": "Likelihood", "posterior_shift": "medium", "importance": "mid"},
            {"assumption": "Noise", "posterior_shift": "small", "importance": "low"},
        ],
        "most_sensitive_assumption": "Prior of H1",
    }
    return s


def dialectical() -> PipelineState:
    s = _base()
    s.dialectical_state = {
        "thesis": "Centralise.",
        "key_commitments": ["Single owner"],
        "antithesis": "Decentralise.",
        "contradictions_exposed": ["Speed vs control"],
        "irreconcilable": ["Owner vs autonomy"],
        "compatible": ["Shared tooling"],
        "aufhebung": "Federate with guardrails.",
        "preserved_from_thesis": ["Standards"],
        "preserved_from_antithesis": ["Autonomy"],
        "new_insights": ["Guardrails scale"],
    }
    return s


def analogical() -> PipelineState:
    s = _base()
    s.analogical_state = {
        "abstract_structure": "Flow through a bottleneck.",
        "constraints": ["Fixed capacity"],
        "objectives": ["Throughput"],
        "actors": ["Producers"],
        "core_dynamics": ["Queueing"],
        "structural_type": "network",
        "source_domains": [{"domain": "Traffic", "solved_problem": "Congestion", "key_mechanism": "Metering", "relevance_score": "high"}],
        "analogy_mappings": [{"source_element": "Car", "target_element": "Request", "mapping_type": "1:1", "confidence": "high"}],
        "transfer_steps": ["Add metering"],
        "adaptations_required": ["Tune rate"],
        "caveats": ["Not physical"],
        "transferred_solution": "Rate-limit ingress.",
        "transfer_confidence": "medium",
        "broken_analogies": ["Cars cannot be copied"],
        "unmapped_elements": ["Weather"],
    }
    return s


def delphi() -> PipelineState:
    s = _base()
    s.delphi_state = {
        "round_1_estimates": [
            {"expert_id": "E1", "estimate_label": "10 units", "confidence": "high", "key_assumptions": ["Stable demand"]},
            {"expert_id": "E2", "estimate_value": 20, "confidence": "low"},
        ],
        "aggregated_stats": {"median": "15", "iqr": "10-20", "outlier_expert": "E2"},
        "round_2_estimates": [
            {"expert_id": "E1", "revised_label": "12 units", "position": "revised", "rationale": "Heard E2"},
            {"expert_id": "E2", "revised_estimate": 20, "position": "held", "rationale": "Data"},
        ],
        "consensus": {"median": "14", "remaining_disagreement": "Tail risk"},
        "converged": True,
        "dissent": {"minority_report": "E2 disagrees.", "what_consensus_misses": ["Supply shock"]},
    }
    return s


def cove() -> PipelineState:
    s = _base()
    s.cove_state = {
        "draft_answer": "Draft text.",
        "claims": [{"claim": "Claim one", "confidence": 0.9}],
        "verification_questions": [{"question": "Is it true?", "target_claim": "Claim one"}],
        "verification_answers": [
            {"verdict": "supports", "answer": "Yes", "reasoning": "Source"},
            {"verdict": "contradicts", "answer": "No", "reasoning": "Counter"},
            {"verdict": "unclear", "answer": "?", "reasoning": "None"},
        ],
        "revised_answer": "Revised text.",
        "changes_made": ["Removed claim two"],
    }
    return s


def sot() -> PipelineState:
    s = _base()
    s.sot_state = {
        "sub_problems": [{"id": "S1", "description": "Parse input", "expected_output": "AST"}],
        "solutions": [{"sub_problem_id": "S1", "solution": "Use a PEG parser.", "key_insights": ["Cache results"]}],
        "assembled_answer": "Full assembled answer.",
        "transitions": ["Then evaluate"],
    }
    return s


def tot() -> PipelineState:
    s = _base()
    s.tot_state = {
        "decision_points": [{"id": "D1", "description": "Pick storage"}],
        "evaluations": [
            {"candidate_id": "c1", "score": 8, "verdict": "proceed"},
            {"candidate_id": "c2", "score": 2, "verdict": "reject"},
            {"candidate_id": "c3", "score": 5, "verdict": "maybe"},
        ],
        "final_path": ["c1", "c4"],
        "backtrack_decision": "Backtrack from c3",
    }
    return s


def pot() -> PipelineState:
    s = _base()
    s.pot_state = {
        "code": "print(2 + 2)",
        "explanation": "Add the numbers.",
        "execution_output": "4",
        "execution_error": "warning: deprecated",
        "interpretation": "The sum is four.",
        "computed_answer": "4",
        "caveats": ["Integer only"],
    }
    return s


def self_discover() -> PipelineState:
    s = _base()
    s.self_discover_state = {
        "selected_modules": [{"order": 1, "module": "Critical thinking", "rationale": "Find flaws"}],
        "composition_strategy": "Chain modules in order.",
        "adapted_modules": [{"module": "Critical thinking", "instruction": "Probe", "input": "Plan", "output": "Flaws"}],
        "module_outputs": [{"module": "Critical thinking", "output": "Found two flaws"}],
        "final_answer": "Self-discovered answer.",
        "module_attribution": {"Critical thinking": "Flaw detection"},
    }
    return s


CASES = {
    "analogical": (_render_analogical, analogical),
    "bayesian": (_render_bayesian, bayesian),
    "cove": (_render_cove, cove),
    "debate": (_render_debate, debate),
    "delphi": (_render_delphi, delphi),
    "dialectical": (_render_dialectical, dialectical),
    "jury": (_render_jury, jury),
    "multi_perspective": (_render_multi_perspective, multi_perspective),
    "pot": (_render_pot, pot),
    "pre_mortem": (_render_pre_mortem, pre_mortem),
    "research": (_render_research, research),
    "scientific": (_render_scientific, scientific),
    "self_discover": (_render_self_discover, self_discover),
    "socratic": (_render_socratic, socratic),
    "sot": (_render_sot, sot),
    "tot": (_render_tot, tot),
}


# ── tests ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(CASES))
def test_renderer_golden(name, out):
    render, build = CASES[name]
    render(build())
    check_golden(name, out())


@pytest.mark.parametrize("name", sorted(CASES))
def test_renderer_empty_state_does_not_raise(name, out):
    render, _ = CASES[name]
    render(PipelineState(problem="p", preset_name="test"))
    # Method renderers with a banner rule print it even with no data.
    assert isinstance(out(), str)


def test_debate_without_scores_skips_scorecard(out):
    s = debate()
    s.scores = []
    s.final_solution = None
    s.errors = []
    s.task_type = None
    _render_debate(s)
    assert "Scorecard" not in out()
    assert "VERDICT" not in out()
    assert "Pipeline Warnings" not in out()


def test_debate_tie_scores_highlight_proposition(out):
    s = debate()
    s.scores = [
        CritiqueScore(PerspectiveType.CONSTRUCTIVE, 5, 5, 5, 5, [], "s"),
        CritiqueScore(PerspectiveType.DESTRUCTIVE, 5, 5, 5, 5, [], "s"),
    ]
    _render_debate(s)
    assert "TOTAL" in out()


def test_final_solution_may_be_a_plain_dict(out):
    s = socratic()
    s.final_solution = {"core_solution": "Dict solution", "critical_insights": ["Only insight"], "action_blueprint": []}
    _render_socratic(s)
    text = out()
    assert "Dict solution" in text
    assert "Only insight" in text
    assert "Action Blueprint" not in text


def test_analogical_accepts_a_numeric_relevance_score(out):
    s = analogical()
    s.analogical_state["source_domains"][0]["relevance_score"] = 0.8
    _render_analogical(s)
    assert "0.8" in out()


def test_renderer_service_dispatches_registered_method(out):
    seen = []
    svc = RendererService()
    svc.register("multi-perspective", lambda st: seen.append("mp"))
    svc.register("custom", lambda st: seen.append("custom"))
    svc.render("custom", PipelineState(problem="p"))
    assert seen == ["custom"]
    assert svc.methods == {"multi-perspective", "custom"}


def test_renderer_service_unknown_method_falls_back_to_multi_perspective():
    seen = []
    svc = RendererService()
    svc.register("multi-perspective", lambda st: seen.append("mp"))
    svc.render("no-such-method", PipelineState(problem="p"))
    assert seen == ["mp"]


def test_renderer_service_no_strategies_is_noop():
    RendererService().render("anything", PipelineState(problem="p"))


def test_default_service_unknown_method_renders_multi_perspective(out):
    renderer_service.render("no-such-method", multi_perspective())
    assert "Pipeline Complete" in out()


def test_default_service_registers_all_sixteen_methods():
    assert len(renderer_service.methods) == 16
    assert {"debate", "jury", "tot", "self-discover"} <= renderer_service.methods


def test_debate_opposition_wins_banner(out):
    s = debate()
    s.scores = [
        CritiqueScore(PerspectiveType.CONSTRUCTIVE, 3, 3, 3, 3, [], "s"),
        CritiqueScore(PerspectiveType.DESTRUCTIVE, 9, 9, 9, 9, [], "s"),
    ]
    _render_debate(s)
    assert "OPPOSITION WINS" in out()

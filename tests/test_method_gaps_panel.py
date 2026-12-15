"""Method gaps in the panel methods: debate, jury and Delphi.

Each test fails on the code before the fix. Phases are driven with a scripted
``services`` object, so no model is called.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from reasoner.domain.core_types import CriticDimensionScore, CriticScore
from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.asyncio

EVIDENCE = [{"title": "Postgres benchmark", "snippet": "EVIDENCE-SNIPPET-42", "url": "https://e.x"}]


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; every call is recorded."""

    def __init__(self, reply):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []
        self.router = None

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        return self._reply(role, user_prompt), {"model": f"model-for-{role}"}

    def log(self, *args, **kwargs):
        pass


def _state(**kw) -> PipelineState:
    return PipelineState(problem=kw.pop("problem", "PROBLEM-MIGRATE-TO-POSTGRES"), **kw)


# ── 1. Debaters see the evidence, and the rebuttal sees the problem ───────


async def test_debate_opening_prompt_shows_the_evidence():
    from reasoner.phases.debate import debate_opening_prompt

    state = _state()
    state.web_discovery_results = EVIDENCE
    assert "EVIDENCE-SNIPPET-42" in debate_opening_prompt(state, "A", "for")


async def test_debate_rebuttal_prompt_states_the_problem():
    from reasoner.phases.debate import debate_rebuttal_prompt

    prompt = debate_rebuttal_prompt(_state(), "A", "opponent says no")
    assert "PROBLEM-MIGRATE-TO-POSTGRES" in prompt
    assert "<<<EXTERNAL_CONTENT>>>\nopponent says no" in prompt  # model-written, wrapped


# ── 2. The judge's winner and rationale survive into synthesis ───────────


async def test_debate_judge_winner_and_rationale_reach_synthesis():
    from reasoner.application.flows.debate_phases import run_debate_judge_phase
    from reasoner.phases._context import to_context_dict

    state = _state()
    state.debate_rounds = [{"round": 1, "type": "opening", "statements": [
        {"side": "A", "content": "for"}, {"side": "B", "content": "against"},
    ]}]
    reply = json.dumps({"scores": [], "winner": "B", "verdict_rationale": "B-HAD-DATA"})
    services = _Services(lambda *_: reply)

    await run_debate_judge_phase(state, services)
    await run_debate_judge_phase(state, services)  # a retry must not duplicate it

    judgments = [r for r in state.debate_rounds if r.get("type") == "judgment"]
    assert len(judgments) == 1
    assert judgments[0]["winner"] == "B"
    assert judgments[0]["verdict_rationale"] == "B-HAD-DATA"
    assert "B-HAD-DATA" not in services.calls[-1][1]  # the retried judge does not see it
    context = to_context_dict(state, phase="synthesis")
    assert context["debate_rounds"][-1]["verdict_rationale"] == "B-HAD-DATA"


# ── 3. No cross-examination call on an empty claim list ─────────────────


async def test_debate_cross_examination_skipped_when_both_rebuttals_failed():
    from reasoner.application.flows.debate_phases import run_debate_cross_examine_phase

    state = _state()
    state.debate_rounds = [{"round": 1, "type": "opening", "statements": [{}, {}]}]
    services = _Services(lambda *_: "{}")
    await run_debate_cross_examine_phase(state, services)
    assert services.calls == []


async def test_debate_cross_examination_runs_only_the_side_with_claims_to_examine():
    from reasoner.application.flows.debate_phases import run_debate_cross_examine_phase

    state = _state()
    state.debate_rounds = [
        {"round": 2, "type": "rebuttal",
         "rebuttals": [{"side": "A", "rebuttal_content": "A-CLAIM"}]}
    ]
    services = _Services(lambda *_: '{"side": "B", "challenges": []}')
    await run_debate_cross_examine_phase(state, services)
    assert [role for role, _ in services.calls] == ["destructive"]
    assert "A-CLAIM" in services.calls[0][1]


# ── 4. The ranking applies the confidence-vs-accuracy penalty ───────────


async def test_jury_ranking_applies_the_confidence_penalty():
    from reasoner.application.flows.jury_phases import run_jury_weighted_ranking_phase

    state = _state()
    state.critic_scores = [
        CriticScore(
            critic_id="critic_1",
            critic_model="m",
            candidate_scores={
                # Confident and wrong: high raw dimensions, heavy penalty.
                "generator_1": CriticDimensionScore(9, 9, 9, 9, confidence_vs_accuracy_penalty=8),
                "generator_2": CriticDimensionScore(7, 7, 7, 7),
            },
            ranking=[],
            dissenting_note="",
        )
    ]
    await run_jury_weighted_ranking_phase(state, _Services(lambda *_: "{}"))
    assert state.jury_weighted_ranking == ["generator_2", "generator_1"]


# ── 5. Fusion keeps the jury guidelines and the critics get them ────────


async def test_fusion_keeps_jury_guidelines_for_the_critics():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.phases.jury import jury_critic_prompt

    pipeline = object.__new__(ReasonerPipeline)
    reply = json.dumps({"causal_chain": [], "jury_guidelines": ["GUIDELINE-CITE-SOURCES"]})
    pipeline._call_llm_cached = AsyncMock(return_value=(reply, None))
    pipeline._log = lambda *a, **k: None
    state = _state(preset_name="jury-budget")

    await pipeline._phase_fusion(state)

    assert state.decomposition["jury_guidelines"] == ["GUIDELINE-CITE-SOURCES"]
    assert "GUIDELINE-CITE-SOURCES" in jury_critic_prompt(state)


# ── 6. Jury generators and the verifier see the evidence ────────────────


async def test_jury_generator_and_verifier_prompts_show_the_evidence():
    from reasoner.application.flows.jury_phases import _create_generation_candidate
    from reasoner.phases.jury import jury_generator_prompt, jury_verifier_prompt

    state = _state()
    state.decomposition = {"causal_chain": []}
    state.web_discovery_results = EVIDENCE
    state.generation_candidates = [
        _create_generation_candidate({"key_claims": ["c1"]}, "generator_1", "m")
    ]
    assert "EVIDENCE-SNIPPET-42" in jury_generator_prompt(state, "generator_1")
    assert "EVIDENCE-SNIPPET-42" in jury_verifier_prompt(state)


# ── 8. Delphi: a third round when round 2 has not converged ─────────────


def _delphi_state() -> PipelineState:
    state = _state()
    state.delphi_state["round_1_estimates"] = [
        {"expert_id": f"expert_{i}", "estimate_value": v, "estimate_label": str(v),
         "reasoning": f"R1-REASON-{i}"}
        for i, v in ((1, 1000), (2, 50), (3, 60), (4, 70))
    ]
    state.delphi_state["aggregated_stats"] = {
        "median": 65.0, "iqr": 20, "outlier_expert": "expert_1",
    }
    state.delphi_state["round_2_estimates"] = [
        {"expert_id": f"expert_{i}", "revised_estimate": v, "revised_label": str(v),
         "rationale": f"R2-REASON-{i}"}
        for i, v in ((1, 70), (2, 20), (3, 500), (4, 80))
    ]
    return state


async def test_round_2_prompt_has_the_problem_and_the_others_reasoning():
    from reasoner.phases.delphi import delphi_round2_prompt

    state = _delphi_state()
    prompt = delphi_round2_prompt(state, "expert_1")
    assert "PROBLEM-MIGRATE-TO-POSTGRES" in prompt
    assert "R1-REASON-2" in prompt and "R1-REASON-4" in prompt
    assert "expert_2" not in prompt  # anonymous


async def test_delphi_runs_a_third_round_when_round_2_did_not_converge():
    from reasoner.application.flows.delphi import DelphiFlow
    from reasoner.application.flows.delphi_phases import (
        run_delphi_convergence_phase,
        run_delphi_round3_phase,
    )

    state = _delphi_state()
    services = _Services(lambda *_: json.dumps({"revised_estimate": 75, "rationale": "agree"}))
    await run_delphi_convergence_phase(state, services)
    assert state.delphi_state["converged"] is False

    await run_delphi_round3_phase(state, services)

    assert len(state.delphi_state["round_3_estimates"]) == 4
    assert state.delphi_state["converged"] is True
    assert state.delphi_state["consensus"]["round"] == 3
    expert_1_prompt = next(p for role, p in services.calls if role == "expert_1")
    assert "PROBLEM-MIGRATE-TO-POSTGRES" in expert_1_prompt
    assert "R2-REASON-3" in expert_1_prompt  # the others' round-2 reasoning
    # Bounded: one extra round at most.
    names = [s.name for s in DelphiFlow().get_phases(state)]
    assert names.count("Round 3 Estimates") == 1


async def test_delphi_third_round_skipped_when_round_2_converged():
    from reasoner.application.flows.delphi_phases import run_delphi_round3_phase

    state = _delphi_state()
    state.delphi_state["converged"] = True
    services = _Services(lambda *_: "{}")
    await run_delphi_round3_phase(state, services)
    assert services.calls == []
    assert "round_3_estimates" not in state.delphi_state


# ── 9. Delphi dissent: the latest round's outlier, with its own answer ───


async def test_delphi_dissent_comes_from_the_latest_round_outlier():
    from reasoner.application.flows.delphi_phases import (
        run_delphi_convergence_phase,
        run_delphi_dissent_phase,
    )

    state = _delphi_state()  # round 1 outlier: expert_1; round 2 outlier: expert_3
    services = _Services(lambda *_: "{}")
    await run_delphi_convergence_phase(state, services)
    await run_delphi_dissent_phase(state, services)

    role, prompt = services.calls[-1]
    assert role == "expert_3"
    assert "R2-REASON-3" in prompt
    assert '"estimate": "500"' in prompt


# ── PR 324 review: round 3 with nothing to revise; wrapped statistics ────


async def test_delphi_third_round_skipped_when_round_2_produced_nothing():
    from reasoner.application.flows.delphi_phases import run_delphi_round3_phase

    state = _delphi_state()
    state.delphi_state["round_2_estimates"] = []
    state.delphi_state["converged"] = False
    services = _Services(lambda *_: "{}")
    await run_delphi_round3_phase(state, services)
    assert services.calls == []


async def test_delphi_round_3_prompt_wraps_the_model_written_consensus():
    from reasoner.phases.delphi import delphi_round2_prompt

    state = _delphi_state()
    state.delphi_state["consensus"] = {"consensus_label": "MODEL-LABEL", "converged": False}
    prompt = delphi_round2_prompt(state, "expert_1", round_num=3)
    assert "Median: <<<EXTERNAL_CONTENT>>>\nMODEL-LABEL\n<<<END_EXTERNAL_CONTENT>>>" in prompt

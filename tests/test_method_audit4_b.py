"""Method audit 4, package B: flow rules.

One test per finding (6, 8, 9, 10, 20, S6, S7, S8). Phases run against a scripted
``services`` object, so no model, search or network call is made. Each test fails
on the code before its fix. Plan: docs/plans/method-audit-4-remediation-2026-12-15.md.
"""

from __future__ import annotations

import json

import pytest

from reasoner.core.exceptions import EmptyReplyError, PhaseError
from reasoner.domain.core_types import CriticDimensionScore, SolutionCandidate
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import PerspectiveRegistry

pytestmark = pytest.mark.asyncio


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; every call is recorded."""

    def __init__(self, reply=lambda *_: "{}"):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        out = self._reply(role, user_prompt)
        if isinstance(out, Exception):
            raise out
        return out, {"model": f"model-for-{role}"}

    def log(self, *args, **kwargs):
        pass


def _state(**kw) -> PipelineState:
    return PipelineState(problem=kw.pop("problem", "How should we cut cloud costs?"), **kw)


# ── B1 (finding 6) and B2 (S6): the step that makes the answer is critical ──


async def test_every_flow_ends_in_a_critical_step():
    """The next flow added to the factory must not repeat the gap."""
    from reasoner.application.flows.factory import WorkflowFactory

    factory = WorkflowFactory()
    for method in factory._strategies:
        steps = factory.get_strategy(method).get_phases(_state())
        # Coding has no Synthesis by design: its assemble step is the answer.
        wanted = "Final Assembly" if method == "coding" else "Synthesis"
        step = next((s for s in steps if s.name == wanted), None)
        assert step is not None, f"{method} has no {wanted} step"
        assert step.critical, f"{method}: {wanted} must be critical"


async def test_writing_draft_is_critical_so_an_empty_draft_stops_the_run():
    from reasoner.application.flows.writing import WritingFlow

    draft = next(s for s in WritingFlow().get_phases(_state()) if s.name == "Draft")
    assert draft.critical


async def test_sot_assemble_is_critical_so_all_failed_solves_stop_the_run():
    from reasoner.application.flows.cognitive import SoTFlow

    steps = {s.name: s for s in SoTFlow().get_phases(_state())}
    assert steps["Assemble"].critical


async def test_sot_assemble_raises_when_every_solve_failed():
    from reasoner.application.flows.cognitive_phases import run_sot_assemble_phase

    state = _state()
    state.sot_state["solutions"] = []
    services = _Services()

    with pytest.raises(PhaseError):
        await run_sot_assemble_phase(state, services)
    assert services.calls == []


# ── B3 (finding 8): Delphi converges only with a quorum ────────────────────


def _est(eid: str, value: float) -> dict:
    return {"expert_id": eid, "estimate_value": value, "revised_estimate": value}


async def test_delphi_does_not_converge_when_dissenters_dropped_out():
    from reasoner.application.flows.delphi_phases import run_delphi_convergence_phase

    state = _state()
    state.delphi_state["round_1_estimates"] = [
        _est("expert_1", 10), _est("expert_2", 10), _est("expert_3", 50), _est("expert_4", 90),
    ]
    state.delphi_state["round_2_estimates"] = [_est("expert_1", 10), _est("expert_2", 10)]
    services = _Services()

    await run_delphi_convergence_phase(state, services)

    assert state.delphi_state["converged"] is False
    assert state.delphi_state["consensus"]["converged"] is False
    assert any("quorum" in e for e in state.errors)
    assert services.calls == []
    # Round 3's prompt and the dissent read these: they must not be "unknown".
    assert state.delphi_state["consensus"]["median"] == 10
    assert state.delphi_state["consensus"]["iqr"] == 0


async def test_delphi_convergence_makes_no_call_when_every_revision_failed():
    from reasoner.application.flows.delphi_phases import run_delphi_convergence_phase

    state = _state()
    state.delphi_state["round_1_estimates"] = [_est("expert_1", 10), _est("expert_2", 12)]
    state.delphi_state["round_2_estimates"] = []
    services = _Services()

    await run_delphi_convergence_phase(state, services)

    assert state.delphi_state["converged"] is False
    assert services.calls == []


async def test_delphi_still_converges_with_the_full_panel():
    from reasoner.application.flows.delphi_phases import run_delphi_convergence_phase

    state = _state()
    full = [_est("expert_1", 10), _est("expert_2", 10), _est("expert_3", 11)]
    state.delphi_state["round_1_estimates"] = full
    state.delphi_state["round_2_estimates"] = full

    await run_delphi_convergence_phase(state, _Services())

    assert state.delphi_state["converged"] is True


# ── B4 (S7): no dissent call for an expert with no answer ──────────────────


async def test_delphi_dissent_is_skipped_for_an_expert_with_no_answer():
    from reasoner.application.flows.delphi_phases import run_delphi_dissent_phase

    state = _state()
    state.delphi_state["converged"] = False
    state.delphi_state["aggregated_stats"] = {"outlier_expert": "expert_3"}
    state.delphi_state["round_1_estimates"] = [
        {"expert_id": "expert_1", "estimate_label": "yes"},
        {"expert_id": "expert_2", "estimate_label": "yes"},
    ]
    services = _Services()

    await run_delphi_dissent_phase(state, services)

    assert services.calls == []
    assert "dissent" not in state.delphi_state
    assert not state.errors


# ── B5 (finding 9): Iterative Critique presents the right answer ───────────


def _round(n, answer, scores, verdict, degraded=False):
    from reasoner.application.flows.iterative_critique_phases import AdversarialRound

    return AdversarialRound(
        round_number=n, answer=answer, critic_model="c",
        critic_score=None if scores is None else CriticDimensionScore(*scores),
        flaws_identified=[], verdict=verdict, degraded=degraded,
    )


async def test_ic_prefers_the_accepted_last_round_over_an_earlier_higher_total():
    from reasoner.phases.iterative_critique import _get_best_answer

    state = _state()
    state.adversarial_rounds = [
        _round(1, "ROUND ONE", (10, 10, 10, 5), "REVISE"),  # total 35
        _round(2, "ROUND TWO", (8, 8, 8, 8), "ACCEPT"),     # total 32
    ]

    assert _get_best_answer(state) == "ROUND TWO"


async def test_ic_takes_the_latest_round_when_no_critic_scored_any():
    from reasoner.phases.iterative_critique import _get_best_answer

    state = _state()
    state.adversarial_rounds = [
        _round(1, "ROUND ONE", None, "REVISE"), _round(2, "ROUND TWO", None, "REVISE"),
    ]

    assert _get_best_answer(state) == "ROUND TWO"


async def test_ic_keeps_the_generator_answer_when_the_critic_failed_every_round():
    from reasoner.phases.iterative_critique import _get_best_answer

    state = _state()
    assert _get_best_answer(state) == ""

    state.adversarial_rounds = [
        _round(1, "FIRST", (5, 5, 5, 5), "REVISE", degraded=True),
        _round(2, "LATEST", (5, 5, 5, 5), "REVISE", degraded=True),
    ]
    assert _get_best_answer(state) == "LATEST"


async def test_ic_round_one_with_an_unusable_generator_reply_raises():
    from reasoner.application.flows.iterative_critique_phases import run_generator_phase

    # Retryable: the runner tries the debate again before giving up.
    with pytest.raises(EmptyReplyError):
        await run_generator_phase(_state(), _Services(lambda *_: "not json"), round_num=1)


# ── B6 (finding 10): a file with no content is a failure, not code ─────────


async def test_a_generated_file_with_no_content_is_reported_not_shipped():
    from reasoner.application.flows.coding_phases import run_coding_generate_phase

    def reply(_role, prompt):
        return "```json\n{}\n```" if "bad.py" in prompt else json.dumps({"content": "print(1)"})

    state = _state()
    state.coding_state["files_to_generate"] = [{"path": "good.py"}, {"path": "bad.py"}]

    await run_coding_generate_phase(state, _Services(reply))

    generated = state.coding_state["generated_files"]
    assert [f["path"] for f in generated] == ["good.py"]
    assert any("bad.py" in e for e in state.errors)
    assert all("Generation failed" not in f["content"] for f in generated)


async def test_every_file_without_content_fails_the_phase():
    from reasoner.application.flows.coding_phases import run_coding_generate_phase

    state = _state()
    state.coding_state["files_to_generate"] = [{"path": "only.py"}]

    with pytest.raises(PhaseError):
        await run_coding_generate_phase(state, _Services(lambda *_: "{}"))


# ── B7 (finding 20): one failed call keeps the finished work ───────────────


async def test_jury_runs_the_meta_evaluator_after_the_verifier_failed():
    from reasoner.application.flows.jury_phases import run_jury_verify_and_meta_eval_phase

    def reply(role, _prompt):
        if role == "verifier":
            return RuntimeError("verifier down")
        return json.dumps({"critic_reliability": {"critic_1": 8}, "agreement_rate": 0.5})

    state = _state()
    services = _Services(reply)

    await run_jury_verify_and_meta_eval_phase(state, services)

    assert [r for r, _ in services.calls] == ["verifier", "meta_evaluator"]
    assert state.meta_evaluation.critic_reliability == {"critic_1": 8}
    assert any("verification failed" in e for e in state.errors)


@pytest.mark.parametrize("role", ["verifier", "meta_evaluator"])
async def test_jury_leaves_a_retryable_error_to_the_runner(role):
    from reasoner.application.flows.jury_phases import run_jury_verify_and_meta_eval_phase

    rate_limited = RuntimeError("rate limited")
    rate_limited.status_code = 429

    def reply(r, _prompt):
        return rate_limited if r == role else "{}"

    state = _state()
    with pytest.raises(RuntimeError, match="rate limited"):
        await run_jury_verify_and_meta_eval_phase(state, _Services(reply))
    assert not state.errors


async def test_jury_ranking_says_unweighted_without_a_meta_evaluation():
    from reasoner.application.flows.jury_phases import run_jury_weighted_ranking_phase

    logged: list[str] = []
    services = _Services()
    services.log = lambda tag, msg, *a, **k: logged.append(msg)

    await run_jury_weighted_ranking_phase(_state(), services)

    assert any("unweighted" in m for m in logged)
    assert not any("reliability-weighted" in m for m in logged)


async def test_brainstorm_keeps_the_ideas_of_the_rounds_that_worked():
    from reasoner.application.flows.brainstorming_phases import run_brainstorm_generate_phase

    count = {"n": 0}

    def reply(_role, _prompt):
        count["n"] += 1
        if count["n"] == 3:
            return RuntimeError("round 3 failed")
        return json.dumps({"ideas": [{"idea": f"idea {count['n']}", "probability": 0.1}]})

    state = _state()
    state.brainstorming_state["config"] = {"rounds": 3}

    await run_brainstorm_generate_phase(state, _Services(reply))

    assert [i["idea"] for i in state.brainstorming_state["raw_ideas"]] == ["idea 1", "idea 2"]
    assert any("round 3" in e for e in state.errors)


async def test_brainstorm_with_no_idea_in_any_round_fails_the_phase():
    from reasoner.application.flows.brainstorming_phases import run_brainstorm_generate_phase

    state = _state()
    state.brainstorming_state["config"] = {"rounds": 2}

    with pytest.raises(EmptyReplyError):
        await run_brainstorm_generate_phase(state, _Services(lambda *_: RuntimeError("down")))


async def test_a_brainstorm_retry_keeps_the_run_config():
    from reasoner.quality.criteria import _RESET

    state = _state()
    state.brainstorming_state.update(
        {"config": {"rounds": 2}, "raw_ideas": [{"idea": "a"}], "raw_idea_count": 1}
    )

    _RESET["VS Idea Generation"](state)

    assert state.brainstorming_state == {"config": {"rounds": 2}}


async def test_writing_assemble_keeps_the_draft_when_its_reply_is_unusable():
    from reasoner.application.flows.writing_phases import run_writing_assemble_phase

    state = _state()
    state.writing_state["article"] = "THE DRAFT ARTICLE"

    await run_writing_assemble_phase(state, _Services(lambda *_: "not json"))

    assert state.writing_state["final_article"] == "THE DRAFT ARTICLE"
    assert any("without the fact-check changes" in e for e in state.errors)


async def test_writing_assemble_with_no_article_keeps_the_draft_and_its_abstract():
    from reasoner.application.flows.writing_phases import run_writing_assemble_phase

    state = _state()
    state.writing_state.update({"article": "THE DRAFT ARTICLE", "abstract": "DRAFT ABSTRACT"})

    await run_writing_assemble_phase(state, _Services(lambda *_: json.dumps({"changes_made": []})))

    assert state.writing_state["final_article"] == "THE DRAFT ARTICLE"
    assert state.writing_state["final_abstract"] == "DRAFT ABSTRACT"
    assert any("without the fact-check changes" in e for e in state.errors)


async def test_writing_draft_with_no_article_fails_the_phase():
    from reasoner.application.flows.writing_phases import run_writing_draft_phase

    with pytest.raises(EmptyReplyError):
        await run_writing_draft_phase(_state(), _Services(lambda *_: "{}"))


@pytest.mark.parametrize("antithesis", ["", "  ", None])
async def test_dialectical_stops_when_there_is_no_antithesis(antithesis):
    from reasoner.application.flows.dialectical_phases import (
        run_dialectical_aufhebung_phase,
        run_dialectical_contradictions_phase,
    )

    state = _state()
    state.dialectical_state["thesis"] = "T"
    state.dialectical_state["antithesis"] = antithesis
    services = _Services()

    await run_dialectical_contradictions_phase(state, services)
    await run_dialectical_aufhebung_phase(state, services)

    assert services.calls == []
    assert len([e for e in state.errors if "no antithesis" in e]) == 2


# ── B8 (S8): a good retry clears the "not ranked" warning ──────────────────


async def test_a_good_scoring_retry_removes_the_failed_attempts_warning():
    from reasoner.application.flows.perspective_phases import run_critique_phase

    state = _state()
    state.language = "English"
    state.candidates = [
        SolutionCandidate(
            perspective=PerspectiveRegistry.coerce(p), content=f"{p} plan",
            key_insights=[], model_used="",
        )
        for p in ("constructive", "destructive", "systemic")
    ]
    good = json.dumps({"scores": [
        {"perspective": "constructive", "logical_consistency": 9, "feasibility": 9,
         "novelty": 9, "completeness": 9},
    ]})

    await run_critique_phase(state, _Services(lambda *_: "not json"))
    assert any(d.startswith("mp.critique") for d in state.degradations)

    await run_critique_phase(state, _Services(lambda *_: good))

    assert not any(d.startswith("mp.critique") for d in state.degradations)
    assert not [e for e in state.pending_events if e.get("type") == "phase_warning"]
    assert not [e for e in state.errors if e.startswith("Scoring failed")]

"""Method audit 4, package A: reply parsing and empty output.

One test per finding (5, 7, 17, 19, S9, S10, S11). Phases are driven with a
scripted ``services`` object, so no model, search or network call is made. Each
test fails on the code before its fix. Plan:
docs/plans/method-audit-4-remediation-2026-12-15.md.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.core.exceptions import PhaseError, is_retryable
from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.asyncio


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; every call is recorded."""

    def __init__(self, reply):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []
        self.router = None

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


# ── A1 (finding 5): a numeric answer must not crash Synthesis ──────────────


@pytest.mark.parametrize(("answer", "expected"), [(42, "42"), (0, "0")])
async def test_a_numeric_pot_answer_reaches_the_synthesis_context(answer, expected):
    from reasoner.application.flows.cognitive_phases import run_pot_interpret_phase
    from reasoner.phases._context import to_context_dict

    state = _state()
    state.pot_state["execution_success"] = True
    services = _Services(lambda *_: json.dumps({"interpretation": "i", "answer": answer}))

    await run_pot_interpret_phase(state, services)
    ctx = to_context_dict(state, phase="synthesis")

    assert ctx["candidates"][0]["content"] == expected


# ── A2 (finding 7): an empty reply must not pass a critical first phase ────


@pytest.mark.parametrize("reply", ["", "{}"])
async def test_debate_opening_rejects_empty_replies(reply):
    from reasoner.application.flows.debate_phases import run_debate_opening_phase

    with pytest.raises(PhaseError):
        await run_debate_opening_phase(_state(), _Services(lambda *_: reply))


async def test_debate_opening_keeps_the_side_that_answered():
    from reasoner.application.flows.debate_phases import run_debate_opening_phase

    def reply(role, _prompt):
        return json.dumps({"content": "FOR-STATEMENT"}) if role == "constructive" else ""

    state = _state()
    await run_debate_opening_phase(state, _Services(reply))

    statements = state.debate_rounds[0]["statements"]
    assert [s["content"] for s in statements] == ["FOR-STATEMENT"]
    assert any("'B'" in e for e in state.errors)


async def test_debate_judge_needs_both_openings():
    from reasoner.application.flows.debate_phases import run_debate_judge_phase

    state = _state()
    state.debate_rounds = [{"round": 1, "type": "opening", "statements": [{"content": "only A"}]}]
    services = _Services(lambda *_: json.dumps({"scores": [], "winner": "A"}))

    await run_debate_judge_phase(state, services)

    assert services.calls == []
    assert any("judging skipped" in e for e in state.errors)


@pytest.mark.parametrize("reply", ["", "{}"])
async def test_jury_generate_rejects_empty_replies(reply):
    from reasoner.application.flows.jury_phases import run_jury_generate_phase

    state = _state()
    with pytest.raises(PhaseError):
        await run_jury_generate_phase(state, _Services(lambda *_: reply))
    assert state.generation_candidates == []


async def test_jury_generate_rescues_a_prose_reply():
    from reasoner.application.flows.jury_phases import run_jury_generate_phase

    replies = iter(["Sure, here is my answer in prose.", json.dumps({"solution": "S1"})])
    state = _state()
    services = _Services(lambda *_: next(replies))

    await run_jury_generate_phase(state, services, gen_roles=["generator_1"])

    assert [c.solution for c in state.generation_candidates] == ["S1"]
    assert len(services.calls) == 2


@pytest.mark.parametrize("reply", ["", "{}"])
async def test_delphi_round1_rejects_empty_replies(reply):
    from reasoner.application.flows.delphi_phases import run_delphi_round1_phase

    state = _state()
    with pytest.raises(PhaseError):
        await run_delphi_round1_phase(state, _Services(lambda *_: reply))
    assert state.delphi_state["round_1_estimates"] == []


async def test_delphi_round1_reports_why_prose_replies_failed():
    from reasoner.application.flows.delphi_phases import run_delphi_round1_phase

    with pytest.raises(PhaseError, match="parse error"):
        await run_delphi_round1_phase(_state(), _Services(lambda *_: "I think about 40."))


async def test_delphi_revision_keeps_an_answer_in_the_round1_shape():
    from reasoner.application.flows.delphi_phases import (
        _run_revision_round,
        run_delphi_convergence_phase,
    )

    state = _state()
    state.delphi_state["round_1_estimates"] = [
        {"expert_id": "expert_1", "estimate_value": 40},
        {"expert_id": "expert_2", "estimate_value": 44},
    ]
    state.delphi_state["aggregated_stats"] = {"median": 42, "iqr": 4}
    reply = json.dumps({"estimate_value": 42, "estimate_label": "about 42"})
    services = _Services(lambda *_: reply)

    await _run_revision_round(state, services, 2)
    assert len(state.delphi_state["round_2_estimates"]) == 2

    await run_delphi_convergence_phase(state, services)
    assert state.delphi_state["consensus"]["median"] == 42


async def test_delphi_round1_accepts_a_zero_estimate():
    from reasoner.application.flows.delphi_phases import run_delphi_round1_phase

    state = _state()
    services = _Services(lambda *_: json.dumps({"estimate_value": 0, "estimate_label": ""}))

    await run_delphi_round1_phase(state, services)

    assert len(state.delphi_state["round_1_estimates"]) == 4


@pytest.mark.parametrize("reply", ["", "{}"])
@pytest.mark.parametrize("phase_name", [
    "run_scientific_hypothesize_phase",
    "run_socratic_question_phase",
    "run_pre_mortem_failure_phase",
    "run_bayesian_priors_phase",
    "run_dialectical_thesis_phase",
    "run_analogical_abstraction_phase",
])
async def test_dialectical_critical_first_phases_reject_empty_replies(phase_name, reply):
    from reasoner.application.flows import dialectical_phases

    run = getattr(dialectical_phases, phase_name)
    with pytest.raises(PhaseError) as exc:
        await run(_state(), _Services(lambda *_: reply))
    # One empty reply is often transient: the runner gets its retry first.
    assert is_retryable(exc.value)


# ── A3 (finding 17): null where a list is expected ─────────────────────────


async def test_coding_spec_with_null_lists_builds_prompts():
    from reasoner.application.flows.coding_phases import (
        run_coding_generate_phase,
        run_coding_spec_phase,
    )

    spec = {"language": "python", "files": [
        {"path": "a.py", "dependencies": None, "public_interface": None, "key_decisions": None},
    ]}

    def reply(role, _prompt):
        if role == "coding_spec":
            return json.dumps(spec)
        return json.dumps({"content": "print(1)", "key_decisions": None})

    state = _state()
    services = _Services(reply)
    await run_coding_spec_phase(state, services)
    await run_coding_generate_phase(state, services)

    assert [f["path"] for f in state.coding_state["generated_files"]] == ["a.py"]
    assert state.errors == []


async def test_generated_content_that_is_not_a_string_reaches_the_review_prompt():
    from reasoner.application.flows.coding_phases import run_coding_generate_phase
    from reasoner.phases.coding import coding_review_prompt

    state = _state()
    state.coding_state["files_to_generate"] = [{"path": "a.py"}]
    reply = json.dumps({"content": {"main": "print(1)"}})

    await run_coding_generate_phase(state, _Services(lambda *_: reply))

    assert isinstance(state.coding_state["generated_files"][0]["content"], str)
    assert "print(1)" in coding_review_prompt(state)


async def test_coding_review_issues_given_as_strings_reach_the_test_and_assemble_prompts():
    from reasoner.application.flows.coding_phases import run_coding_review_phase
    from reasoner.phases.coding import coding_assemble_prompt, coding_tests_prompt

    state = _state()
    state.coding_state["generated_files"] = [{"path": "a.py", "content": "x = 1"}]
    reply = json.dumps({"critical_issues": ["SQL-INJECTION-IN-QUERY"], "high_issues": None})

    await run_coding_review_phase(state, _Services(lambda *_: reply))

    assert "SQL-INJECTION-IN-QUERY" in coding_tests_prompt(state)
    assert "SQL-INJECTION-IN-QUERY" in coding_assemble_prompt(state)


@pytest.mark.parametrize("probability", ["0.08", None, "high"])
def test_brainstorm_tail_rule_survives_loose_probabilities(probability):
    from reasoner.quality.criteria import _check_brainstorm_generate

    state = _state()
    state.brainstorming_state = {"raw_ideas": [{"idea": "x", "probability": probability}]}

    _check_brainstorm_generate(state)  # must not raise


# ── A4 (finding 19): a qualitative panel must not show "Median: None" ──────


def test_delphi_prompts_use_the_qualitative_stats_when_the_numeric_ones_are_null():
    from reasoner.phases.delphi import delphi_dissent_prompt, delphi_round2_prompt

    state = _state()
    state.delphi_state["round_1_estimates"] = [
        {"expert_id": "expert_1", "estimate_label": "a"},
        {"expert_id": "expert_2", "estimate_label": "b"},
    ]
    state.delphi_state["aggregated_stats"] = {
        "median": None, "central_theme": "THEME-X", "iqr": None, "spread": "SPREAD-Y",
    }
    prompt = delphi_round2_prompt(state, "expert_1")

    assert "THEME-X" in prompt
    assert "SPREAD-Y" in prompt
    assert "None" not in prompt

    state.delphi_state["consensus"] = {"median": None, "consensus_label": "CONSENSUS-Z"}
    assert "CONSENSUS-Z" in delphi_dissent_prompt(state, {"expert_id": "expert_1"})


# ── A5 (S9): a string "queries" must not become single-letter searches ─────


async def test_a_string_queries_reply_runs_one_search():
    from reasoner.application.flows import dialectical_phases

    client = MagicMock()
    client.search = AsyncMock(return_value=[])
    services = _Services(lambda *_: json.dumps({"queries": "tidal energy cost"}))

    with (
        patch.object(
            dialectical_phases, "get_search_client_for_method",
            AsyncMock(return_value=(client, None)),
        ),
        patch("reasoner.presets.get_preset_price_tier", return_value="budget"),
    ):
        await dialectical_phases.run_scientific_literature_search_phase(_state(), services)

    assert [c.args[0] for c in client.search.call_args_list] == ["tidal energy cost"]


# ── A6 (S10): Self-Refine keeps flaws given as plain strings ───────────────


async def test_self_refine_keeps_string_flaws():
    from reasoner.application.flows.self_refine import SelfRefineFlow

    reply = json.dumps({"score": 6, "flaws": ["Missing the cost comparison"]})
    flaws = (await SelfRefineFlow()._evaluate(_Services(lambda *_: reply), _state(), "ans", 1))[1]

    assert [f["flaw"] for f in flaws] == ["Missing the cost comparison"]


async def test_a_string_flaw_does_not_cap_a_high_self_score():
    from reasoner.application.flows.self_refine import SelfRefineFlow

    reply = json.dumps({"score": 9.6, "flaws": ["Could cite one more source"]})
    score = (await SelfRefineFlow()._evaluate(_Services(lambda *_: reply), _state(), "ans", 1))[0]

    assert score == 9.6


# ── A7 (S11): a null or missing rebuttal is no claim, not a crash ──────────


@pytest.mark.parametrize("entry", [{"side": "A", "rebuttal_content": None}, {"side": "A"}])
async def test_cross_examination_survives_a_blank_rebuttal(entry):
    from reasoner.application.flows.debate_phases import run_debate_cross_examine_phase

    state = _state()
    state.debate_rounds = [{"round": 2, "type": "rebuttal", "rebuttals": [entry]}]
    services = _Services(lambda *_: "{}")

    await run_debate_cross_examine_phase(state, services)

    assert services.calls == []

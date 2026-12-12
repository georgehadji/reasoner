"""Method-gap fixes for the Bayesian, Analogical, Socratic, Pre-Mortem and
Dialectical methods (audit of 2026-12-11).

Phase functions are driven with a scripted ``services`` object, so no model is
called.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

import reasoner.phases as phases
from reasoner.application.flows import dialectical_phases as dp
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
    return PipelineState(problem=kw.pop("problem", "Should we migrate to Postgres?"), **kw)


def _wrapped(text: str) -> str:
    return f"<<<EXTERNAL_CONTENT>>>\n{text}\n<<<END_EXTERNAL_CONTENT>>>"


# ── Bayesian ───────────────────────────────────────────────────────────


async def test_bayesian_posterior_tolerates_string_and_null_model_figures():
    """Item 1: "0.75" and null used to raise TypeError in the normalising sum."""
    state = _state()
    reply = json.dumps({"posteriors": [
        {"hypothesis_id": "H1", "posterior_probability": "0.6"},
        {"hypothesis_id": "H2", "posterior_probability": 0.4},
        {"hypothesis_id": "H3", "posterior_probability": None},
    ], "most_probable": "H1"})
    await dp.run_bayesian_posterior_phase(state, _Services(lambda *_: reply))
    by_id = {p["hypothesis_id"]: p for p in state.bayesian_state["posteriors"]}
    assert by_id["H1"]["posterior_probability"] == 0.6
    assert by_id["H3"]["posterior_probability"] is None
    assert {p["posterior_source"] for p in by_id.values()} == {"model"}


def _bayes_state() -> PipelineState:
    state = _state()
    state.bayesian_state["hypotheses_with_priors"] = [
        {"id": "H1", "statement": "a", "prior_probability": 0.6},
        {"id": "H2", "statement": "b", "prior_probability": "0.4"},
    ]
    state.bayesian_state["evidence_likelihoods"] = [
        {"observation": "o1", "hypothesis_id": "H1", "p_e_given_h": 0.9, "p_e_given_not_h": 0.3},
        {"observation": "o2", "hypothesis_id": "H1", "p_e_given_h": 0.5, "p_e_given_not_h": 0.5},
        {"observation": "o1", "hypothesis_id": "H2", "p_e_given_h": 0.3, "p_e_given_not_h": 0.9},
    ]
    return state


def _update(p: float, e_h: float, e_not_h: float) -> float:
    return e_h * p / (e_h * p + e_not_h * (1 - p))


async def test_bayesian_posterior_is_computed_in_code_not_taken_from_the_model():
    """Item 2: the code applies Bayes rule; the model's figure is kept beside it."""
    state = _bayes_state()
    model = json.dumps({"posteriors": [
        {"hypothesis_id": "H1", "posterior_probability": 0.1, "explanation": "x"},
        {"hypothesis_id": "H2", "posterior_probability": 0.9, "explanation": "y"},
    ], "most_probable": "H2"})
    services = _Services(lambda *_: model)
    await dp.run_bayesian_posterior_phase(state, services)

    h1 = _update(_update(0.6, 0.9, 0.3), 0.5, 0.5)
    h2 = _update(0.4, 0.3, 0.9)
    by_id = {p["hypothesis_id"]: p for p in state.bayesian_state["posteriors"]}
    assert by_id["H1"]["posterior_probability"] == pytest.approx(h1 / (h1 + h2), abs=1e-4)
    assert by_id["H2"]["posterior_probability"] == pytest.approx(h2 / (h1 + h2), abs=1e-4)
    assert by_id["H1"]["model_posterior_probability"] == 0.1
    assert by_id["H1"]["posterior_source"] == "computed"
    assert by_id["H1"]["explanation"] == "x"
    assert state.bayesian_state["most_probable"] == "H1"
    # The model was handed the computed numbers to interpret.
    prompt = services.calls[0][1]
    assert str(round(h1 / (h1 + h2), 4)) in prompt


async def test_bayesian_unusable_likelihoods_fall_back_to_the_model_figure():
    state = _bayes_state()
    state.bayesian_state["evidence_likelihoods"] = [
        {"observation": "o1", "hypothesis_id": "H1", "p_e_given_h": 0.9, "p_e_given_not_h": 0.3},
        {"observation": "o1", "hypothesis_id": "H2",
         "p_e_given_h": "high", "p_e_given_not_h": None},
    ]
    model = json.dumps({"posteriors": [
        {"hypothesis_id": "H1", "posterior_probability": 0.5},
        {"hypothesis_id": "H2", "posterior_probability": 0.2},
    ]})
    await dp.run_bayesian_posterior_phase(state, _Services(lambda *_: model))
    by_id = {p["hypothesis_id"]: p for p in state.bayesian_state["posteriors"]}
    assert by_id["H1"]["posterior_source"] == "computed"
    assert by_id["H2"]["posterior_source"] == "model"
    assert by_id["H2"]["posterior_note"] == "no usable likelihoods"
    h1 = _update(0.6, 0.9, 0.3)
    assert by_id["H1"]["posterior_probability"] == pytest.approx(h1 / (h1 + 0.2), abs=1e-4)
    assert by_id["H2"]["posterior_probability"] == pytest.approx(0.2 / (h1 + 0.2), abs=1e-4)


def test_bayesian_priors_prompt_carries_the_base_rate_sources():
    """Item 3: the prior-search results reach the priors prompt, wrapped."""
    state = _state()
    state.web_discovery_results = [
        {"title": "Registry base rate", "snippet": "3% per year", "url": "u"},
    ]
    prompt = phases.bayesian_prior_prompt(state)
    assert "Registry base rate: 3% per year" in prompt
    assert _wrapped("  - Registry base rate: 3% per year") in prompt


# ── Analogical ─────────────────────────────────────────────────────────


def test_analogical_domain_search_prompt_carries_the_web_results():
    state = _state()
    state.web_discovery_results = [
        {"title": "Ant colony routing", "snippet": "pheromones", "url": "u"},
    ]
    prompt = phases.analogical_domain_search_prompt(state)
    assert _wrapped("  - Ant colony routing: pheromones") in prompt


@pytest.mark.parametrize("scores, expected", [
    (["low", "high", "high"], "B"),
    ([0.2, "0.9", 0.9], "B"),
    (["medium", "medium", "low"], "A"),
])
def test_analogical_mapping_and_transfer_use_the_most_relevant_domain(scores, expected):
    state = _state()
    state.analogical_state["source_domains"] = [
        {"domain": name, "key_mechanism": f"mech-{name}", "relevance_score": s}
        for name, s in zip("ABC", scores, strict=True)
    ]
    mapping = phases.analogical_mapping_prompt(state)
    transfer = phases.analogical_transfer_prompt(state)
    assert f'"domain": "{expected}"' in mapping
    assert f"mech-{expected}" in transfer
    for other in set("ABC") - {expected}:
        assert f"mech-{other}" not in transfer


# ── Socratic ───────────────────────────────────────────────────────────


def _socratic_reply(follow_up_answers: list[str]):
    """Questioner keeps finding aporia while *follow_up_answers* last, then stops."""
    pending = list(follow_up_answers)

    def reply(role, prompt):
        if role == "destructive":
            if pending:
                return json.dumps({"aporia_remaining": True,
                                   "questions": [{"id": "Q1", "text": f"why {pending[0]}?"}]})
            return json.dumps({"aporia_remaining": False, "questions": []})
        if "Dialogue so far" in prompt:
            return json.dumps({"answers": [{"question_id": "?", "answer": pending.pop(0)}]})
        first = {"question_id": "Q1", "answer": "first", "contradiction_found": "c"}
        return json.dumps({"answers": [first]})

    return reply


async def test_socratic_cross_examines_the_answers_until_no_aporia():
    state = _state()
    state.socratic_state["questions"] = [{"id": "Q1", "text": "q", "target_assumption": "t"}]
    services = _Services(_socratic_reply(["second"]))
    await dp.run_socratic_answer_phase(state, services)

    ss = state.socratic_state
    roles = [role for role, _ in services.calls]
    assert roles == ["constructive", "destructive", "constructive", "destructive"]
    assert [q["id"] for q in ss["questions"]] == ["Q1", "R2-Q1"]
    assert [a["answer"] for a in ss["answers"]] == ["first", "second"]
    assert ss["answers"][1]["round"] == 2
    assert ss["rounds_completed"] == 2
    assert ss["elenchus_stop_reason"] == "no_further_aporia"
    # The follow-up question probed the first answer, which the questioner saw.
    assert '"answer": "first"' in services.calls[1][1]


async def test_socratic_elenchus_is_bounded_and_a_rerun_starts_from_phase_two():
    state = _state()
    state.socratic_state["questions"] = [{"id": "Q1", "text": "q"}]
    services = _Services(_socratic_reply(["a2", "a3", "a4", "a5"]))
    await dp.run_socratic_answer_phase(state, services)
    ss = state.socratic_state
    assert ss["rounds_completed"] == 1 + dp.SOCRATIC_MAX_FOLLOWUP_ROUNDS
    assert ss["elenchus_stop_reason"] == "max_rounds"
    assert len(services.calls) == 1 + 2 * dp.SOCRATIC_MAX_FOLLOWUP_ROUNDS

    await dp.run_socratic_answer_phase(state, _Services(_socratic_reply([])))
    assert [q["id"] for q in ss["questions"]] == ["Q1"]
    assert [a["answer"] for a in ss["answers"]] == ["first"]


async def test_socratic_stops_before_a_round_that_would_not_fit(monkeypatch):
    """The phase timeout cancels the whole phase and left the stop reason at
    "max_rounds"; the elenchus now stops before a round it cannot finish."""
    now = [0.0]
    monkeypatch.setattr(dp, "_clock", lambda: now[0])

    class _Slow(_Services):
        async def call_llm(self, **kwargs):
            now[0] += 50.0  # every call takes 50s; a round is two
            return await super().call_llm(**kwargs)

    state = _state()
    state.socratic_state["questions"] = [{"id": "Q1", "text": "q"}]
    await dp.run_socratic_answer_phase(state, _Slow(_socratic_reply(["a2", "a3", "a4"])))

    ss = state.socratic_state
    # Budget 180s x 0.9 = 162s. Round 2 fits (50 + 100), round 3 does not.
    assert ss["rounds_completed"] == 2
    assert ss["elenchus_stop_reason"] == "time_budget"


async def test_socratic_cancelled_mid_round_is_not_reported_as_max_rounds():
    """The phase timeout cancels the phase inside a round; the stop reason must
    not claim every round ran."""
    import asyncio

    class _Cancelled(_Services):
        async def call_llm(self, *, role, **kwargs):
            if role == "destructive":
                raise asyncio.CancelledError
            return await super().call_llm(role=role, **kwargs)

    state = _state()
    state.socratic_state["questions"] = [{"id": "Q1", "text": "q"}]
    with pytest.raises(asyncio.CancelledError):
        await dp.run_socratic_answer_phase(state, _Cancelled(_socratic_reply(["a2"])))
    assert state.socratic_state["elenchus_stop_reason"] == "interrupted"


async def test_socratic_failed_follow_up_keeps_the_first_answers():
    state = _state()
    state.socratic_state["questions"] = [{"id": "Q1", "text": "q"}]

    def reply(role, prompt):
        if role == "destructive":
            return RuntimeError("questioner down")
        return json.dumps({"answers": [{"question_id": "Q1", "answer": "first"}]})

    await dp.run_socratic_answer_phase(state, _Services(reply))
    assert [a["answer"] for a in state.socratic_state["answers"]] == ["first"]
    assert state.socratic_state["elenchus_stop_reason"] == "error"
    assert any(d.startswith("socratic.elenchus_round") for d in state.degradations)


def test_socratic_phase_three_serializer_shows_the_follow_up_questions():
    from reasoner.application.services.serializers import _ser_3

    state = _state()
    state.socratic_state.update({
        "questions": [{"id": "Q1"}, {"id": "R2-Q1", "round": 2}],
        "answers": [{"question_id": "Q1"}, {"question_id": "R2-Q1", "round": 2}],
    })
    out = _ser_3(state)["socratic_state"]
    assert [q["id"] for q in out["questions"]] == ["R2-Q1"]
    assert len(out["answers"]) == 2


# ── Pre-Mortem ─────────────────────────────────────────────────────────


async def test_pre_mortem_search_failure_is_recorded_under_its_own_site():
    state = _state()
    client = AsyncMock()
    client.search.side_effect = RuntimeError("search down")
    plan = json.dumps({"queries": ["q1"]})
    with patch.object(dp, "get_search_client_for_method", AsyncMock(return_value=(client, None))), \
            patch("reasoner.presets.get_preset_price_tier", return_value="budget"):
        await dp.run_pre_mortem_case_study_phase(state, _Services(lambda *_: plan))
    assert any(d.startswith("pre_mortem.case_study_search") for d in state.degradations)
    assert not any(d.startswith("dialectical.") for d in state.degradations)


# ── Dialectical ────────────────────────────────────────────────────────


def test_dialectical_thesis_and_antithesis_are_wrapped_in_later_prompts():
    state = _state()
    state.dialectical_state.update({"thesis": "THESIS TEXT", "antithesis": "ANTI TEXT"})
    assert _wrapped("THESIS TEXT") in phases.dialectical_antithesis_prompt(state)
    later = (phases.dialectical_contradictions_prompt, phases.dialectical_aufhebung_prompt)
    for prompt in (build(state) for build in later):
        assert _wrapped("THESIS TEXT") in prompt
        assert _wrapped("ANTI TEXT") in prompt


# ── PR 324 review: percentages and a single hypothesis ──────────────────


def test_bayesian_percentage_priors_are_not_clamped_to_certainty():
    out = dp._bayes_posteriors(
        [{"id": "H1", "prior_probability": 40}, {"id": "H2", "prior_probability": 60}],
        [{"hypothesis_id": h, "p_e_given_h": 0.5, "p_e_given_not_h": 0.5} for h in ("H1", "H2")],
    )
    assert [e["posterior"] for e in out] == [None, None]
    assert all("prior" in e["note"] for e in out)


def test_bayesian_single_hypothesis_keeps_its_updated_posterior():
    out = dp._bayes_posteriors(
        [{"id": "H1", "prior_probability": 0.3}],
        [{"hypothesis_id": "H1", "p_e_given_h": 0.1, "p_e_given_not_h": 0.9}],
    )
    expected = 0.1 * 0.3 / (0.1 * 0.3 + 0.9 * 0.7)
    assert out[0]["posterior"] == pytest.approx(expected)

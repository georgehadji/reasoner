"""Method audit 3: Delphi, Jury, Scientific, Bayesian and Analogical fixes.

Phase functions run against a scripted ``services`` object; no model is called.
"""

from __future__ import annotations

import json

import pytest

from reasoner.application.flows import delphi_phases, jury_phases
from reasoner.application.flows import dialectical_phases as dp
from reasoner.domain.core_types import CriticDimensionScore, CriticScore
from reasoner.domain.pipeline_state import PipelineState


class _Services:
    """call_llm answers from *replies* in order (or one reply for every call)."""

    def __init__(self, *replies: str):
        self._replies = list(replies)
        self.calls: list[tuple[str, str]] = []
        self.router = None

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        reply = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        return reply, {"model": "fake"}

    def log(self, *args, **kwargs):
        pass


def _state() -> PipelineState:
    return PipelineState(problem="How many users will we have next year?")


# ── 1. Delphi quartiles see a low outlier ──────────────────────────────


async def test_delphi_iqr_includes_a_low_outlier():
    state = _state()
    state.delphi_state["round_1_estimates"] = [
        {"expert_id": f"expert_{i + 1}", "estimate_value": v}
        for i, v in enumerate([10, 50, 51, 52])
    ]
    await delphi_phases.run_delphi_aggregation_phase(state, _Services("{}"))
    assert state.delphi_state["aggregated_stats"]["iqr"] == pytest.approx(11.25)

    state.delphi_state["round_2_estimates"] = [
        {"expert_id": f"expert_{i + 1}", "revised_estimate": v}
        for i, v in enumerate([10, 50, 51, 52])
    ]
    await delphi_phases.run_delphi_convergence_phase(state, _Services("{}"))
    # The old index picks gave IQR 2 -> converged, skipping round 3 and dissent.
    assert state.delphi_state["converged"] is False


# ── 2. Delphi serializers read the keys the phases write ───────────────


def test_delphi_serializers_use_the_phase_keys():
    from reasoner.application.services.serializers import _ser_2, _ser_3, _ser_4
    from reasoner.application.services.serializers_synthesis import _ser_5

    state = _state()
    d = state.delphi_state
    d["round_1_estimates"] = [{"expert_id": "expert_1", "estimate_value": 5}]
    assert _ser_2(state)["delphi_state"] == {"round_1_estimates": d["round_1_estimates"]}
    d["aggregated_stats"] = {"median": 5}
    assert _ser_3(state)["delphi_state"] == {"aggregated_stats": {"median": 5}}
    d["round_2_estimates"] = [{"expert_id": "expert_1", "revised_estimate": 6}]
    assert _ser_4(state)["delphi_state"] == {"round_2_estimates": d["round_2_estimates"]}
    d["consensus"] = {"median": 6}
    d["converged"] = False
    d["round_3_estimates"] = [{"expert_id": "expert_1", "revised_estimate": 7}]
    d["dissent"] = {"minority_report": "too low"}
    assert _ser_5(state)["delphi_state"] == {
        "consensus": {"median": 6},
        "converged": False,
        "round_3_estimates": d["round_3_estimates"],
        "dissent": {"minority_report": "too low"},
    }


# ── 3. Jury reliability read from {"score": x} ─────────────────────────


def _critic(cid: str, scores: dict[str, float]) -> CriticScore:
    return CriticScore(
        critic_id=cid, critic_model="fake", ranking=[], dissenting_note="",
        candidate_scores={g: CriticDimensionScore(s, s, s, s) for g, s in scores.items()},
    )


async def test_jury_ranking_weights_reliability_given_as_an_object():
    from reasoner.phases.jury import jury_meta_eval_prompt

    state = _state()
    state.critic_scores = [
        _critic("critic_1", {"g1": 10, "g2": 0}),
        _critic("critic_2", {"g1": 0, "g2": 10}),
    ]
    state.meta_evaluation = type("ME", (), {"critic_reliability": {
        "critic_1": {"score": 1.0}, "critic_2": {"score": 9.0},
    }})()
    await jury_phases.run_jury_weighted_ranking_phase(state, _Services("{}"))
    # Unweighted it is a 5/5 tie that keeps g1 first.
    assert state.jury_weighted_ranking == ["g2", "g1"]
    assert '"critic_reliability": {"critic_1": <0-10 number>' in jury_meta_eval_prompt(state)


# ── 4. Jury: unrequested fields are None, refuted claims stay visible ──


async def test_jury_missing_fields_are_none_and_refuted_is_kept():
    from reasoner.application.services.renderers._render_jury import _render_jury
    from reasoner.phases.jury import jury_meta_eval_prompt, jury_verifier_prompt

    state = _state()
    services = _Services(
        json.dumps({"verifications": [
            {"claim": "C1", "verdict": "REFUTED", "evidence": "contradicted"},
        ]}),
        json.dumps({"critic_reliability": {}, "meta_insight": ""}),
    )
    await jury_phases.run_jury_verify_and_meta_eval_phase(state, services)
    vr = state.verification_results[0]
    assert vr.confidence is None
    assert vr.evidence.startswith("[REFUTED]")
    assert state.meta_evaluation.agreement_rate is None
    _render_jury(state)  # None must not crash the CLI

    for field in ("REFUTED", '"confidence"', '"source_generator"'):
        assert field in jury_verifier_prompt(state)
    fields = ("agreement_rate", "most_reliable_critic", "least_reliable_critic", "bias_analysis")
    for field in fields:
        assert field in jury_meta_eval_prompt(state)


# ── 5. Scientific: a support share, not a posterior ────────────────────


async def test_scientific_support_score_counts_weakened_as_half():
    state = _state()
    state.scientific_state["hypotheses"] = [{"id": "H1"}]
    reply = json.dumps({"test_results": [
        {"hypothesis_id": "H1", "result": "SUPPORTED"},
        {"hypothesis_id": "H1", "result": "WEAKENED"},
    ]})
    await dp.run_scientific_test_phase(state, _Services(reply))
    hyp = state.scientific_state["hypotheses"][0]
    assert hyp["support_score"] == 0.75
    assert "posterior_probability" not in hyp


# ── 6. Bayesian keeps computed posteriors when the reply is unreadable ─


async def test_bayesian_posteriors_survive_an_unparsable_explanation():
    state = _state()
    state.bayesian_state["hypotheses_with_priors"] = [
        {"id": "H1", "prior_probability": 0.6},
        {"id": "H2", "prior_probability": 0.4},
    ]
    state.bayesian_state["evidence_likelihoods"] = [
        {"hypothesis_id": "H1", "p_e_given_h": 0.9, "p_e_given_not_h": 0.3},
        {"hypothesis_id": "H2", "p_e_given_h": 0.3, "p_e_given_not_h": 0.9},
    ]
    await dp.run_bayesian_posterior_phase(state, _Services("no json here"))
    posteriors = state.bayesian_state["posteriors"]
    assert {p["posterior_source"] for p in posteriors} == {"computed"}
    assert state.bayesian_state["most_probable"] == "H1"
    assert any(d.startswith("bayesian.posterior_explanation") for d in state.degradations)


# ── 7. Analogical says when there is no analogy ────────────────────────


async def test_analogical_records_a_missing_analogy():
    state = _state()
    await dp.run_analogical_domain_search_phase(state, _Services("no json here"))
    assert any(d.startswith("analogical.domain_search") for d in state.degradations)

    services = _Services("{}")
    await dp.run_analogical_mapping_phase(state, services)
    await dp.run_analogical_transfer_phase(state, services)
    assert services.calls == []
    assert any(d.startswith("analogical.no_source_domain") for d in state.degradations)
    assert not any("no source domain" in e for e in state.errors)

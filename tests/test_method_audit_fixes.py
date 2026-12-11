"""Fixes from the 2026-12-11 audit of what each reasoning method does.

Each test fails on the code before the fix. No model is called.
"""

from __future__ import annotations

import json

import pytest

from reasoner.domain.pipeline_state import PipelineState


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


_SOURCE = {"url": "https://example.org/ledger-study", "title": "Ledger study", "snippet": "s"}


def test_writing_prompts_see_the_sources_retrieval_found():
    """Retrieval stores sources in writing_state; the prompts read only web_discovery_results."""
    from reasoner.phases import writing

    state = PipelineState(problem="Write about ledgers")
    state.writing_state["retrieved_sources"] = [_SOURCE]
    state.writing_state["article"] = "Draft text."
    for build in (
        writing.writing_outline_prompt,
        writing.writing_draft_prompt,
        writing.writing_factcheck_prompt,
        writing.writing_assemble_prompt,
    ):
        assert _SOURCE["url"] in build(state), build.__name__


def test_writing_prompts_still_use_user_supplied_context():
    from reasoner.phases import writing

    state = PipelineState(problem="Write about ledgers")
    state.web_discovery_results = [_SOURCE]
    assert _SOURCE["url"] in writing.writing_outline_prompt(state)


def test_synthesis_keeps_citations_of_retrieved_writing_sources():
    """Writing/Article citations were all replaced with '[citation removed]'."""
    from reasoner.application.flows.synthesis_phase import _allowed_citation_urls

    state = PipelineState(problem="Write about ledgers")
    state.writing_state["retrieved_sources"] = [_SOURCE, "not-a-dict"]
    assert "https://example.org/ledger-study" in _allowed_citation_urls(state)


def test_scientific_flow_has_no_stress_test_it_cannot_run():
    """The stress test needs multi-perspective top_candidates, which Scientific never sets."""
    from reasoner.application.flows.dialectical import ScientificFlow

    names = [s.name for s in ScientificFlow().get_phases(PipelineState(problem="q"))]
    assert "Stress Testing" not in names
    assert names[-1] == "Synthesis"


@pytest.mark.asyncio
async def test_tot_ranks_by_score_and_backtracks_from_a_weak_level():
    """ToT followed the model's pick down one path and never backtracked."""
    from reasoner.application.flows import cognitive_phases as tot

    state = PipelineState(problem="Pick a database for the ledger")
    state.tot_state["decision_points"] = [{"id": "dp1"}, {"id": "dp2"}]
    state.tot_state["current_path"] = []
    replies = iter([
        # dp1: "a" scores best, but the model names "b" as best_candidate
        {"evaluations": [{"candidate": "a", "score": 8}, {"candidate": "b", "score": 6}],
         "best_candidate": "b"},
        # dp2 after "a": every option is weak, so go back and try "b"
        {"evaluations": [{"candidate": "a-1", "score": 2}], "best_candidate": "a-1"},
        # dp2 after "b": good
        {"evaluations": [{"candidate": "b-1", "score": 9}], "best_candidate": "b-1"},
    ])

    def reply(role, prompt):
        if role == "tot_generate":
            return json.dumps({"candidates": ["c1", "c2"]})
        return json.dumps(next(replies))

    services = _Services(reply)
    await tot.run_tot_generate_phase(state, services)
    await tot.run_tot_evaluate_phase(state, services)

    assert state.tot_state["current_path"] == ["b", "b-1"]
    assert state.tot_state["backtracks"] == [
        {"level": 0, "abandoned": ["a", "a-1"], "score": 2.0}
    ]
    assert [r for r, _ in services.calls].count("tot_evaluate") == 3


@pytest.mark.asyncio
async def test_tot_backtracks_are_bounded():
    from reasoner.application.flows import cognitive_phases as tot
    from reasoner.core.constants_limits import MAX_TOT_BACKTRACKS

    state = PipelineState(problem="q")
    state.tot_state["decision_points"] = [{"id": "dp1"}, {"id": "dp2"}]
    state.tot_state["current_path"] = []
    first = {"evaluations": [{"candidate": f"o{i}", "score": 9 - i} for i in range(6)]}
    weak = {"evaluations": [{"candidate": "w", "score": 1}]}
    n = {"eval": 0}

    def reply(role, prompt):
        if role == "tot_generate":
            return json.dumps({"candidates": ["c"]})
        n["eval"] += 1
        return json.dumps(first if n["eval"] == 1 else weak)

    state.tot_state["current_candidates"] = ["c"]
    await tot.run_tot_evaluate_phase(state, _Services(reply))

    assert len(state.tot_state["backtracks"]) == MAX_TOT_BACKTRACKS
    assert len(state.tot_state["current_path"]) == 2

"""A failed phase is neither hidden nor overstated (methods and presets check, 2027-01-01).

Every preset was run on fake models with each phase broken in turn. Four faults
gave the user the wrong picture:

* a failed optional phase was reported as fatal, so the browser and the SDK
  dropped an answer that was still on its way;
* brainstorming ended as done with no answer when clustering kept nothing;
* a synthesis reply with only null fields was shown as raw JSON;
* a failed evidence search was logged only, so an answer from memory looked
  like one that had been grounded in web sources.
"""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

from reasoner.application.flows.base import PhaseStep
from reasoner.application.flows.brainstorming_phases import (
    run_brainstorm_cluster_phase,
    run_brainstorm_synthesis_phase,
)
from reasoner.application.flows.runner import WorkflowRunner
from reasoner.application.flows.synthesis_phase import finalize_solution
from reasoner.core.exceptions import EmptyReplyError, PhaseError
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases.coding import coding_generate_prompt, coding_review_prompt


class _Services:
    """Answers every model call with ``reply``, or raises it."""

    router = None

    def __init__(self, reply=""):
        self.reply = reply

    def log(self, *args, **kwargs):
        pass

    async def call_llm(self, **kwargs):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply, {}


@pytest.mark.asyncio
@pytest.mark.parametrize("critical", [False, True])
async def test_only_a_critical_phase_failure_is_fatal(critical):
    seen: list[bool] = []

    class _Observer:
        async def on_phase_start(self, *args):
            pass

        async def on_phase_error(self, step, state, exc, message, fatal):
            seen.append(fatal)

    async def _fail(state, services):
        raise PhaseError("bad reply", phase=3, phase_name="Backtrack")  # not retryable

    runner = WorkflowRunner(_Services(), monitor=SimpleNamespace(), observer=_Observer())
    step = PhaseStep(3, "Backtrack", _fail, lambda state: {}, critical=critical)
    goes_on = await runner.run_phase(step, PipelineState(problem="p"))

    assert seen == [critical]
    assert goes_on is not critical


@pytest.mark.asyncio
@pytest.mark.parametrize("clusters", [
    None,
    [],
    [{"theme": "t", "ideas": None}],
    [{"theme": "t", "ideas": [{"title": "a", "keep": False}]}],
])
async def test_brainstorming_goes_on_with_raw_ideas_when_clustering_keeps_none(clusters):
    state = PipelineState(problem="p")
    state.brainstorming_state["raw_ideas"] = [{"title": "a"}, {"title": "b"}]

    await run_brainstorm_cluster_phase(state, _Services(json.dumps({"clusters": clusters})))

    assert [i["title"] for i in state.brainstorming_state["top_ideas"]] == ["a", "b"]
    assert any(d.startswith("brainstorming.cluster") for d in state.degradations)


@pytest.mark.asyncio
@pytest.mark.parametrize("top_ideas, reply", [([], "unused"), ([{"title": "a"}], "  ")])
async def test_brainstorming_without_an_answer_is_an_error(top_ideas, reply):
    state = PipelineState(problem="p")
    state.brainstorming_state["top_ideas"] = top_ideas

    with pytest.raises(PhaseError):
        await run_brainstorm_synthesis_phase(state, _Services(reply))


@pytest.mark.parametrize("fence", ["{}", "```json\n{}\n```"])
def test_a_reply_with_only_null_fields_is_not_an_answer(fence):
    raw = fence.replace("{}", json.dumps({"core_solution": None, "critical_insights": None}))

    with pytest.raises(EmptyReplyError):
        finalize_solution(raw, PipelineState(problem="p"), _Services())


@pytest.mark.asyncio
@pytest.mark.parametrize("module, phase", [
    ("analogical", "dialectical_phases.run_analogical_web_search_phase"),
    ("article", "article_phases.run_article_retrieve_sources_phase"),
    ("bayesian", "dialectical_phases.run_bayesian_prior_search_phase"),
    ("brainstorming", "brainstorming.run_brainstorm_prior_art_search_phase"),
    ("coding", "coding_phases.run_coding_library_search_phase"),
    ("debate", "debate.run_debate_evidence_search_phase"),
    ("jury", "jury.run_jury_evidence_search_phase"),
    ("multi_perspective", "perspective_phases.run_multi_perspective_research_phase"),
    ("pre_mortem", "dialectical_phases.run_pre_mortem_case_study_phase"),
    ("scientific", "dialectical_phases.run_scientific_literature_search_phase"),
    ("writing", "writing_phases.run_writing_source_retrieval_phase"),
])
async def test_a_failed_evidence_search_is_reported(module, phase):
    file, name = phase.split(".")
    fn = getattr(importlib.import_module(f"reasoner.application.flows.{file}"), name)
    state = PipelineState(problem="p")

    await fn(state, _Services(RuntimeError("planner down")))

    assert any(d.startswith(f"{module}.") for d in state.degradations)


def test_the_specs_security_notes_reach_generation_and_review():
    state = PipelineState(problem="p")
    state.coding_state["spec"] = {"security_notes": ["escape the filename", None]}

    assert "escape the filename" in coding_generate_prompt(state, {"path": "a.py"})
    assert "escape the filename" in coding_review_prompt(state)

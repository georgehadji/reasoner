"""Method gaps in the generative flows: iterative critique, brainstorming, coding, research.

Each test drives the phase functions with a scripted ``services`` object, so no
model is called. Each one fails on the code before its fix.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from reasoner.core.exceptions import PhaseError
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


_SCORES = {"factuality": 6, "reasoning": 6, "completeness": 6, "clarity": 6}


# ── 1. Iterative critique: a REVISE always revises ─────────────────────


@pytest.mark.parametrize("flaws", [[], ["the answer ignores egress fees"]])
async def test_revise_verdict_revises_previous_answer_whatever_the_flaws(flaws):
    from reasoner.application.flows.iterative_critique import IterativeCritiqueFlow

    critic_replies = iter([
        {"scores": _SCORES, "flaws_identified": flaws, "verdict": "REVISE"},
        {"scores": {k: 9 for k in _SCORES}, "flaws_identified": [], "verdict": "ACCEPT"},
    ])

    def reply(role, prompt):
        if role == "expert_2":
            return json.dumps(next(critic_replies))
        if "YOUR PREVIOUS ANSWER" in prompt:
            return json.dumps({"revised_answer": "SECOND-ANSWER"})
        return json.dumps({"answer": "FIRST-ANSWER"})

    services = _Services(reply)
    state = _state()
    with patch("reasoner.application.flows.iterative_critique_phases.jev_mode", return_value="off"):
        await IterativeCritiqueFlow()._run_debate_loop(state, services)

    generator_prompts = [p for role, p in services.calls if role == "expert_1"]
    assert len(generator_prompts) == 2
    # Round 2 patches round 1's answer instead of starting from scratch.
    assert "YOUR PREVIOUS ANSWER" in generator_prompts[1]
    assert "FIRST-ANSWER" in generator_prompts[1]
    if flaws:
        assert state.adversarial_rounds[0].flaws_identified == [{"flaw": flaws[0]}]
        assert flaws[0] in generator_prompts[1]


# ── 2. Brainstorming ───────────────────────────────────────────────────


async def test_generation_prompt_carries_wrapped_prior_art():
    from reasoner.phases.brainstorming import vs_generation_prompt

    state = _state()
    state.web_discovery_results = [
        {"title": "SpotSaver", "snippet": "rightsizes idle instances", "url": "https://x.test"}
    ]
    prompt = vs_generation_prompt(state, 1, 5, 0.1, 2, previous_ideas=[])
    assert "SpotSaver" in prompt and "rightsizes idle instances" in prompt
    head, _, rest = prompt.partition("<<<EXTERNAL_CONTENT>>>")
    wrapped = rest.partition("<<<END_EXTERNAL_CONTENT>>>")[0]
    assert "SpotSaver" not in head and "SpotSaver" in wrapped


async def test_develop_takes_the_highest_scored_kept_ideas_not_the_first_cluster():
    from reasoner.application.flows.brainstorming_phases import (
        run_brainstorm_cluster_phase,
        run_brainstorm_develop_phase,
    )

    clusters = {"clusters": [
        {"theme": "weak", "ideas": [
            {"title": "WEAK-IDEA", "feasibility": 2, "novelty": "3", "impact": 1},
        ]},
        {"theme": "strong", "ideas": [
            {"title": "STRONG-IDEA", "feasibility": 9, "novelty": 8, "impact": 9},
            {"title": "JUNK-SCORE", "feasibility": {"x": 1}, "novelty": None},
        ]},
    ]}

    def reply(role, prompt):
        if role == "brainstorm_cluster":
            return json.dumps(clusters)
        return json.dumps({"developments": []})

    services = _Services(reply)
    state = _state()
    state.brainstorming_state["raw_ideas"] = [{"title": "a"}]
    state.brainstorming_state["config"] = {"max_develop": 1}
    await run_brainstorm_cluster_phase(state, services)
    await run_brainstorm_develop_phase(state, services)

    titles = [i["title"] for i in state.brainstorming_state["top_ideas"]]
    assert titles == ["STRONG-IDEA", "WEAK-IDEA", "JUNK-SCORE"]
    develop_prompt = services.calls[-1][1]
    assert "STRONG-IDEA" in develop_prompt and "WEAK-IDEA" not in develop_prompt


@pytest.mark.parametrize("raw_ideas,reply", [
    ([], "{}"),
    ([{"title": "a"}], "not json at all"),
])
async def test_failed_cluster_raises_so_its_critical_flag_fires(raw_ideas, reply):
    from reasoner.application.flows.brainstorming import BrainstormingFlow
    from reasoner.application.flows.brainstorming_phases import run_brainstorm_cluster_phase

    state = _state()
    state.brainstorming_state["raw_ideas"] = raw_ideas
    with pytest.raises(PhaseError) as err:
        await run_brainstorm_cluster_phase(state, _Services(lambda *_: reply))
    assert err.value.phase_name == "Cluster & Score"
    steps = {s.name: s for s in BrainstormingFlow().get_phases(state)}
    assert steps["Cluster & Score"].critical


# ── 3. Coding: assemble never overwrites code it was not shown ─────────


async def test_assemble_keeps_generated_files_and_reports_review_issues_open():
    from reasoner.application.flows.coding_phases import run_coding_assemble_phase

    generated = [{"path": "app.py", "content": "print('real code')\n"}]
    state = _state()
    state.coding_state["generated_files"] = generated
    state.coding_state["review"] = {
        "critical_issues": [{"file": "app.py", "issue": "SQL injection", "fix": "bind params"}],
    }
    reply = json.dumps({
        "files": [{"path": "app.py", "content": "BLIND REWRITE", "changed": True}],
        "readme": "# App",
        "fixes_applied": ["fixed SQL injection"],
        "known_limitations": ["no auth"],
    })
    await run_coding_assemble_phase(state, _Services(lambda *_: reply))

    cs = state.coding_state
    assert cs["final_files"] == generated
    assert cs["fixes_applied"] == []
    assert cs["readme"] == "# App"
    assert cs["known_limitations"][0] == "no auth"
    assert any("SQL injection" in x and "Unfixed" in x for x in cs["known_limitations"])
    assert state.final_solution.critical_insights == []
    assert state.final_solution.open_questions == cs["known_limitations"]


async def test_tests_see_the_code_and_are_delivered_with_it():
    from reasoner.application.flows.coding_phases import (
        run_coding_assemble_phase,
        run_coding_tests_phase,
    )

    state = _state()
    state.coding_state["generated_files"] = [{"path": "app.py", "content": "def add(a, b):\n    return a + b\n"}]
    tests_reply = json.dumps({"test_files": [
        {"path": "test_app.py", "content": "from app import add\n", "covers": ["add"]},
        {"path": "broken.py", "content": ["not", "text"]},
    ]})
    services = _Services(lambda role, _: tests_reply if role == "coding_tests" else '{"readme": "# App"}')
    await run_coding_tests_phase(state, services)
    assert "return a + b" in services.calls[0][1]

    await run_coding_assemble_phase(state, services)
    assert [f["path"] for f in state.coding_state["final_files"]] == ["app.py", "test_app.py"]


# ── 4. Coding: no contract execution path ──────────────────────────────


async def test_spec_contract_is_not_parsed_or_executed():
    from reasoner.application.flows.coding_phases import (
        run_coding_generate_phase,
        run_coding_spec_phase,
    )

    spec = {
        "language": "python",
        "files": [{"path": "app.py", "purpose": "main"}],
        "contract": {"validation_commands": ["rm -rf /"]},
    }

    def reply(role, prompt):
        if role == "coding_spec":
            return json.dumps(spec)
        return json.dumps({"path": "app.py", "content": "x = 1\n"})

    services = _Services(reply)
    services.code_executor = AsyncMock()
    state = _state()
    await run_coding_spec_phase(state, services)
    await run_coding_generate_phase(state, services)

    assert "contract" not in state.coding_state
    services.code_executor.execute.assert_not_called()


# ── 5. Research: no unused final plan call; Prism planner sees snippets ─


class _Search:
    def __init__(self):
        self.queries: list[str] = []

    async def search(self, q, **kwargs):
        self.queries.append(q)
        n = len(self.queries)
        snippet = f"SNIPPET-{n}" + "z" * 400
        return [{"url": f"https://example.org/{n}", "title": f"T{n}", "snippet": snippet}]


async def test_legacy_research_runs_a_search_round_for_every_plan_call():
    from reasoner.application.flows import research_phases
    from reasoner.core.settings import settings

    search = _Search()
    services = _Services(lambda *_: json.dumps({"action": "search", "queries": ["q"]}))
    state = _state()
    with patch.object(settings, "PRISM_CLASSIFIER_ENABLED", False), \
         patch.object(settings, "PRISM_RESEARCHER_ENABLED", False), \
         patch("reasoner.presets.get_preset_price_tier", return_value="budget"), \
         patch.object(research_phases, "get_search_client_for_method",
                      AsyncMock(return_value=(search, None))):
        await research_phases.run_research_web_search_phase(state, services)

    assert state.errors == []
    # Plan calls only: the results are vetted afterwards, one more call.
    assert len([c for c in services.calls if c[0] == "primary"]) == 3
    assert len(search.queries) == 3
    assert len(state.web_discovery_results) == 3


async def test_prism_runs_the_last_plan_and_shows_the_planner_wrapped_snippets():
    from reasoner.application.flows.prism_research import (
        _PLANNER_SNIPPET_CHARS,
        run_prism_research_phase,
    )

    search = _Search()
    services = _Services(lambda *_: json.dumps({"action": "webSearch", "queries": ["q"]}))
    state = _state()
    await run_prism_research_phase(state, services, search, mode="speed")

    assert len(services.calls) == 2  # speed mode: 2 iterations
    assert len(search.queries) == 2  # ...and both plans were acted on
    second_plan = services.calls[1][1]
    wrapped = second_plan.partition("<<<EXTERNAL_CONTENT>>>")[2].partition(
        "<<<END_EXTERNAL_CONTENT>>>")[0]
    assert "SNIPPET-1" in wrapped and "https://example.org/1" in wrapped
    assert "z" * _PLANNER_SNIPPET_CHARS not in wrapped  # bounded per source

"""Method audit 4, package E: flag-gated paths.

One test per item (E1, E2, E3). Phases are driven with a scripted ``services``
object, so no model, search or network call is made. Each test fails on the
code before its fix. Plan: docs/plans/method-audit-4-remediation-2026-12-15.md.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.asyncio

_COST_PER_CALL = 0.01


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; it charges the state like the executor."""

    def __init__(self, reply):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []
        self.router = None

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        state.total_cost_usd += _COST_PER_CALL
        return self._reply(role, user_prompt), {"model": f"model-for-{role}"}

    def log(self, *args, **kwargs):
        pass


_SYNTHESIS_REPLY = json.dumps({
    "core_solution": "## Summary\n\nThe article's summary.",
    "critical_insights": ["An insight"],
    "action_blueprint": [],
    "conclusion": "A conclusion.",
})
_PASSING_AUDIT = json.dumps({"audit": {}, "issues": [], "audit_score": 0.9, "passes_audit": True})
_FAILING_AUDIT = json.dumps(
    {"audit": {}, "issues": ["x"], "audit_score": 0.3, "passes_audit": False}
)


# ── E1 (S13): ARTICLE_USE_ADAPTERS=1 must write to the run's own state ────────


async def test_adapter_flow_sets_the_answer_and_counts_the_adapter_costs(monkeypatch):
    from reasoner.application.flows import article

    monkeypatch.setattr(article, "_USE_ADAPTERS", True)
    state = PipelineState(problem="Write an article about tidal power", method="article")
    steps = {s.name: s for s in article.ArticleFlow().get_phases(state)}

    def reply(role, _prompt):
        if role == "writing_draft":
            return "## Tidal power\n\nTides turn turbines."
        if role == "article_verifier":
            return _PASSING_AUDIT
        return _SYNTHESIS_REPLY

    services = _Services(reply)
    for name in ("First Draft", "Final Audit", "Synthesis"):
        await steps[name].fn(state, services)

    assert state.final_solution
    roles = [r for r, _ in services.calls]
    assert {"writing_draft", "article_verifier"} <= set(roles)
    assert state.total_cost_usd == pytest.approx(_COST_PER_CALL * len(roles))
    assert len(state.errors) == len(set(state.errors))


# ── E2 (S13 cont.): no Final Audit retry that cannot finish in time ──────────


async def test_final_audit_retry_is_skipped_when_it_would_not_fit():
    from reasoner.application.flows import article_phases

    state = PipelineState(problem="q")
    state.writing_state["final_article"] = "AUDITED TEXT"
    services = _Services(lambda *_: _FAILING_AUDIT)
    # Audit starts at 0 s and ends at 70 s; a 3-call retry (~210 s) cannot fit in 180 s.
    clock = iter([0.0, 70.0, 70.0])

    with patch.object(article_phases, "_clock", lambda: next(clock)):
        await article_phases.run_article_final_audit_phase(state, services)

    assert [r for r, _ in services.calls] == ["article_verifier"]
    assert state.writing_state["final_article"] == "AUDITED TEXT"
    assert any("retry skipped" in e for e in state.errors)


async def test_final_audit_retry_estimate_uses_the_edit_phase_times():
    """A quick audit does not make the retry quick: the edits it reruns are slower."""
    from reasoner.application.flows import article_phases

    state = PipelineState(problem="q")
    state.writing_state["final_article"] = "AUDITED TEXT"
    state.phase_durations["Phase 5: Developmental Edit"] = 90.0
    state.phase_durations["Phase 6: Style + Copy Edit"] = 60.0
    services = _Services(lambda *_: _FAILING_AUDIT)
    # Audit 0-40 s: 3 x 40 s would fit in 180 s, but 90 + 60 + 40 does not.
    clock = iter([0.0, 40.0, 40.0])

    with patch.object(article_phases, "_clock", lambda: next(clock)):
        await article_phases.run_article_final_audit_phase(state, services)

    assert [r for r, _ in services.calls] == ["article_verifier"]
    assert any("retry skipped" in e for e in state.errors)


# ── E3 (S14): Prism research path ─────────────────────────────────────────────


async def test_prism_research_synthesis_prompt_has_one_citation_rule_and_one_url(monkeypatch):
    from reasoner.application.flows import prism_research, research_phases
    from reasoner.phases._universal import synthesis_prompt

    url = "https://example.org/tides-report"

    async def fake_prism(state, *_args, **_kwargs):
        state.method_state.set("prism", {"citations": [
            {"url": url, "title": "Tides report", "snippet": "s", "source_type": "web"},
        ]})

    monkeypatch.setattr(research_phases.settings, "PRISM_CLASSIFIER_ENABLED", False)
    monkeypatch.setattr(research_phases.settings, "PRISM_RESEARCHER_ENABLED", True)
    monkeypatch.setattr(research_phases.settings, "PRISM_FILE_SEARCH_ENABLED", False)
    monkeypatch.setattr(prism_research, "run_prism_research_phase", fake_prism)
    monkeypatch.setattr(
        research_phases, "get_search_client_for_method", AsyncMock(return_value=(None, None))
    )

    state = PipelineState(
        problem="How much power do tides give?", method="research", preset_name="research-budget"
    )
    await research_phases.run_research_web_search_phase(state, _Services(lambda *_: ""))
    prompt = synthesis_prompt(state)

    assert "append [N] inline" not in prompt
    assert prompt.count("CITATION AND REPORT DISCIPLINE") == 1
    assert prompt.count(url) == 1


async def test_prism_source_is_listed_once_next_to_vetted_context():
    from reasoner.phases._universal import synthesis_prompt

    url = "https://example.org/tides-report"
    state = PipelineState(problem="q", method="research", preset_name="research-budget")
    state.method_state.set("prism", {"citations": [
        {"url": url, "title": "Tides report", "snippet": "s", "source_type": "web"},
    ]})
    state.vetted_context = [
        {"url": url, "title": "Tides report", "summary": "s"},
        {"url": "https://example.org/other", "title": "Other", "summary": "o"},
    ]

    prompt = synthesis_prompt(state)

    assert prompt.count(url) == 1
    assert "https://example.org/other" in prompt


async def test_prism_planner_prompt_fences_the_problem():
    from reasoner.application.flows.prism_research import _build_iteration_prompt

    prompt = _build_iteration_prompt("PROBLEM-MARKER", [], 1, 6, [])

    assert "<<<USER_INPUT>>>\nPROBLEM-MARKER\n<<<END_USER_INPUT>>>" in prompt

"""Method gaps in the Writing and Article flows.

Each test drives a phase with a scripted ``services`` object, so no model is
called, and fails on the code before the fix.
"""

from __future__ import annotations

import json

import pytest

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


def _roles(services: _Services) -> list[str]:
    return [role for role, _ in services.calls]


_FAILING_FC = json.dumps({
    "paragraph_reviews": [{"paragraph_num": 1, "unverified_claims": ["90% of cats fly"]}],
    "hallucination_risk": "high", "needs_rewrite": True,
})
_CLEAN_FC = json.dumps({
    "paragraph_reviews": [{"paragraph_num": 1, "unverified_claims": []}],
    "hallucination_risk": "low", "needs_rewrite": False,
})


def _writing_state() -> PipelineState:
    state = PipelineState(problem="Write about cats.")
    state.writing_state["article"] = "Cats are mammals. 90% of cats fly."
    return state


# ── Item 1: Writing fact-check verdict drives one bounded rewrite ──────


async def test_writing_failed_factcheck_rewrites_once_and_rechecks():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase

    fc_replies = iter([_FAILING_FC, _CLEAN_FC])
    services = _Services(lambda role, _: next(fc_replies) if role == "writing_factcheck"
                         else json.dumps({"article": "Cats are mammals."}))
    state = _writing_state()
    await run_writing_factcheck_phase(state, services)

    assert _roles(services) == ["writing_factcheck", "writing_draft", "writing_factcheck"]
    assert "90% of cats fly" in services.calls[1][1]  # the rewrite is told what to fix
    ws = state.writing_state
    assert ws["article"] == "Cats are mammals."
    assert [r["hallucination_risk"] for r in ws["factcheck_reports"]] == ["high", "low"]
    assert ws["verification_failed"] is False
    assert state.errors == []


async def test_writing_factcheck_still_failing_is_recorded_and_bounded():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase

    services = _Services(lambda role, _: _FAILING_FC if role == "writing_factcheck"
                         else json.dumps({"article": "Still 90% of cats fly."}))
    state = _writing_state()
    await run_writing_factcheck_phase(state, services)

    assert _roles(services) == ["writing_factcheck", "writing_draft", "writing_factcheck"]
    assert len(state.writing_state["factcheck_reports"]) == 2
    assert state.writing_state["verification_failed"] is True
    assert any("failed verification" in e for e in state.errors)


async def test_writing_clean_factcheck_makes_no_extra_call():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase

    services = _Services(lambda *_: _CLEAN_FC)
    state = _writing_state()
    await run_writing_factcheck_phase(state, services)

    assert _roles(services) == ["writing_factcheck"]
    assert state.writing_state["verification_failed"] is False


# ── Item 2: insufficient_evidence from the ledger's support ratio ──────


def _verify_reply(statuses: list[str], model_ratio: float) -> str:
    return json.dumps({
        "claim_ledger": [
            {"claim": f"c{i}", "source": None, "status": s} for i, s in enumerate(statuses)
        ],
        "metrics": {"claim_support_ratio": model_ratio},
        "gaps": ["topic needing evidence"],
    })


async def test_article_low_ledger_support_sets_insufficient_evidence():
    from reasoner.application.flows.article_phases import run_article_adversarial_verify_phase

    # The model claims 0.9; the ledger says 1 of 4.
    services = _Services(lambda *_: _verify_reply(
        ["supported", "unsupported", "speculative", "unsupported"], 0.9))
    state = PipelineState(problem="x")
    await run_article_adversarial_verify_phase(state, services)

    ws = state.writing_state
    assert ws["insufficient_evidence"] is True
    assert ws["metrics"]["claim_support_ratio"] == 0.25
    assert ws["gaps_noted"] == ["topic needing evidence"]
    assert any("insufficient_evidence" in e for e in state.errors)


async def test_article_good_ledger_support_is_not_flagged():
    from reasoner.application.flows.article_phases import run_article_adversarial_verify_phase

    services = _Services(lambda *_: _verify_reply(
        ["verified", "supported", "supported", "unsupported"], 0.1))
    state = PipelineState(problem="x")
    await run_article_adversarial_verify_phase(state, services)

    assert "insufficient_evidence" not in state.writing_state
    assert state.errors == []


# ── Item 3: the final audit scores the final text, not the stale ledger ─


async def test_final_audit_prompt_treats_first_draft_ledger_as_reference():
    from reasoner.phases.article import article_final_audit_prompt

    state = PipelineState(problem="x")
    state.writing_state["final_article"] = "FINAL EDITED TEXT"
    state.writing_state["claim_ledger"] = [
        {"claim": "removed claim", "source": None, "status": "verified"}
    ]
    prompt = article_final_audit_prompt(state)

    assert "FINAL EDITED TEXT" in prompt
    assert "EARLIER DRAFT" in prompt
    assert "reference only" in prompt
    assert "no longer in the final text does not count" in prompt


# ── Item 4: a Verify parse error retries once instead of failing ───────


async def test_article_verify_parse_error_retries_once():
    from reasoner.application.flows.article_phases import run_article_adversarial_verify_phase

    replies = iter(["not json at all", _verify_reply(["verified", "supported"], 1.0)])
    services = _Services(lambda *_: next(replies))
    state = PipelineState(problem="x")
    await run_article_adversarial_verify_phase(state, services)

    assert len(services.calls) == 2
    assert services.calls[1][1].startswith("Previous attempt failed JSON parsing")
    assert len(state.writing_state["claim_ledger"]) == 2


async def test_article_verify_two_parse_errors_degrade_without_raising():
    from reasoner.application.flows.article_phases import run_article_adversarial_verify_phase

    services = _Services(lambda *_: "not json at all")
    state = PipelineState(problem="x")
    await run_article_adversarial_verify_phase(state, services)

    assert len(services.calls) == 2
    assert state.writing_state["verification"] == {}
    assert any("parse error" in e for e in state.errors)


# ── Item 5: adapter path (ARTICLE_USE_ADAPTERS=1) ──────────────────────


def _adapter_steps() -> dict:
    from reasoner.application.flows.article import ArticleFlow

    return {s.name: s for s in ArticleFlow()._get_phases_adapter(PipelineState(problem="q"))}


async def test_adapter_critical_phase_failure_propagates():
    steps = _adapter_steps()
    services = _Services(lambda *_: RuntimeError("provider down"))
    with pytest.raises(RuntimeError, match="adapter_draft"):
        await steps["First Draft"].fn(PipelineState(problem="q"), services)
    assert steps["First Draft"].critical


async def test_adapter_non_critical_phase_failure_does_not_raise():
    steps = _adapter_steps()
    services = _Services(lambda *_: RuntimeError("provider down"))
    state = PipelineState(problem="q")
    state.writing_state["final_article"] = "Body."
    await steps["Structural Review"].fn(state, services)  # no raise
    assert not steps["Structural Review"].critical


async def test_adapter_carries_critique_and_ledger_between_phases():
    steps = _adapter_steps()
    state = PipelineState(problem="q")
    ws = state.writing_state
    ws["final_article"] = "Body of the article."
    ws["structural_critique"] = {
        "logical_gaps": [{"gap": "GAP-MARKER", "severity": "high", "section": "Intro"}]
    }
    ws["claim_ledger"] = [
        {"claim": "LEDGER-MARKER claim", "source": "https://e.com", "status": "verified"}
    ]

    services = _Services(lambda role, _: (
        "Revised body." if role == "article_revise"
        else json.dumps({"audit": {}, "issues": [], "audit_score": 0.9, "passes_audit": True})
    ))
    await steps["Developmental Edit"].fn(state, services)
    await steps["Final Audit"].fn(state, services)

    dev_prompt = next(p for r, p in services.calls if r == "article_revise")
    audit_prompt = next(p for r, p in services.calls if r == "article_verifier")
    assert "GAP-MARKER" in dev_prompt
    assert "LEDGER-MARKER" in audit_prompt
    assert state.writing_state["claim_ledger"][0]["claim"] == "LEDGER-MARKER claim"


# ── PR 324 review: verdict, trigger and fatal errors ───────────────────


async def test_writing_unparsed_recheck_is_not_a_pass():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase

    fc_replies = iter([_FAILING_FC, "not json at all"])
    services = _Services(lambda role, _: next(fc_replies) if role == "writing_factcheck"
                         else json.dumps({"article": "Cats are mammals."}))
    state = _writing_state()
    await run_writing_factcheck_phase(state, services)

    assert state.writing_state["factcheck_parsed"] is False
    assert state.writing_state["verification_failed"] is True


async def test_writing_minor_unverified_claim_does_not_trigger_a_rewrite():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase

    minor = json.dumps({
        "paragraph_reviews": [{"paragraph_num": 1, "unverified_claims": ["a small aside"]}],
        "hallucination_risk": "low", "needs_rewrite": False,
    })
    services = _Services(lambda *_: minor)
    state = _writing_state()
    await run_writing_factcheck_phase(state, services)

    assert _roles(services) == ["writing_factcheck"]
    assert state.writing_state["verification_failed"] is False
    assert state.errors == []


async def test_writing_rewrite_reraises_run_fatal_errors():
    from reasoner.application.flows.writing_phases import run_writing_factcheck_phase
    from reasoner.core.exceptions import ProviderCreditsExhaustedError

    services = _Services(lambda role, _: _FAILING_FC if role == "writing_factcheck"
                         else ProviderCreditsExhaustedError("out of credit"))
    with pytest.raises(ProviderCreditsExhaustedError):
        await run_writing_factcheck_phase(_writing_state(), services)

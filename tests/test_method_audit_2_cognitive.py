"""Second method audit: ToT, SoT, CoVE and PoT fixes.

Each test fails on the code before the fix. No model is called.
"""

from __future__ import annotations

import json

import pytest

from reasoner.application.flows import cognitive_phases as cp
from reasoner.core.exceptions import PhaseError
from reasoner.core.ports.code_executor import ExecutionResult
from reasoner.domain.pipeline_state import PipelineState


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; every call is recorded."""

    def __init__(self, reply, executor=None):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []
        self.router = None
        self.code_executor = executor

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        return self._reply(role, user_prompt), {"model": f"model-for-{role}"}

    def log(self, *args, **kwargs):
        pass


@pytest.mark.asyncio
async def test_tot_final_path_is_the_searched_path_not_the_models_pick():
    state = PipelineState(problem="q")
    state.tot_state["current_path"] = ["a", "b"]
    reply = {"decision": "terminate", "final_path": ["x"], "explanation": "why a then b"}
    await cp.run_tot_backtrack_phase(state, _Services(lambda *_: json.dumps(reply)))

    assert state.tot_state["final_path"] == ["a", "b"]
    content = state.candidates[-1].content
    assert "a → b" in content and "why a then b" in content and "x" not in content


@pytest.mark.asyncio
async def test_tot_evaluate_retry_starts_a_fresh_path():
    state = PipelineState(problem="q")
    state.tot_state["decision_points"] = [{"id": "dp1"}]
    # Left by an attempt that failed after going deeper.
    state.tot_state["current_path"] = ["old-1", "old-2"]
    state.tot_state["backtracks"] = [{"level": 0, "abandoned": ["old-1"], "score": 1.0}]
    state.tot_state["current_candidates"] = ["c"]
    reply = {"evaluations": [{"candidate": "c", "score": 9}]}
    await cp.run_tot_evaluate_phase(state, _Services(lambda *_: json.dumps(reply)))

    assert state.tot_state["current_path"] == ["c"]
    assert state.tot_state["backtracks"] == []


@pytest.mark.asyncio
async def test_sot_raises_when_every_point_fails_and_assemble_refuses_nothing():
    state = PipelineState(problem="q")
    state.sot_state["sub_problems"] = [{"id": "sp1"}, {"id": "sp2"}]

    def fail(*_):
        raise RuntimeError("boom")

    with pytest.raises(PhaseError):
        await cp.run_sot_solve_phase(state, _Services(fail))
    assert state.sot_state["solutions"] == []

    services = _Services(lambda *_: json.dumps({"assembled_answer": "made up"}))
    with pytest.raises(PhaseError):
        await cp.run_sot_assemble_phase(state, services)
    assert services.calls == [] and state.candidates == []


@pytest.mark.asyncio
async def test_sot_accepts_a_skeleton_of_plain_strings():
    state = PipelineState(problem="q")
    state.sot_state["sub_problems"] = ["first point", "second point"]
    services = _Services(lambda *_: json.dumps({"solution": "s"}))
    await cp.run_sot_solve_phase(state, services)

    assert [s["solution"] for s in state.sot_state["solutions"]] == ["s", "s"]
    assert any("second point" in prompt for _, prompt in services.calls)


@pytest.mark.asyncio
async def test_cove_without_verification_answers_keeps_the_draft_unverified():
    state = PipelineState(problem="q")
    state.cove_state["draft_answer"] = "Draft text."
    await cp.run_cove_answer_phase(state, _Services(lambda *_: "{}"))  # no questions

    services = _Services(lambda *_: json.dumps({"revised_answer": "Revised!"}))
    await cp.run_cove_revise_phase(state, services)

    assert services.calls == []
    assert "revised_answer" not in state.cove_state
    content = state.candidates[-1].content
    assert content.startswith("UNVERIFIED") and "Draft text." in content


class _BlockedExecutor:
    async def execute(self, code, **kwargs):
        return ExecutionResult(success=False, blocked=True, blocked_reason="execution_disabled")


@pytest.mark.asyncio
async def test_pot_blocked_execution_is_an_error_and_synthesis_is_told_it_never_ran():
    state = PipelineState(problem="q")
    state.pot_state["code"] = "print(42)"
    services = _Services(lambda *_: "{}", executor=_BlockedExecutor())
    await cp.run_pot_execute_phase(state, services)
    await cp.run_pot_interpret_phase(state, services)

    assert any("not executed" in e and "execution_disabled" in e for e in state.errors)
    interpretation = state.pot_state["interpretation"]
    assert "NOT executed" in interpretation and "unverified" in interpretation

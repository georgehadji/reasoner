"""Tests for the cognitive phase flows (CoVe, SoT, ToT, PoT, Self-Discover)."""

import json
from unittest.mock import AsyncMock

import pytest

from reasoner.application.flows.cognitive_phases import (
    run_cove_answer_phase,
    run_cove_draft_phase,
    run_cove_revise_phase,
    run_cove_verify_phase,
    run_pot_execute_phase,
    run_pot_generate_phase,
    run_pot_interpret_phase,
    run_sd_implement_phase,
    run_sd_select_phase,
    run_sot_assemble_phase,
    run_sot_skeleton_phase,
    run_tot_backtrack_phase,
    run_tot_decompose_phase,
)
from reasoner.application.flows.services import PipelineWorkflowServices
from reasoner.models import PipelineState
from reasoner.pipeline import ReasonerPipeline


def _svc(pipeline):
    """The WorkflowServices a phase function takes, bound to this pipeline."""
    return PipelineWorkflowServices(pipeline)


class FakeRouter:
    def __init__(self):
        self._primary = self
        self.model = "fake"

    def get(self, role: str):
        return self

    async def call(self, role: str, system_prompt: str, user_prompt: str, **kwargs):
        return "{}", {"model": "fake", "input_tokens": 10, "output_tokens": 10}

    def describe(self):
        return {"[primary]": "fake"}


@pytest.fixture
def pipeline():
    return ReasonerPipeline(router=FakeRouter(), preset_name="cove-budget")


@pytest.fixture
def state():
    return PipelineState(problem="Test cognitive problem")


# ── CoVe ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cove_draft_populates_state(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"draft_answer": "Draft", "claims": ["C1"]}), {}
    ))
    await run_cove_draft_phase(state, _svc(pipeline))
    assert state.cove_state["draft_answer"] == "Draft"


@pytest.mark.asyncio
async def test_cove_verify_populates_questions(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"verification_questions": ["Q1"]}), {}
    ))
    await run_cove_verify_phase(state, _svc(pipeline))
    assert state.cove_state["verification_questions"] == ["Q1"]


@pytest.mark.asyncio
async def test_cove_answer_populates_answers(pipeline, state):
    # One call per question; the answer keeps its claim beside it for Revise.
    state.cove_state["verification_questions"] = [{"question": "Q1", "target_claim": "C1"}]
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"answer": "A1"}), {}
    ))
    await run_cove_answer_phase(state, _svc(pipeline))
    assert state.cove_state["verification_answers"][0]["answer"] == "A1"


@pytest.mark.asyncio
async def test_cove_revise_populates_revised(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"revised_answer": "Revised", "changes_made": ["M1"]}), {}
    ))
    state.cove_state["verification_answers"] = [{"question": "Q", "answer": "A"}]
    await run_cove_revise_phase(state, _svc(pipeline))
    assert state.cove_state["revised_answer"] == "Revised"


# ── SoT ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sot_skeleton_populates_sub_problems(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"sub_problems": [{"id": "sp1", "description": "Sub"}]}), {}
    ))
    await run_sot_skeleton_phase(state, _svc(pipeline))
    assert len(state.sot_state["sub_problems"]) == 1


@pytest.mark.asyncio
async def test_sot_assemble_populates_answer(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"assembled_answer": "Assembled", "transitions": []}), {}
    ))
    state.sot_state["sub_problems"] = [{"id": "sp1"}]
    state.sot_state["solutions"] = [{"sub_problem_id": "sp1", "solution": "Sol"}]
    await run_sot_assemble_phase(state, _svc(pipeline))
    assert state.sot_state["assembled_answer"] == "Assembled"


# ── ToT ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tot_decompose_populates_decision_points(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"decision_points": [{"id": "dp1"}]}), {}
    ))
    await run_tot_decompose_phase(state, _svc(pipeline))
    assert len(state.tot_state["decision_points"]) == 1


@pytest.mark.asyncio
async def test_tot_backtrack_sets_decision(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"decision": "terminate", "final_path": []}), {}
    ))
    state.tot_state["current_path"] = ["a"]
    await run_tot_backtrack_phase(state, _svc(pipeline))
    assert state.tot_state["backtrack_decision"] == "terminate"


# ── PoT ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pot_generate_populates_code(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"code": "print(42)", "explanation": "Exp"}), {}
    ))
    await run_pot_generate_phase(state, _svc(pipeline))
    assert state.pot_state["code"] == "print(42)"


@pytest.mark.asyncio
async def test_pot_execute_populates_output(pipeline, state, monkeypatch):
    from reasoner.core.ports.code_executor import ExecutionResult

    fake_executor = AsyncMock()
    fake_executor.execute = AsyncMock(return_value=ExecutionResult(
        success=True, stdout="42", exit_code=0,
    ))
    monkeypatch.setattr(
        "reasoner.application.flows.services.PipelineWorkflowServices._init_executor",
        lambda self: setattr(self, "code_executor", fake_executor),
    )
    state.pot_state["code"] = "print(42)"
    await run_pot_execute_phase(state, _svc(pipeline))
    assert state.pot_state["execution_output"] == "42"


@pytest.mark.asyncio
async def test_pot_interpret_populates_answer(pipeline, state):
    state.pot_state["execution_success"] = True
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"interpretation": "The answer is 42", "answer": "42", "caveats": []}), {}
    ))
    await run_pot_interpret_phase(state, _svc(pipeline))
    assert state.pot_state["computed_answer"] == "42"


# ── Self-Discover ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_sd_select_populates_modules(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"selected_modules": ["decompose"], "composition_strategy": "seq"}), {}
    ))
    await run_sd_select_phase(state, _svc(pipeline))
    # Names are checked against the paper's inventory; unknown ones are dropped.
    assert [m["module"] for m in state.self_discover_state["selected_modules"]] == ["decompose"]


@pytest.mark.asyncio
async def test_sd_implement_populates_final(pipeline, state):
    pipeline._call_llm_cached = AsyncMock(return_value=(
        json.dumps({"module_outputs": [{"output": "O1"}], "final_answer": "Final"}), {}
    ))
    await run_sd_implement_phase(state, _svc(pipeline))
    assert state.self_discover_state["final_answer"] == "Final"

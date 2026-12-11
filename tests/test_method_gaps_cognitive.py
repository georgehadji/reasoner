"""Method gaps in CoVE, Self-Discover, ToT and PoT (fix/method-gaps).

Each test drives a phase function with a scripted ``services`` object, so no
model is called, and fails on the code before the fix.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import reasoner.phases as phases
from reasoner.application.flows import cognitive_phases as cp
from reasoner.application.flows.cognitive import CoVEFlow, PoTFlow
from reasoner.core.exceptions import PhaseError
from reasoner.core.ports.code_executor import ExecutionResult
from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.asyncio


class _Services:
    """call_llm answers from *reply(role, user_prompt)*; every call is recorded."""

    def __init__(self, reply, executor=None):
        self._reply = reply
        self.calls: list[tuple[str, str]] = []
        self.router = None
        self.code_executor = executor

    async def call_llm(self, *, role, system_prompt, user_prompt, state, **kwargs):
        self.calls.append((role, user_prompt))
        out = self._reply(role, user_prompt)
        if isinstance(out, Exception):
            raise out
        return out, {"model": f"model-for-{role}"}

    def log(self, *args, **kwargs):
        pass


class _Executor:
    def __init__(self, *results: ExecutionResult):
        self._results = list(results)
        self.codes: list[str] = []

    async def execute(self, code: str) -> ExecutionResult:
        self.codes.append(code)
        return self._results.pop(0)


def _state() -> PipelineState:
    return PipelineState(problem="When did the Mexican-American war start?")


# ── 1. CoVE: factored, independent answers ──────────────────────────────


def _cove_state() -> PipelineState:
    state = _state()
    state.cove_state["draft_answer"] = "DRAFT-TEXT the war began in 1850."
    state.cove_state["verification_questions"] = [
        {"question": "When did the war start?", "target_claim": "CLAIM-A began in 1850"},
        {"question": "When did the war end?", "target_claim": "CLAIM-B ended in 1852"},
    ]
    return state


async def test_cove_answers_each_question_alone_without_the_draft_claim():
    state = _cove_state()
    services = _Services(lambda role, prompt: json.dumps({"answer": "1846"}))
    await cp.run_cove_answer_phase(state, services)

    assert len(services.calls) == 2
    for _, prompt in services.calls:
        assert "CLAIM-" not in prompt and "DRAFT-TEXT" not in prompt
    answers = state.cove_state["verification_answers"]
    claims = [a["target_claim"] for a in answers]
    assert claims == ["CLAIM-A began in 1850", "CLAIM-B ended in 1852"]
    assert all(a["answer"] == "1846" for a in answers)


async def test_cove_failed_question_is_recorded_not_fatal_unless_all_fail():
    state = _cove_state()

    def reply(role, prompt):
        return RuntimeError("down") if "end?" in prompt else json.dumps({"answer": "1846"})

    await cp.run_cove_answer_phase(state, _Services(reply))
    assert len(state.cove_state["verification_answers"]) == 1
    assert any("verification question 2 failed" in e for e in state.errors)

    with pytest.raises(PhaseError):
        await cp.run_cove_answer_phase(_cove_state(), _Services(lambda *_: RuntimeError("x")))


# ── 2. CoVE: revise cross-checks answer against claim; dead constants gone ──


async def test_cove_revise_prompt_pairs_each_answer_with_its_claim():
    state = _cove_state()
    await cp.run_cove_answer_phase(state, _Services(lambda *_: json.dumps({"answer": "1846"})))
    prompt = phases.cove_revise_prompt(state)
    assert "CLAIM-A began in 1850" in prompt and "1846" in prompt
    assert not hasattr(phases, "COVE_CROSSCHECK_SYSTEM")
    assert not hasattr(phases, "COVE_FEW_SHOT")


# ── 3. CoVE: phase 4 label ──────────────────────────────────────────────


def test_cove_phase_4_is_labelled_verification_answers():
    from reasoner.application.services.serializers import _ser_4

    step = CoVEFlow().get_phases(_state())[2]
    assert (step.num, step.name) == (4, "Verification Answers")
    state = _state()
    state.cove_state["verification_answers"] = [{"answer": "x"}]
    state.phase_tokens["Phase 4: Verification Answers"] = {"input": 7, "output": 9}
    assert _ser_4(state)["tokens"] == {"input": 7, "output": 9}


# ── 4. Self-Discover: 39-module inventory, validation, fallback ─────────


async def test_sd_inventory_is_the_papers_39_modules_and_unknown_names_are_dropped():
    assert len(phases.SD_REASONING_MODULES) == 39
    assert set(phases.SD_DEFAULT_MODULES) <= set(phases.SD_REASONING_MODULES)
    reply = json.dumps({"selected_modules": [
        {"module": "Critical Thinking", "order": 1}, {"module": "made_up", "order": 2},
    ]})
    state = _state()
    await cp.run_sd_select_phase(state, _Services(lambda *_: reply))
    sd = state.self_discover_state
    assert [m["module"] for m in sd["selected_modules"]] == ["critical_thinking"]
    assert sd["selected_modules"][0]["description"].startswith("Critical Thinking:")
    assert sd["unknown_modules"] == ["made_up"]


async def test_sd_implement_never_runs_without_modules():
    state = _state()  # Select and Adapt both failed: nothing in state
    services = _Services(lambda *_: json.dumps({"final_answer": "F"}))
    await cp.run_sd_implement_phase(state, services)

    sd = state.self_discover_state
    assert [m["module"] for m in sd["adapted_modules"]] == list(phases.SD_DEFAULT_MODULES)
    prompt = services.calls[0][1]
    assert phases.SD_REASONING_MODULES["decompose"] in prompt
    assert sd["fallbacks"] == ["select: default module set", "adapt: unadapted module text"]


# ── 5. Self-Discover: Implement retries a non-JSON reply ────────────────


async def test_sd_implement_retries_a_non_json_reply():
    replies = iter(["Sure! Here is my reasoning, no JSON.", json.dumps({"final_answer": "F"})])
    services = _Services(lambda *_: next(replies))
    state = _state()
    await cp.run_sd_implement_phase(state, services)
    assert len(services.calls) == 2
    assert state.self_discover_state["final_answer"] == "F"


# ── 6. ToT: critical Generate raises when it has nothing to work on ────


async def test_tot_generate_without_decision_points_raises():
    with pytest.raises(PhaseError):
        await cp.run_tot_generate_phase(_state(), _Services(lambda *_: "{}"))


# ── 7. PoT: evidence id, evidence after synthesis, one repair ──────────


async def test_pot_evidence_id_is_unique_and_attached_after_synthesis(monkeypatch):
    ok = ExecutionResult(success=True, stdout="42", exit_code=0)
    ids = []
    for _ in range(2):
        state = _state()
        state.pot_state["code"] = "print(42)"
        await cp.run_pot_execute_phase(state, _Services(lambda *_: "{}", _Executor(ok)))
        ids.append(state.pot_state["execution_evidence_id"])
    assert ids[0] != ids[1] and ids[0] != "0" and ids[0].startswith("pot_exec:")

    async def fake_synthesis(state, services):
        state.final_solution = SimpleNamespace(evidence={})

    monkeypatch.setattr(cp, "run_synthesis_phase", fake_synthesis)
    assert PoTFlow().get_phases(state)[-1].fn is cp.run_pot_synthesis_phase
    await cp.run_pot_synthesis_phase(state, _Services(lambda *_: "{}"))
    assert state.final_solution.evidence["execution_evidence"].evidence_refs == [ids[1]]


async def test_pot_runtime_error_gets_one_repair_attempt():
    fail = ExecutionResult(success=False, stderr="NameError: name 'x' is not defined", exit_code=1)
    executor = _Executor(fail, fail)
    services = _Services(lambda *_: json.dumps({"code": "print(1)"}), executor)
    state = _state()
    state.pot_state["code"] = "print(x)"
    await cp.run_pot_execute_phase(state, services)

    assert executor.codes == ["print(x)", "print(1)"]  # bounded: no third run
    assert len(services.calls) == 1 and "NameError" in services.calls[0][1]
    assert state.pot_state["repair"]["original_error"].startswith("NameError")


# ── 8. PoT: no LLM simulation of execution ─────────────────────────────


async def test_pot_without_executor_fails_closed_without_simulating():
    services = _Services(lambda *_: json.dumps({"output": "42", "success": True}), executor=None)
    state = _state()
    state.pot_state["code"] = "print(42)"
    await cp.run_pot_execute_phase(state, services)
    assert services.calls == []
    assert state.pot_state["execution_success"] is False
    assert not hasattr(phases, "POT_EXECUTE_SYSTEM")


# ── PR 324 review: module names copied with their text ───────────────────


def test_sd_module_name_copied_with_its_inventory_text_is_kept():
    from reasoner.application.flows.cognitive_phases import _sd_known_modules

    known, unknown = _sd_known_modules([
        {"module": "critical_thinking: Critical Thinking: This style involves..."},
        {"module": "- decompose"},
    ])
    assert [m["module"] for m in known] == ["critical_thinking", "decompose"]
    assert unknown == []

"""CoVE, SoT, ToT, PoT, and Self-Discover phase logic."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import (
    WorkflowServices,
    next_round_fits,
    require_survivors,
)
from reasoner.application.flows.synthesis_phase import run_synthesis_phase
from reasoner.core.constants_limits import (
    MAX_SOT_SUBPROBLEMS,
    MAX_TOT_BACKTRACKS,
    MAX_TOT_DEPTH,
    TOT_BACKTRACK_BELOW,
    get_phase_timeout,
)
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import PhaseError
from reasoner.domain.core_types import SolutionCandidate
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import PerspectiveType
from reasoner.parsing import coerce_list, coerce_records, coerce_text, extract_json, safe_float

logger = logging.getLogger(__name__)

# CoVE answers each verification question in its own call, at most this many
# at once, and at most MAX_COVE_QUESTIONS questions per run.
COVE_ANSWER_CONCURRENCY = 4
MAX_COVE_QUESTIONS = 20
# Share of the "Evaluate" timeout the ToT search may use before it stops.
TOT_TIME_BUDGET_FRACTION = 0.9
# One PoT repair round: the repair LLM call plus a sandbox run at its worst
# (30 s job + 15 s client slack, container_sandbox.py).
POT_REPAIR_ESTIMATE_S = 60.0
_clock = time.monotonic

# --- CoVE (Chain-of-Verification) ---

async def run_cove_draft_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("COVE", "Drafting initial answer...", state)
    raw, _ = await services.call_llm(
        role="cove_draft",
        system_prompt=phases.COVE_DRAFT_SYSTEM,
        user_prompt=phases.cove_draft_prompt(state),
        state=state
    )
    data = extract_json(raw)
    # Critical phase: an empty draft must fail here, not reach synthesis.
    if not str(data.get("draft_answer") or "").strip():
        raise PhaseError("CoVE: the draft answer is empty.", phase=2, phase_name="Draft Answer")
    state.cove_state["draft_answer"] = coerce_text(data.get("draft_answer"))
    state.cove_state["claims"] = coerce_list(data.get("claims"))

async def run_cove_verify_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("COVE", "Generating verification questions...", state)
    raw, _ = await services.call_llm(
        role="cove_verify",
        system_prompt=phases.COVE_VERIFY_SYSTEM,
        user_prompt=phases.cove_verify_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.cove_state["verification_questions"] = coerce_list(data.get("verification_questions"))

async def run_cove_answer_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Answer each verification question in its own call (factored CoVE).

    The answering call sees only the problem and the question, never the draft
    or the claim under test; the claim is kept beside the answer for Revise.
    A failed question is recorded and skipped; the phase fails only if all do.
    """
    services.log("COVE", "Answering verification questions independently...", state)
    questions = coerce_list(state.cove_state.get("verification_questions"))
    state.cove_state["verification_answers"] = []
    if not questions:
        state.errors.append("CoVE: No verification questions to answer.")
        return
    if len(questions) > MAX_COVE_QUESTIONS:
        msg = f"{len(questions)} verification questions; answering the first {MAX_COVE_QUESTIONS}."
        services.log("COVE", msg, state)
        questions = questions[:MAX_COVE_QUESTIONS]
    semaphore = asyncio.Semaphore(COVE_ANSWER_CONCURRENCY)

    async def _answer_one(q: Any) -> dict:
        question = coerce_text(q.get("question")) if isinstance(q, dict) else str(q)
        async with semaphore:
            raw, _ = await services.call_llm(
                role="cove_answer",
                system_prompt=phases.COVE_ANSWER_SYSTEM,
                user_prompt=phases.cove_answer_prompt(state, question),
                state=state,
            )
        data = extract_json(raw)
        return {
            "question": question,
            "target_claim": q.get("target_claim", "") if isinstance(q, dict) else "",
            "answer": coerce_text(data.get("answer")),
            "confidence": data.get("confidence"),
            "reasoning": coerce_text(data.get("reasoning")),
        }

    results = await asyncio.gather(*(_answer_one(q) for q in questions), return_exceptions=True)
    answers, failures = [], []
    for i, result in enumerate(results):
        if isinstance(result, BaseException):
            failures.append(f"question {i + 1}: {result}")
            state.errors.append(f"CoVE: verification question {i + 1} failed: {result}")
            continue
        answers.append(result)
    state.cove_state["verification_answers"] = answers
    require_survivors(
        answers, failures, phase=4, phase_name="Verification Answers",
        causes=[r for r in results if isinstance(r, BaseException)],
    )

async def run_cove_revise_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("COVE", "Revising answer based on verification...", state)
    if not state.cove_state.get("verification_answers"):
        # Nothing was verified: a revision would label an unchecked draft as revised.
        note = "The draft was not verified: no verification question was answered."
        services.log("COVE", "No verification answers; keeping the draft, unverified.", state)
        state.cove_state["remaining_uncertainties"] = [note]
        state.candidates.append(SolutionCandidate(
            perspective=PerspectiveType.CONSTRUCTIVE,
            content=f"UNVERIFIED DRAFT ({note})\n\n{state.cove_state.get('draft_answer', '')}",
            key_insights=[note],
            model_used="unknown",
        ))
        return
    raw, _ = await services.call_llm(
        role="cove_revise",
        system_prompt=phases.COVE_REVISE_SYSTEM,
        user_prompt=phases.cove_revise_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.cove_state["revised_answer"] = coerce_text(data.get("revised_answer"))
    state.cove_state["changes_made"] = coerce_list(data.get("changes_made"))
    state.cove_state["remaining_uncertainties"] = coerce_list(data.get("remaining_uncertainties"))
    # Feed revised answer into candidates for synthesis
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=str(state.cove_state.get("revised_answer") or ""),
        key_insights=state.cove_state.get("changes_made", []),
        model_used="unknown", # We don't have phase_models here, but it's okay
    ))

# --- SoT (Skeleton-of-Thought) ---

async def run_sot_skeleton_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SoT", "Generating problem skeleton...", state)
    raw, _ = await services.call_llm(
        role="sot_skeleton",
        system_prompt=phases.SOT_SKELETON_SYSTEM,
        user_prompt=phases.sot_skeleton_prompt(state),
        state=state
    )
    data = extract_json(raw)
    if not coerce_list(data.get("sub_problems")):
        raise PhaseError("SoT: the skeleton has no sub-problems.", phase=2, phase_name="Skeleton")
    state.sot_state["sub_problems"] = coerce_list(data.get("sub_problems"))

async def run_sot_solve_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SoT", "Solving sub-problems in parallel...", state)
    # A skeleton may list plain strings instead of objects.
    sub_problems = [
        sp if isinstance(sp, dict) else {"id": f"sp{i}", "description": str(sp)}
        for i, sp in enumerate(coerce_list(state.sot_state.get("sub_problems")), 1)
    ]
    if not sub_problems:
        state.errors.append("SoT: No sub-problems to solve.")
        return
    if len(sub_problems) > MAX_SOT_SUBPROBLEMS:
        msg = f"Skeleton has {len(sub_problems)} sub-problems; solving the first {MAX_SOT_SUBPROBLEMS}."
        services.log("SoT", msg, state)
        sub_problems = sub_problems[:MAX_SOT_SUBPROBLEMS]
    semaphore = asyncio.Semaphore(4)
    async def _solve_one(sp: dict) -> dict:
        async with semaphore:
            raw, _ = await services.call_llm(
                role="sot_solve",
                system_prompt=phases.SOT_SOLVE_SYSTEM,
                user_prompt=phases.sot_solve_prompt(state, sp),
                state=state
            )
            data = extract_json(raw)
            return {
                "sub_problem_id": sp.get("id", ""),
                "solution": coerce_text(data.get("solution")),
                "key_insights": coerce_list(data.get("key_insights")),
                "assumptions": coerce_list(data.get("assumptions")),
            }
    tasks = [_solve_one(sp) for sp in sub_problems]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    solutions, failures = [], []
    for i, result in enumerate(results):
        if isinstance(result, BaseException):
            failures.append(f"sub-problem {i + 1}: {result}")
            state.errors.append(f"SoT: Sub-problem {i+1} solve failed: {result}")
            continue
        solutions.append(result)
    state.sot_state["solutions"] = solutions
    require_survivors(
        solutions, failures, phase=3, phase_name="Solve",
        causes=[r for r in results if isinstance(r, BaseException)],
    )

async def run_sot_assemble_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SoT", "Assembling sub-problem solutions...", state)
    # Solve is not critical, so the run reaches here even when it solved nothing.
    if not state.sot_state.get("solutions"):
        raise PhaseError("SoT: no sub-problem solutions to assemble.",
                         phase=4, phase_name="Assemble")
    raw, _ = await services.call_llm(
        role="sot_assemble",
        system_prompt=phases.SOT_ASSEMBLE_SYSTEM,
        user_prompt=phases.sot_assemble_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.sot_state["assembled_answer"] = coerce_text(data.get("assembled_answer"))
    state.sot_state["transitions"] = coerce_list(data.get("transitions"))
    state.sot_state["resolved_conflicts"] = coerce_list(data.get("resolved_conflicts"))
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=str(state.sot_state.get("assembled_answer") or ""),
        key_insights=state.sot_state.get("transitions", []),
        model_used="unknown",
    ))

# --- ToT (Tree-of-Thought) ---

async def run_tot_decompose_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("ToT", "Decomposing into decision points...", state)
    raw, _ = await services.call_llm(
        role="tot_decompose",
        system_prompt=phases.TOT_DECOMPOSE_SYSTEM,
        user_prompt=phases.tot_decompose_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except Exception:
        services.log("ToT", "Decompose phase failed JSON extraction, retrying...", state)
        raw, _ = await services.call_llm(
            role="tot_decompose",
            system_prompt="You are an analytical assistant. You MUST produce a valid JSON object ONLY. Do not include introductory text or markdown. Output JSON ONLY.",
            user_prompt=f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {phases.tot_decompose_prompt(state)}",
            state=state
        )
        data = extract_json(raw)
    state.tot_state["decision_points"] = coerce_records(
        data.get("decision_points"), "description"
    )
    state.tot_state["current_path"] = []

_JSON_ONLY_RETRY_SYSTEM = (
    "You are an analytical assistant. You MUST produce a valid JSON object ONLY. "
    "Do not include introductory text or markdown. Output JSON ONLY."
)


async def _tot_call(
    state: PipelineState, services: WorkflowServices, *,
    role: str, system: str, prompt: str, label: str,
) -> dict:
    raw, _ = await services.call_llm(
        role=role, system_prompt=system, user_prompt=prompt, state=state
    )
    try:
        return extract_json(raw)
    except Exception:
        services.log("ToT", f"{label} phase failed JSON extraction, retrying...", state)
        raw, _ = await services.call_llm(
            role=role,
            system_prompt=_JSON_ONLY_RETRY_SYSTEM,
            user_prompt=(
                f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {prompt}"
            ),
            state=state,
        )
        return extract_json(raw)


async def _tot_generate(state: PipelineState, services: WorkflowServices, dp: Any) -> list:
    data = await _tot_call(
        state, services, role="tot_generate", system=phases.TOT_GENERATE_SYSTEM,
        prompt=phases.tot_generate_prompt(state, dp), label="Generate",
    )
    return coerce_list(data.get("candidates"))


def _tot_ranked(data: dict) -> list[tuple[str, float | None]]:
    """The evaluated candidates, best score first.

    The code ranks by score; the model's best_candidate is used only when no
    candidate came back with a name, and then carries no score.
    """
    ranked = [
        (str(e["candidate"]), safe_float(e.get("score"), 0.0, 0.0, 10.0))
        for e in coerce_list(data.get("evaluations"))
        if isinstance(e, dict) and e.get("candidate")
    ]
    ranked.sort(key=lambda pair: pair[1], reverse=True)
    if not ranked and data.get("best_candidate"):
        return [(str(data["best_candidate"]), None)]
    return ranked


async def _tot_evaluate(
    state: PipelineState, services: WorkflowServices, candidates: list
) -> list[tuple[str, float | None]]:
    """Score one decision point's candidates; return them ranked."""
    data = await _tot_call(
        state, services, role="tot_evaluate", system=phases.TOT_EVALUATE_SYSTEM,
        prompt=phases.tot_evaluate_prompt(state, candidates), label="Evaluate",
    )
    state.tot_state.setdefault("evaluations", []).extend(coerce_list(data.get("evaluations")))
    state.tot_state["best_candidate"] = coerce_text(data.get("best_candidate"))
    return _tot_ranked(data)


def _next_decision_point(state: PipelineState) -> Any:
    dps = state.tot_state.get("decision_points", [])[:MAX_TOT_DEPTH]
    depth = len(state.tot_state.get("current_path", []))
    return dps[depth] if depth < len(dps) else None


async def run_tot_generate_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("ToT", "Generating candidate actions...", state)
    # Critical phase: an empty result must raise, or the run synthesizes an
    # empty path (require_survivors explains why a return is not enough).
    if not state.tot_state.get("decision_points"):
        raise PhaseError("ToT: no decision points to generate candidates for.",
                         phase=3, phase_name="Generate")
    current_dp = _next_decision_point(state)
    if current_dp is None:
        return
    candidates = await _tot_generate(state, services, current_dp)
    state.tot_state["current_candidates"] = candidates
    if not candidates:
        raise PhaseError("ToT: no candidate actions generated.", phase=3, phase_name="Generate")


async def run_tot_evaluate_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search the decision points depth-first, best score first, with backtracking.

    Each decision point gets a generate and evaluate round, up to MAX_TOT_DEPTH
    (FLOW-6). The highest-scoring candidate extends the path and the others are
    kept. When a level's best scores below TOT_BACKTRACK_BELOW, the path goes
    back to the deepest earlier level with an untried candidate and continues
    from it, at most MAX_TOT_BACKTRACKS times.
    """
    services.log("ToT", "Evaluating candidates...", state)
    candidates = state.tot_state.get("current_candidates", [])
    if not candidates:
        state.errors.append("ToT: No candidates to evaluate.")
        return
    state.tot_state["evaluations"] = []
    # Reset, not setdefault: a retried phase re-scores level 1 and must not stack on the old path.
    path: list[str] = []
    backtracks: list[dict] = []
    state.tot_state["current_path"], state.tot_state["backtracks"] = path, backtracks
    untried: list[list[tuple[str, float | None]]] = []  # per path level, best first
    # The phase timeout cancels the search, and Backtrack then presented the
    # partial path as the one the search chose. So the search stops before a
    # level that would not fit, and the flag stays set unless it ends by itself
    # (a cancel included). A level is a generate and an evaluate call: until one
    # has run, it is estimated at twice the opening evaluate.
    state.tot_state["search_incomplete"] = True
    started = _clock()
    ranked = await _tot_evaluate(state, services, candidates)
    budget = get_phase_timeout("Evaluate") * TOT_TIME_BUDGET_FRACTION
    estimate = 2 * (_clock() - started)
    durations: list[float] = []
    if not ranked:
        state.tot_state["search_incomplete"] = False
    while ranked:  # empty: no candidate chosen, expanding further would loop
        (choice, score), untried_here = ranked[0], ranked[1:]
        path.append(choice)
        untried.append(untried_here)
        weak = score is not None and score < TOT_BACKTRACK_BELOW
        if weak and len(backtracks) < MAX_TOT_BACKTRACKS:
            level = next((i for i in range(len(path) - 2, -1, -1) if untried[i]), None)
            if level is not None:
                backtracks.append({"level": level, "abandoned": path[level:], "score": score})
                services.log(
                    "ToT", f"Best score {score} is weak; backtracking to level {level + 1}.", state
                )
                ranked = untried[level]
                del path[level:]
                del untried[level:]
                continue
        dp = _next_decision_point(state)
        if dp is None:
            state.tot_state["search_incomplete"] = False
            break
        if not next_round_fits(durations or [estimate], _clock() - started, budget):
            services.log("ToT", "Stopping the search: the next level would not fit the "
                                "phase limit.", state)
            break
        level_started = _clock()
        candidates = await _tot_generate(state, services, dp)
        if not candidates:
            dp_id = dp.get("id", "?") if isinstance(dp, dict) else "?"
            state.errors.append(f"ToT: no candidates for decision point {dp_id}; stopping.")
            break
        ranked = await _tot_evaluate(state, services, candidates)
        durations.append(_clock() - level_started)
        # An empty ranking here ends the loop with decision points unsearched,
        # so search_incomplete stays True.

async def run_tot_backtrack_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("ToT", "Backtracking / finalizing path...", state)
    # The answer is the path the search chose; the model only explains it.
    path = [str(step) for step in coerce_list(state.tot_state.get("current_path"))]
    if not path:
        raise PhaseError("ToT: the search chose no path to finalize.",
                         phase=5, phase_name="Backtrack")
    raw, _ = await services.call_llm(
        role="tot_backtrack",
        system_prompt=phases.TOT_BACKTRACK_SYSTEM,
        user_prompt=phases.tot_backtrack_prompt(state),
        state=state
    )
    try:
        data = extract_json(raw)
    except Exception:
        services.log("ToT", "Backtrack phase failed JSON extraction, retrying...", state)
        raw, _ = await services.call_llm(
            role="tot_backtrack",
            system_prompt="You are an analytical assistant. You MUST produce a valid JSON object ONLY. Do not include introductory text or markdown. Output JSON ONLY.",
            user_prompt=f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {phases.tot_backtrack_prompt(state)}",
            state=state
        )
        data = extract_json(raw)
    state.tot_state["backtrack_decision"] = data.get("decision", "terminate")
    state.tot_state["final_path"] = path
    state.tot_state["tot_confidence"] = data.get("confidence", 0.0)
    explanation = str(data.get("explanation", "") or "")
    state.tot_state["path_explanation"] = explanation
    content = f"Tree-of-Thoughts searched path: {' → '.join(path)}"
    if state.tot_state.get("search_incomplete"):
        content += ("\n\nThe search was cut short (time limit or a failed level): "
                    "later decision points were not searched, so this path is partial.")
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=f"{content}\n\n{explanation}" if explanation else content,
        key_insights=[f"Decision: {data.get('decision', 'terminate')}"],
        model_used="unknown",
    ))

# --- PoT (Program-of-Thought) ---

async def run_pot_generate_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PoT", "Generating executable code...", state)
    raw, _ = await services.call_llm(
        role="pot_generate",
        system_prompt=phases.POT_GENERATE_SYSTEM,
        user_prompt=phases.pot_generate_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pot_state["code"] = coerce_text(data.get("code"))
    state.pot_state["explanation"] = coerce_text(data.get("explanation"))
    state.pot_state["expected_output_type"] = coerce_text(data.get("expected_output_type"))

async def _pot_run(state: PipelineState, executor: Any, code: str) -> Any:
    """Execute *code* once, record the result in pot_state and the audit trail."""
    # Audit trail: record the attempt before dispatch, so it's captured
    # even if the executor hangs or the host is killed mid-run.
    from reasoner.application.services.event_emission_service import get_event_emitter
    _emitter = get_event_emitter()
    if _emitter:
        _emitter.emit("CODE_EXECUTION_REQUESTED", phase_name="pot_execute", language="python")

    result = await executor.execute(code)
    pot = state.pot_state
    pot["execution_output"] = result.stdout
    pot["execution_success"] = result.success
    pot["execution_error"] = result.stderr or result.blocked_reason
    pot["execution_exit_code"] = result.exit_code
    pot["execution_timed_out"] = result.timed_out
    pot["execution_truncated"] = result.truncated
    pot["execution_blocked"] = result.blocked
    # A blocked run executed nothing, so there is no execution to cite.
    pot["execution_evidence_id"] = "" if result.blocked else f"pot_exec:{uuid.uuid4().hex}"

    # Audit trail: record the outcome — rejected (AST guard / disabled /
    # unhealthy sandbox, never contains code or output) vs. completed
    # (ran, success or runtime failure).
    if _emitter:
        if result.blocked:
            _emitter.emit("CODE_EXECUTION_REJECTED",
                          phase_name="pot_execute",
                          blocked_reason=result.blocked_reason)
        else:
            _emitter.emit("CODE_EXECUTION_COMPLETED",
                          phase_name="pot_execute",
                          exit_code=result.exit_code,
                          success=result.success,
                          duration_ms=result.duration_ms,
                          policy_version=result.policy_version)
    return result


async def run_pot_execute_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PoT", "Executing generated code...", state)
    code = state.pot_state.get("code", "")
    executor = getattr(services, "code_executor", None)
    if not code or executor is None:
        # Fail closed: a model simulating the run is not execution evidence.
        reason = "No code was generated" if not code else "No code executor available"
        state.errors.append(f"PoT: {reason}.")
        state.pot_state["execution_success"] = False
        state.pot_state["execution_blocked"] = True
        state.pot_state["execution_output"] = ""
        state.pot_state["execution_error"] = reason
        return

    started = _clock()
    result = await _pot_run(state, executor, code)
    outcome = "OK" if result.success else "failed"
    services.log("PoT", f"Execution {outcome}: {result.summary}", state)
    if result.blocked:
        state.errors.append(f"PoT: the code was not executed ({result.blocked_reason}).")
    if result.success or result.blocked or result.timed_out or not result.stderr:
        return

    # One repair: show the model its error, run the fixed code once. Only if
    # it can finish: the phase timeout would cancel it and lose the result.
    budget = get_phase_timeout("Execute")
    if not next_round_fits([POT_REPAIR_ESTIMATE_S], _clock() - started, budget):
        services.log("PoT", "No time left in the phase for a repair.", state)
        return
    services.log("PoT", "Asking the model to repair the code once.", state)
    try:
        raw, _ = await services.call_llm(
            role="pot_generate",
            system_prompt=phases.POT_GENERATE_SYSTEM,
            user_prompt=phases.pot_repair_prompt(state, code, result.stderr),
            state=state,
        )
        fixed = str(extract_json(raw).get("code", "") or "")
    except Exception as exc:
        degraded("pot.repair", None, exc=exc, state=state)
        return
    if not fixed:
        return
    original_error = result.stderr
    result = await _pot_run(state, executor, fixed)
    # After the run: a cancelled repair leaves the first run's code and output together.
    state.pot_state["repair"] = {"original_code": code, "original_error": original_error}
    state.pot_state["code"] = fixed
    outcome = "OK" if result.success else "failed"
    services.log("PoT", f"Repaired code {outcome}: {result.summary}", state)


async def run_pot_synthesis_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Synthesis, then link the execution record to the solution.

    The link needs state.final_solution, which only Synthesis creates; doing it
    in Execute meant it never happened on a fresh run.
    """
    await run_synthesis_phase(state, services)
    evidence_id = state.pot_state.get("execution_evidence_id")
    if not evidence_id or state.final_solution is None:
        return
    try:
        from reasoner.application.services.evidence_service import attach_execution_evidence
        state.final_solution.evidence = attach_execution_evidence(
            state.final_solution.evidence, evidence_id
        )
    except Exception as exc:
        # The execution record is the evidence behind a PoT claim. Losing
        # it leaves the claim asserted rather than demonstrated, with no
        # trace that the demonstration was dropped.
        degraded("pot.attach_execution_evidence", None, exc=exc, state=state)

async def run_pot_interpret_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PoT", "Interpreting execution results...", state)
    if not state.pot_state.get("execution_success", False):
        services.log("PoT", "Skipping interpretation — execution did not succeed.", state)
        # Synthesis reads this; it must not present the program's answer as computed.
        state.pot_state["interpretation"] = (
            "The code was NOT executed ("
            + str(state.pot_state.get("execution_error") or "execution blocked")
            + "). Any result attributed to it is unverified."
            if state.pot_state.get("execution_blocked")
            else "Execution failed; no results to interpret."
        )
        state.pot_state["computed_answer"] = ""
        state.pot_state["caveats"] = []
        return
    raw, _ = await services.call_llm(
        role="pot_interpret",
        system_prompt=phases.POT_INTERPRET_SYSTEM,
        user_prompt=phases.pot_interpret_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.pot_state["interpretation"] = coerce_text(data.get("interpretation"))
    # A computed answer is often a number; 0 must stay "0" (audit 4, finding 5).
    answer = data.get("answer")
    state.pot_state["computed_answer"] = "" if answer is None else str(answer)
    state.pot_state["caveats"] = coerce_list(data.get("caveats"))
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=state.pot_state.get("computed_answer", ""),
        key_insights=state.pot_state.get("caveats", []),
        model_used="unknown",
    ))

# --- Self-Discover ---

def _sd_known_modules(selected: Any) -> tuple[list[dict], list[str]]:
    """The selected modules found in the inventory, and the names that are not."""
    known, unknown = [], []
    for item in coerce_list(selected):
        entry = dict(item) if isinstance(item, dict) else {"module": item}
        raw_name = str(entry.get("module", ""))
        # The inventory is shown as "- name: text"; a reply may copy the whole line.
        bare = raw_name.strip().lstrip("-").split(":", 1)[0]
        name = bare.strip().lower().replace(" ", "_").replace("-", "_")
        if name in phases.SD_REASONING_MODULES:
            description = phases.SD_REASONING_MODULES[name]
            known.append({**entry, "module": name, "description": description})
        else:
            unknown.append(raw_name)
    return known, unknown


def _sd_modules(state: PipelineState, services: WorkflowServices) -> list[dict]:
    """The selected modules, or the default set when Select failed or chose none."""
    sd = state.self_discover_state
    if not sd.get("selected_modules"):
        sd["selected_modules"] = [
            {"module": name, "description": phases.SD_REASONING_MODULES[name], "order": i}
            for i, name in enumerate(phases.SD_DEFAULT_MODULES, 1)
        ]
        sd.setdefault("fallbacks", []).append("select: default module set")
        state.errors.append("Self-Discover: no reasoning modules selected; using the default set.")
        services.log("SELF-DISCOVER", "No modules selected; using the default set.", state)
    return sd["selected_modules"]


async def run_sd_select_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SELF-DISCOVER", "Selecting reasoning modules...", state)
    raw, _ = await services.call_llm(
        role="sd_select",
        system_prompt=phases.SD_SELECT_SYSTEM,
        user_prompt=phases.sd_select_prompt(state),
        state=state
    )
    data = extract_json(raw)
    known, unknown = _sd_known_modules(data.get("selected_modules"))
    state.self_discover_state["selected_modules"] = known
    state.self_discover_state["composition_strategy"] = coerce_text(
        data.get("composition_strategy")
    )
    if unknown:
        state.self_discover_state["unknown_modules"] = unknown
        services.log("SELF-DISCOVER", f"Dropped modules not in the inventory: {unknown}", state)

async def run_sd_adapt_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SELF-DISCOVER", "Adapting modules to problem...", state)
    _sd_modules(state, services)
    raw, _ = await services.call_llm(
        role="sd_adapt",
        system_prompt=phases.SD_ADAPT_SYSTEM,
        user_prompt=phases.sd_adapt_prompt(state),
        state=state
    )
    data = extract_json(raw)
    state.self_discover_state["adapted_modules"] = coerce_list(data.get("adapted_modules"))

async def run_sd_implement_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SELF-DISCOVER", "Implementing adapted reasoning pipeline...", state)
    sd = state.self_discover_state
    modules = _sd_modules(state, services)
    if not sd.get("adapted_modules"):
        # Adapt failed or returned nothing: run the modules as the paper states them.
        sd["adapted_modules"] = [
            {"module": m.get("module", ""), "instruction": m.get("description", "")}
            for m in modules
        ]
        sd.setdefault("fallbacks", []).append("adapt: unadapted module text")
        services.log("SELF-DISCOVER", "No adapted modules; using the module text as is.", state)
    prompt = phases.sd_implement_prompt(state)
    raw, model = await services.call_llm(
        role="sd_implement",
        system_prompt=phases.SD_IMPLEMENT_SYSTEM,
        user_prompt=prompt,
        state=state
    )
    # Retry on a non-JSON reply as well as an empty one, as _tot_call does:
    # extract_json raises on the first, so the critical phase failed unretried.
    try:
        data = extract_json(raw)
    except Exception:
        data = None
    if not data:
        services.log("SELF-DISCOVER", "Implement phase failed JSON extraction, retrying...", state)
        raw, model = await services.call_llm(
            role="sd_implement",
            system_prompt=_JSON_ONLY_RETRY_SYSTEM,
            user_prompt=(
                f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {prompt}"
            ),
            state=state
        )
        data = extract_json(raw)

    if not str(data.get("final_answer") or "").strip():
        raise PhaseError(
            "Self-Discover: the final answer is empty.", phase=4, phase_name="Implement"
        )
    state.self_discover_state["module_outputs"] = coerce_list(data.get("module_outputs"))
    state.self_discover_state["final_answer"] = coerce_text(data.get("final_answer"))
    state.self_discover_state["module_attribution"] = data.get("module_attribution", {})
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=str(state.self_discover_state.get("final_answer") or ""),
        key_insights=[m.get("output", "") for m in state.self_discover_state.get("module_outputs", []) if isinstance(m, dict)],
        model_used=str((model or {}).get("model", "")),  # call_llm returns its meta dict (FLOW-11)
    ))

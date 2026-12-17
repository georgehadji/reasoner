"""Delphi phase logic."""

from __future__ import annotations

import asyncio
import logging
import statistics
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.domain.pipeline_state import PipelineState
from reasoner.parsing import ParseError, extract_json

logger = logging.getLogger(__name__)

# Rounds 1 and 2 always run; one more runs only when round 2 has not converged.
DELPHI_MAX_ROUNDS = 3
_EXPERT_ROLES = ("expert_1", "expert_2", "expert_3", "expert_4")


def _latest_round(state: PipelineState) -> tuple[int, list[dict]]:
    """The newest round that produced estimates, and those estimates."""
    for n in range(DELPHI_MAX_ROUNDS, 0, -1):
        estimates = state.delphi_state.get(f"round_{n}_estimates")
        if estimates:
            return n, estimates
    return 1, []


def _value(estimate: dict) -> Any:
    """The numeric estimate of a round-1 (estimate_value) or revision (revised_estimate) answer."""
    return estimate.get("revised_estimate", estimate.get("estimate_value"))


def _as_bool(value: Any) -> bool:
    """An LLM's yes/no as a real bool.

    The convergence prompt used to ask for `"converged": "<true|false>"` -- a
    quoted string -- and the result was tested for truthiness, so a model that
    answered "false" read as converged and the dissent phase was skipped.
    Only an explicit yes counts: anything unrecognised is not converged, which
    costs one dissent call rather than silently dropping the minority view.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes")
    return False

async def run_delphi_round1_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DELPHI", "Round 1: Independent expert estimates...", state)
    tasks = [
        services.call_llm(
            role=f"expert_{i+1}",
            system_prompt=phases.DELPHI_EXPERT_SYSTEM,
            user_prompt=phases.delphi_round1_prompt(state, expert_num=i+1),
            state=state
        )
        for i in range(4)
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    estimates = []
    failures: list[str] = []
    causes: list[BaseException] = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            causes.append(result)
            state.errors.append(f"Delphi: Expert {i+1} Round 1 failed: {result}")
            failures.append(state.errors[-1])
            continue
        raw, _ = result
        try:
            data = extract_json(raw)
        except ParseError as e:
            state.errors.append(f"Delphi: Expert {i+1} Round 1 parse error: {e}")
            failures.append(state.errors[-1])
            continue
        if not isinstance(data, dict):
            state.errors.append(f"Delphi: Expert {i+1} Round 1 returned non-dict, skipping.")
            continue
        # extract_json("") is {}: an empty reply must not count as an estimate
        # (audit 4, finding 7).
        if data.get("estimate_value") is None and not str(data.get("estimate_label") or "").strip():
            msg = f"Delphi: Expert {i+1} Round 1 returned no estimate."
            state.errors.append(msg)
            failures.append(msg)
            continue
        data["expert_id"] = f"expert_{i+1}"
        estimates.append(data)
    state.delphi_state["round_1_estimates"] = estimates
    require_survivors(
        estimates, failures, phase=2, phase_name="Round 1 Estimates", causes=causes
    )

async def run_delphi_aggregation_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Aggregate round 1 estimates: compute median, IQR, identify outlier."""
    services.log("DELPHI", "Aggregating expert estimates...", state)
    estimates = state.delphi_state.get("round_1_estimates", [])
    if not estimates:
        state.errors.append("Delphi: No estimates to aggregate.")
        return
    # Extract numeric values
    values = []
    for e in estimates:
        val = e.get("estimate_value")
        if isinstance(val, (int, float)):
            values.append(val)
    if len(values) >= 2:
        values_sorted = sorted(values)
        n = len(values_sorted)
        mid = n // 2
        median = (values_sorted[mid-1] + values_sorted[mid]) / 2 if n % 2 == 0 else float(values_sorted[mid])
        # Index picks values_sorted[n//4] missed a low outlier among 4 experts.
        # Two experts: the full range, as before (interpolation would halve it).
        q1, _, q3 = (
            statistics.quantiles(values, n=4, method="inclusive")
            if n > 2 else (values_sorted[0], None, values_sorted[-1])
        )
        iqr = q3 - q1
        # Identify outlier (furthest from median)
        outlier_id = None
        max_dist = -1.0
        for e in estimates:
            val = e.get("estimate_value")
            if isinstance(val, (int, float)):
                dist = abs(val - median)
                if dist > max_dist:
                    max_dist = dist
                    outlier_id = e.get("expert_id")
        state.delphi_state["aggregated_stats"] = {
            "median": median,
            "q1": q1,
            "q3": q3,
            "iqr": iqr,
            "outlier_expert": outlier_id,
            "outlier_distance": max_dist if max_dist >= 0 else None,
            "n_estimates": len(values),
        }
    else:
        # Fallback: use LLM to aggregate qualitative estimates
        raw, _ = await services.call_llm(
            role="synthesis",
            system_prompt=phases.DELPHI_AGGREGATION_SYSTEM,
            user_prompt=phases.delphi_aggregation_prompt(state),
            state=state
        )
        data = extract_json(raw)
        state.delphi_state["aggregated_stats"] = data

async def _run_revision_round(
    state: PipelineState, services: WorkflowServices, round_num: int
) -> None:
    estimates = state.delphi_state.get(f"round_{round_num - 1}_estimates", [])
    # Iterate actual expert IDs to handle any earlier-round failures correctly
    expert_ids = [e.get("expert_id", f"expert_{i+1}") for i, e in enumerate(estimates)]
    tasks = [
        services.call_llm(
            role=eid,
            system_prompt=phases.DELPHI_REVISION_SYSTEM,
            user_prompt=phases.delphi_round2_prompt(state, expert_id=eid, round_num=round_num),
            state=state
        )
        for eid in expert_ids
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    revised = []
    for eid, result in zip(expert_ids, results, strict=True):
        if isinstance(result, Exception):
            state.errors.append(f"Delphi: {eid} Round {round_num} failed: {result}")
            continue
        raw, _ = result
        try:
            data = extract_json(raw)
        except ParseError as e:
            state.errors.append(f"Delphi: {eid} Round {round_num} parse error: {e}")
            continue
        if not isinstance(data, dict):
            state.errors.append(f"Delphi: {eid} Round {round_num} returned non-dict, skipping.")
            continue
        # An answer in the round-1 shape is still an answer: _value and
        # _anonymous_view read both shapes.
        label = str(data.get("revised_label") or data.get("estimate_label") or "").strip()
        if _value(data) is None and not label:
            state.errors.append(f"Delphi: {eid} Round {round_num} returned no estimate.")
            continue
        data["expert_id"] = eid
        revised.append(data)
    state.delphi_state[f"round_{round_num}_estimates"] = revised

async def run_delphi_round2_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DELPHI", "Round 2: Experts revise with anonymous aggregate...", state)
    await _run_revision_round(state, services, 2)

async def run_delphi_round3_phase(state: PipelineState, services: WorkflowServices) -> None:
    """One more revision round when round 2 did not converge, then a re-check."""
    if state.delphi_state.get("converged", False):
        services.log("DELPHI", "Panel converged — no further round.", state)
        return
    if not state.delphi_state.get("round_2_estimates"):
        # No round-2 answers to revise; a re-check would pay for an empty list.
        services.log("DELPHI", "No round 2 estimates — no further round.", state)
        return
    services.log("DELPHI", f"Round {DELPHI_MAX_ROUNDS}: not converged, revising again...", state)
    await _run_revision_round(state, services, DELPHI_MAX_ROUNDS)
    await run_delphi_convergence_phase(state, services)

async def run_delphi_convergence_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("DELPHI", "Checking convergence...", state)
    # The latest revision round; round 1 is independent by design, never checked.
    round_num = max(_latest_round(state)[0], 2)
    estimates = state.delphi_state.get(f"round_{round_num}_estimates", [])
    # A panel that lost experts between rounds agrees only because the dissenters
    # dropped out, so it is not a consensus (method audit 4, finding 8).
    panel = len(state.delphi_state.get("round_1_estimates", []))
    reason = (
        f"Delphi: round {round_num} has {len(estimates)} of {panel} estimates; "
        "no quorum, not converged."
    )
    if not estimates:
        state.errors.append(reason)
        state.delphi_state["converged"] = False
        state.delphi_state["consensus"] = {"converged": False, "round": round_num, "reason": reason}
        return
    values = [v for e in estimates if isinstance(v := _value(e), (int, float))]
    if len(values) >= 2:
        values_sorted = sorted(values)
        n = len(values_sorted)
        mid = n // 2
        median = (values_sorted[mid-1] + values_sorted[mid]) / 2 if n % 2 == 0 else float(values_sorted[mid])
        # Index picks values_sorted[n//4] missed a low outlier among 4 experts.
        # Two experts: the full range, as before (interpolation would halve it).
        q1, _, q3 = (
            statistics.quantiles(values, n=4, method="inclusive")
            if n > 2 else (values_sorted[0], None, values_sorted[-1])
        )
        iqr = q3 - q1
        # Converged if IQR < 20% of |median| (or median is 0 and IQR is 0)
        converged = (iqr / abs(median) < 0.2) if median != 0 else (iqr == 0)
        state.delphi_state["converged"] = converged
        state.delphi_state["consensus"] = {
            "median": median,
            "iqr": iqr,
            "converged": converged,
            "round": round_num,
        }
    else:
        # Qualitative convergence via LLM
        raw, _ = await services.call_llm(
            role="synthesis",
            system_prompt=phases.DELPHI_CONVERGENCE_SYSTEM,
            user_prompt=phases.delphi_convergence_prompt(state, round_num),
            state=state
        )
        data = extract_json(raw)
        converged = _as_bool(data.get("converged"))
        data["converged"] = converged  # synthesis and the UI read the dict too
        data["round"] = round_num
        state.delphi_state["converged"] = converged
        state.delphi_state["consensus"] = data
    if len(estimates) < panel:
        # The stats stay: the next round's prompt and the dissent read them.
        state.errors.append(reason)
        state.delphi_state["converged"] = False
        state.delphi_state["consensus"].update(converged=False, reason=reason)

async def run_delphi_dissent_phase(state: PipelineState, services: WorkflowServices) -> None:
    # The skip used to live in DelphiFlow.execute(), which only the CLI called,
    # so the web path paid for this LLM call on every run including converged
    # ones. delphi.py already documented the intent -- "the phase itself can
    # skip if converged" -- it just was not implemented here.
    if state.delphi_state.get("converged", False):
        services.log("DELPHI", "Panel converged — skipping dissent capture.", state)
        return

    services.log("DELPHI", "Capturing minority dissent...", state)
    # The outlier of the latest round, not of round 1: experts revise, and the
    # round-1 outlier may since have joined the consensus.
    _, latest = _latest_round(state)
    median = state.delphi_state.get("consensus", {}).get("median")
    numeric = [e for e in latest if isinstance(_value(e), (int, float))]
    distance = None
    if isinstance(median, (int, float)) and numeric:
        outlier = max(numeric, key=lambda e: abs(_value(e) - median))
        distance = abs(_value(outlier) - median)
    else:
        # Qualitative: only the round-1 aggregation names an outlier; use that
        # expert's latest answer.
        oid = state.delphi_state.get("aggregated_stats", {}).get("outlier_expert")
        outlier = next((e for e in latest if e.get("expert_id") == oid), None)
        if outlier is None:
            # No outlier named, or it gave no answer in the latest round: nothing
            # to ask about. A skip, not an error.
            why = f"{oid} has no answer in the last round" if oid else "no outlier was named"
            services.log("DELPHI", f"Dissent skipped: {why}.", state)
            return
    role = outlier.get("expert_id") if outlier.get("expert_id") in _EXPERT_ROLES else "expert_1"
    raw, _ = await services.call_llm(
        role=role,
        system_prompt=phases.DELPHI_DISSENT_SYSTEM,
        user_prompt=phases.delphi_dissent_prompt(state, outlier, distance),
        state=state
    )
    data = extract_json(raw)
    state.delphi_state["dissent"] = data

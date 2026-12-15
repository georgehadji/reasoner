from __future__ import annotations

import json

from reasoner.core.constants import JSON_ONLY_FOOTER
from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    get_language_instruction,
)

DELPHI_EXPERT_SYSTEM = (
    "You are an independent expert forecaster. Make your estimate without knowing what other experts think. "
    "Be specific and provide a numeric estimate where possible. " + JSON_ONLY_FOOTER
)

def delphi_round1_prompt(state: PipelineState, expert_num: int) -> str:
    decomp = state.decomposition or {}
    if isinstance(decomp, dict):
        sub_problems = [step.get("action", "") for step in decomp.get("causal_chain", [])]
    else:
        sub_problems = [sp.description for sp in (decomp.sub_problems if decomp else [])]
    return (
        f'{get_language_instruction(state)}\n\n'
        f'You are Expert {expert_num} of 4 independent forecasters.\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Sub-problems:\n{_wrap_external_content(json.dumps(sub_problems, indent=2))}\n\n'
        f'Provide your independent estimate/forecast. If numeric, provide a specific number. '
        f'Explain your reasoning. Do NOT anchor to any consensus — you are working independently.\n\n'
        f'Output JSON: {{"estimate_value": <number or null if qualitative>, '
        f'"estimate_label": "<your estimate in words>", '
        f'"confidence": "high|medium|low", '
        f'"key_assumptions": ["<assumption>"], '
        f'"reasoning": "<why you believe this>"}}'
    )

DELPHI_AGGREGATION_SYSTEM = (
    "You are a statistical aggregator. Combine expert estimates into a summary with median, IQR, and outlier identification. "
    "Be objective. Output ONLY valid JSON."
)

def delphi_aggregation_prompt(state: PipelineState) -> str:
    estimates = state.delphi_state.get("round_1_estimates", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Expert estimates (anonymous — do not reveal which expert said what in outputs):\n'
        f'{_wrap_external_content(json.dumps(estimates, indent=2))}\n\n'
        f'Aggregate these estimates. Identify: the central tendency (median or modal theme), '
        f'the spread (range or IQR), and which estimate is most different from the others.\n\n'
        f'Output JSON: {{"median": null, "iqr": null, '
        f'"central_theme": "<qualitative central estimate>", '
        f'"spread": "<qualitative description of disagreement>", '
        f'"outlier_expert": "<expert_1|expert_2|expert_3|expert_4>", '
        f'"outlier_reasoning": "<why this estimate is an outlier>"}}'
    )

DELPHI_REVISION_SYSTEM = (
    "You are an expert revising your estimate after seeing anonymous aggregated results. "
    "You may revise toward consensus or defend your original position with reasoning. " + JSON_ONLY_FOOTER
)

def _first_present(stats: dict, *keys: str) -> object:
    """The first of *keys* whose value is not None, else ``"unknown"``.

    A qualitative panel's stats carry ``"median": null`` next to the real
    ``central_theme``; ``dict.get(key, default)`` returned the None and the
    prompt said "Median: None" (audit 4, finding 19).
    """
    return next((stats[k] for k in keys if stats.get(k) is not None), "unknown")

def _anonymous_view(estimate: dict) -> dict:
    """One expert's estimate and reasoning from any round, without the expert id.

    Round 1 answers use estimate_*/reasoning; revision rounds use
    revised_*/rationale.
    """
    label = estimate.get("revised_label") or estimate.get("estimate_label")
    value = estimate.get("revised_estimate", estimate.get("estimate_value"))
    return {
        "estimate": label or value,
        "reasoning": estimate.get("rationale") or estimate.get("reasoning", ""),
    }

def delphi_round2_prompt(state: PipelineState, expert_id: str, round_num: int = 2) -> str:
    """The revision prompt for round *round_num* (2 or 3), built from the round before it."""
    # Round 2 sees the round-1 aggregate; round 3 sees the round-2 convergence check.
    stats = state.delphi_state.get("aggregated_stats" if round_num == 2 else "consensus", {})
    previous = state.delphi_state.get(f"round_{round_num - 1}_estimates", [])
    original = next((e for e in previous if e.get("expert_id") == expert_id), {})
    others = [_anonymous_view(e) for e in previous if e.get("expert_id") != expert_id]
    median = _first_present(stats, "median", "central_theme", "consensus_label")
    spread = _first_present(stats, "iqr", "spread", "remaining_disagreement")
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'You are {expert_id}. You previously estimated:\n'
        f'{_wrap_external_content(json.dumps(_anonymous_view(original), indent=2))}\n\n'
        f'Anonymous group statistics:\n'
        f'- Median: {_wrap_external_content(str(median))}\n'
        f'- Spread (IQR): {_wrap_external_content(str(spread))}\n\n'
        f'The other experts\' estimates and reasoning (anonymous):\n'
        f'{_wrap_external_content(json.dumps(others, indent=2))}\n\n'
        f'Weigh their reasoning, not only the median. '
        f'Do you revise your estimate, or do you defend your original position?\n\n'
        f'Output JSON: {{"revised_estimate": <number or null>, '
        f'"revised_label": "<your revised estimate in words>", '
        f'"position": "revised|maintained", '
        f'"rationale": "<why you revised or maintained>", '
        f'"remaining_uncertainty": "<what would change your estimate>"}}'
    )

DELPHI_CONVERGENCE_SYSTEM = (
    "You are a Delphi facilitator checking if expert estimates have converged to consensus. " + JSON_ONLY_FOOTER
)

def delphi_convergence_prompt(state: PipelineState, round_num: int = 2) -> str:
    estimates = state.delphi_state.get(f"round_{round_num}_estimates", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Round {round_num} estimates:\n'
        f'{_wrap_external_content(json.dumps(estimates, indent=2))}\n\n'
        f'Have the experts converged to a consensus? '
        f'Convergence means the estimates are close enough to support a single recommendation.\n\n'
        f'Output JSON: {{"converged": <true or false, a JSON boolean, not a string>, '
        f'"consensus_label": "<the converged estimate if converged>", '
        f'"remaining_disagreement": "<what experts still disagree on>", '
        f'"convergence_quality": "strong|moderate|weak"}}'
    )

DELPHI_DISSENT_SYSTEM = (
    "You are the outlier expert. Document your dissenting rationale explicitly and professionally. "
    "Explain what the consensus is missing. Output ONLY valid JSON."
)

def delphi_dissent_prompt(
    state: PipelineState, outlier: dict | None = None, distance: float | None = None
) -> str:
    """*outlier* is the dissenter's latest-round answer; *distance* its gap to the median."""
    consensus = state.delphi_state.get("consensus", {})
    group = _first_present(consensus, "median", "consensus_label")
    gap = '' if distance is None else (
        f'Your estimate differs from the group median by: {distance} units.\n'
    )
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Group consensus: '
        f'{_wrap_external_content(str(group))}\n'
        f'Your latest estimate and reasoning:\n'
        f'{_wrap_external_content(json.dumps(_anonymous_view(outlier or {}), indent=2))}\n'
        f'{gap}\n'
        f'As the outlier expert, document your dissenting rationale. '
        f'What does the consensus miss? What evidence supports your position?\n\n'
        f'Output JSON: {{"dissenting_estimate": "<your position>", '
        f'"what_consensus_misses": ["<missing factor>"], '
        f'"evidence_for_dissent": ["<evidence>"], '
        f'"conditions_for_revision": "<what would change your mind>", '
        f'"minority_report": "<1-2 sentence professional dissent statement>"}}'
    )

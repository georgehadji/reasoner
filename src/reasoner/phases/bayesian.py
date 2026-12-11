from __future__ import annotations

import json

from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._shared import (
    _wrap_external_content,
    _wrap_user_input,
    build_web_sources_block,
    get_language_instruction,
)

BAYESIAN_PRIOR_SYSTEM = "You are an analytical assistant. Elicit prior probability distributions over competing hypotheses. Be explicit about uncertainty. Output ONLY valid JSON."

def bayesian_prior_prompt(state: PipelineState) -> str:
    decomp = state.decomposition or {}
    if isinstance(decomp, dict):
        sub_problems = [step.get("action", "") for step in decomp.get("causal_chain", [])]
    else:
        sub_problems = [sp.description for sp in (decomp.sub_problems if decomp else [])]
    web_context = build_web_sources_block(
        state,
        heading="Real-world base rates and data",
        trailer="Ground your priors in these base rates where they apply.",
    )
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Sub-problems:\n{_wrap_external_content(json.dumps(sub_problems, indent=2))}\n\n'
        f'{web_context}'
        f'Identify 2-4 competing hypotheses that could explain or solve this problem. '
        f'Assign prior probability P(H) to each (must sum to approximately 1.0). '
        f'Explain your reasoning for each prior.\n\n'
        f'Output JSON: {{"hypotheses": [{{"id": "H1", "statement": "<hypothesis>", '
        f'"prior_probability": 0.4, "reasoning": "<why this prior>"}}]}}'
    )

BAYESIAN_LIKELIHOOD_SYSTEM = "You are an analytical assistant. For each hypothesis, assess the likelihood of key observations. Output ONLY valid JSON."

def bayesian_likelihood_prompt(state: PipelineState) -> str:
    hypotheses = state.bayesian_state.get("hypotheses_with_priors", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Problem: {_wrap_user_input(state.problem)}\n\n'
        f'Hypotheses:\n{_wrap_external_content(json.dumps(hypotheses, indent=2))}\n\n'
        f'Identify 3-5 key observations or pieces of evidence relevant to this problem. '
        f'For each observation, assess P(E|H) and P(E|not-H) for each hypothesis.\n\n'
        f'Output JSON: {{"observations": ["<obs 1>"], "likelihoods": [{{"observation": "<obs>", '
        f'"hypothesis_id": "H1", "p_e_given_h": 0.8, "p_e_given_not_h": 0.2, '
        f'"reasoning": "<why>"}}]}}'
    )

BAYESIAN_POSTERIOR_SYSTEM = "You are an analytical assistant. Interpret posterior probabilities that were computed from stated priors and likelihoods. Do not recompute them. Output ONLY valid JSON."

def bayesian_posterior_prompt(state: PipelineState) -> str:
    hypotheses = state.bayesian_state.get("hypotheses_with_priors", [])
    likelihoods = state.bayesian_state.get("evidence_likelihoods", [])
    computed = state.bayesian_state.get("computed_posteriors", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Priors:\n{_wrap_external_content(json.dumps(hypotheses, indent=2))}\n\n'
        f'Likelihoods:\n{_wrap_external_content(json.dumps(likelihoods, indent=2))}\n\n'
        f'Posteriors computed in code with Bayes rule, P(H|E) = P(E|H)P(H) / '
        f'(P(E|H)P(H) + P(E|not-H)(1-P(H))), applied once per observation and '
        f'normalised across hypotheses when every one could be computed '
        f'(null means it could not be computed):\n'
        f'{_wrap_external_content(json.dumps(computed, indent=2))}\n\n'
        f'Explain how the evidence moved each hypothesis from its prior to this posterior. '
        f'Copy each computed posterior into posterior_probability unchanged. Only where '
        f'the computed posterior is null, give your own estimate.\n\n'
        f'Output JSON: {{"posteriors": [{{"hypothesis_id": "H1", "posterior_probability": 0.75, '
        f'"explanation": "<how evidence updated belief>"}}], '
        f'"most_probable": "H1"}}'
    )

BAYESIAN_SENSITIVITY_SYSTEM = "You are an analytical assistant. Test which prior assumptions most change the posterior if they are wrong. Output ONLY valid JSON."

def bayesian_sensitivity_prompt(state: PipelineState) -> str:
    hypotheses = state.bayesian_state.get("hypotheses_with_priors", [])
    posteriors = state.bayesian_state.get("posteriors", [])
    return (
        f'{get_language_instruction(state)}\n\n'
        f'Priors:\n{_wrap_external_content(json.dumps(hypotheses, indent=2))}\n\n'
        f'Posteriors:\n{_wrap_external_content(json.dumps(posteriors, indent=2))}\n\n'
        f'For each major prior assumption, assess: if this prior were very different, '
        f'how much would the posterior change? Which assumption is most critical?\n\n'
        f'Output JSON: {{"sensitivity_analysis": [{{"assumption": "<prior assumption>", '
        f'"if_wrong": "<alternative>", "posterior_shift": "small|medium|large", '
        f'"importance": "critical|high|medium"}}], '
        f'"most_sensitive_assumption": "<which assumption>"}}'
    )

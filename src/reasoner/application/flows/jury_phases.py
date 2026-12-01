"""Jury phase logic."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.domain.core_types import (
    CriticDimensionScore,
    CriticScore,
    GenerationCandidate,
    MetaEvaluation,
    VerificationResult,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import ClaimLabel
from reasoner.parsing import coerce_list, extract_json, safe_float

logger = logging.getLogger(__name__)


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}

def _create_generation_candidate(data: dict[str, Any] | str | list[Any], generator_id: str, model_used: str) -> GenerationCandidate:
    """Factory to safely instantiate GenerationCandidate from potentially malformed LLM response data."""
    # Ensure data is a dict
    if not isinstance(data, dict):
        # If it's a string that contains JSON, try parsing it
        if isinstance(data, str):
            try:
                data = extract_json(data)
            except Exception:
                data = {}
        else:
            data = {}

    # 1. Handle potential wrapping in 'results' key
    if "results" in data and isinstance(data["results"], list) and len(data["results"]) > 0:
        data = data["results"][0]
    if not isinstance(data, dict):
        data = {}

    # safe_float and coerce_list: "confidence": "high" or "key_claims": null
    # discarded the whole paid generation (audit 8, WS2-7).
    return GenerationCandidate(
        generator_id=generator_id,
        model_used=model_used,
        solution=str(data.get("solution", "")),
        confidence=safe_float(data.get("confidence"), 0.0, 0.0, 1.0),
        key_claims=[str(c) for c in coerce_list(data.get("key_claims"))],
        approach_summary=str(data.get("approach_summary", ""))
    )

# Routing roles, read by tests/unit/test_flow_roles_are_routed.py: every jury
# preset must route each one, or it runs on the primary model (FLOW-2).
JURY_GENERATOR_ROLES: tuple[str, ...] = ("generator_1", "generator_2", "generator_3")
JURY_CRITIC_ROLES: tuple[str, ...] = ("critic_1", "critic_2", "critic_3")
JURY_PANEL_CRITIC_ROLE = "panel_critic"

async def run_jury_generate_phase(state: PipelineState, services: WorkflowServices, gen_roles: list[str] | None = None) -> None:
    services.log("JURY", "Generating independent solutions...", state)

    if not gen_roles:
        gen_roles = list(JURY_GENERATOR_ROLES)

    async def _get_generator(gen_id: str):
        raw, meta = await services.call_llm(
            role=gen_id,
            system_prompt=phases.JURY_GENERATOR_SYSTEM,
            user_prompt=phases.jury_generator_prompt(state, gen_id),
            state=state
        )
        data = extract_json(raw)

        # Rescue loop: If data is empty or malformed (empty dict after extraction), try one more time
        if not data:
            services.log("JURY", f"Generator {gen_id} failed JSON extraction, retrying...", state)
            raw, meta = await services.call_llm(
                role=gen_id,
                system_prompt="You are an analytical assistant. You MUST produce a valid JSON object ONLY. Do not include introductory text or markdown. Output JSON ONLY.",
                user_prompt=f"Previous attempt failed JSON parsing. Please re-generate the JSON for: {phases.jury_generator_prompt(state, gen_id)}",
                state=state
            )
            data = extract_json(raw)

        # call_llm returns its metadata dict, not a model name (FLOW-11).
        return _create_generation_candidate(data, gen_id, str((meta or {}).get("model", "")))

    tasks = [_get_generator(role) for role in gen_roles]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures: list[str] = []
    causes: list[BaseException] = []
    for i, r in enumerate(results):
        if isinstance(r, Exception):
            causes.append(r)
            role = gen_roles[i]
            msg = f"Jury generator '{role}' failed: {r}"
            services.log("JURY", msg, state)
            state.errors.append(msg)
            failures.append(msg)
        else:
            state.generation_candidates.append(r)
    require_survivors(
        state.generation_candidates, failures, phase=2, phase_name="Generation Pool", causes=causes
    )

async def run_jury_critique_phase(state: PipelineState, services: WorkflowServices, critic_roles: list[str] | None = None, batch_critique: bool = False) -> None:
    services.log("JURY_CRITIQUE", "Jury critiquing candidates...", state)

    async def _get_jury_critique(critic_id: str):
        raw, meta = await services.call_llm(
            role=critic_id,
            system_prompt=phases.JURY_CRITIC_SYSTEM,
            user_prompt=phases.jury_critic_prompt(state),
            state=state
        )
        data = extract_json(raw)
        # Instantiate nested CriticDimensionScore objects
        candidate_scores = {}
        for gen_id, dims in (data.get('candidate_scores') or {}).items():
            if not isinstance(dims, dict):
                continue
            candidate_scores[gen_id] = CriticDimensionScore(
                factuality=safe_float(dims.get('factuality')),
                reasoning=safe_float(dims.get('reasoning')),
                completeness=safe_float(dims.get('completeness')),
                helpfulness=safe_float(dims.get('helpfulness')),
                confidence_vs_accuracy_penalty=safe_float(dims.get('confidence_vs_accuracy_penalty'))
            )
        # Built field by field: CriticScore(**data) raised on any key the model
        # added and on the critic_model it never sends, so every critic failed.
        return CriticScore(
            critic_id=critic_id,
            critic_model=str((meta or {}).get("model", "")),
            candidate_scores=candidate_scores,
            ranking=[str(r) for r in coerce_list(data.get("ranking"))],
            dissenting_note=str(data.get("dissenting_note") or ""),
        )

    if batch_critique:
        services.log("JURY_CRITIQUE", "Running batch critique (single panel critic)...", state)
        try:
            panel_score = await _get_jury_critique(JURY_PANEL_CRITIC_ROLE)
            state.critic_scores.append(panel_score)
        except Exception as exc:
            msg = f"Batch jury critic failed: {exc}"
            services.log("JURY_CRITIQUE", msg, state)
            state.errors.append(msg)
            require_survivors(
                state.critic_scores, [msg], phase=3, phase_name="Critic Pool", causes=[exc]
            )
    else:
        if not critic_roles:
            critic_roles = list(JURY_CRITIC_ROLES)

        tasks = [_get_jury_critique(role) for role in critic_roles]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failures: list[str] = []
        causes: list[BaseException] = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                causes.append(r)
                role = critic_roles[i]
                msg = f"Jury critic '{role}' failed: {r}"
                services.log("JURY_CRITIQUE", msg, state)
                state.errors.append(msg)
                failures.append(msg)
            else:
                state.critic_scores.append(r)
        require_survivors(
            state.critic_scores, failures, phase=3, phase_name="Critic Pool", causes=causes
        )

async def run_jury_verify_and_meta_eval_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("JURY", "Verifying claims and meta-evaluating critics...", state)

    def _parse_verification_results(raw_list: list[dict]) -> list[VerificationResult]:
        out: list[VerificationResult] = []
        for v in raw_list:
            try:
                verdict_raw = v.get("verdict", "UNKNOWN")
                verdict = ClaimLabel(verdict_raw) if verdict_raw in [e.value for e in ClaimLabel] else ClaimLabel.UNKNOWN
                out.append(VerificationResult(
                    claim=str(v.get("claim", "")),
                    source_generator=str(v.get("source_generator", "")),
                    verdict=verdict,
                    evidence=str(v.get("evidence", "")),
                    confidence=safe_float(v.get("confidence"), 0.0, 0.0, 1.0),
                ))
            except Exception as exc:
                logger.warning("Skipping malformed VerificationResult entry: %s", exc)
        return out

    def _parse_meta_evaluation(data: dict) -> MetaEvaluation:
        try:
            return MetaEvaluation(
                # A list here raised AttributeError in the ranking's .get().
                critic_reliability=_as_dict(data.get("critic_reliability")),
                bias_analysis=_as_dict(data.get("bias_analysis")),
                agreement_rate=safe_float(data.get("agreement_rate"), 0.0, 0.0, 1.0),
                most_reliable_critic=str(data.get("most_reliable_critic", "")),
                least_reliable_critic=str(data.get("least_reliable_critic", "")),
                meta_insight=str(data.get("meta_insight", "")),
            )
        except Exception as exc:
            logger.warning("Malformed MetaEvaluation response: %s", exc)
            return MetaEvaluation(
                critic_reliability={},
                bias_analysis={},
                agreement_rate=0.0,
                most_reliable_critic="",
                least_reliable_critic="",
                meta_insight="",
            )

    # 1. Verification
    raw_v, _ = await services.call_llm(
        role="verifier",
        system_prompt=phases.JURY_VERIFIER_SYSTEM,
        user_prompt=phases.jury_verifier_prompt(state),
        state=state
    )
    v_data = extract_json(raw_v)
    state.verification_results = _parse_verification_results(
        coerce_list(v_data.get("verifications"))
    )

    # 2. Meta Evaluation
    raw_m, _ = await services.call_llm(
        role="meta_evaluator",
        system_prompt=phases.JURY_META_EVAL_SYSTEM,
        user_prompt=phases.jury_meta_eval_prompt(state),
        state=state
    )
    m_data = extract_json(raw_m)
    state.meta_evaluation = _parse_meta_evaluation(m_data)

async def run_jury_weighted_ranking_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("JURY", "Computing reliability-weighted ranking...", state)
    reliability: dict[str, float] = {}
    if state.meta_evaluation:
        reliability = state.meta_evaluation.critic_reliability or {}

    # A weighted mean, not a sum: summing ranked a generator scored by fewer
    # critics below an equal one scored by more (audit 8, WS2-7).
    weighted: dict[str, float] = {}
    total_weight: dict[str, float] = {}
    for cs in state.critic_scores:
        weight = safe_float(reliability.get(cs.critic_id, 1.0), 1.0)
        for gen_id, dims in cs.candidate_scores.items():
            score = (safe_float(dims.factuality) + safe_float(dims.reasoning)
                     + safe_float(dims.completeness) + safe_float(dims.helpfulness))
            weighted[gen_id] = weighted.get(gen_id, 0.0) + score * weight
            total_weight[gen_id] = total_weight.get(gen_id, 0.0) + weight
    generator_scores = {
        gid: weighted[gid] / total_weight[gid] if total_weight[gid] else 0.0 for gid in weighted
    }

    state.jury_weighted_ranking = sorted(
        generator_scores.keys(),
        key=lambda gid: generator_scores[gid],
        reverse=True,
    )
    services.log("JURY", f"Weighted ranking: {state.jury_weighted_ranking}", state)

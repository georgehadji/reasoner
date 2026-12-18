"""Jury phase logic."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.core.exceptions import PhaseError, is_retryable, is_run_fatal
from reasoner.domain.core_types import (
    CriticDimensionScore,
    CriticScore,
    GenerationCandidate,
    MetaEvaluation,
    VerificationResult,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import ClaimLabel
from reasoner.parsing import ParseError, coerce_list, extract_json, safe_float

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
        solution=str(data.get("solution") or ""),
        confidence=safe_float(data.get("confidence"), 0.0, 0.0, 1.0),
        key_claims=[str(c) for c in coerce_list(data.get("key_claims"))],
        approach_summary=str(data.get("approach_summary") or "")
    )

# Routing roles, read by tests/unit/test_flow_roles_are_routed.py: every jury
# preset must route each one, or it runs on the primary model (FLOW-2).
JURY_GENERATOR_ROLES: tuple[str, ...] = ("generator_1", "generator_2", "generator_3")
JURY_CRITIC_ROLES: tuple[str, ...] = ("critic_1", "critic_2", "critic_3")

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
        # A prose reply raises ParseError; the rescue call below must run for it
        # as it does for an empty one (audit 4, finding 7).
        try:
            data = extract_json(raw)
        except ParseError:
            data = {}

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
        candidate = _create_generation_candidate(data, gen_id, str((meta or {}).get("model", "")))
        if not candidate.solution.strip():
            raise PhaseError(
                f"Jury generator '{gen_id}' returned no solution.",
                phase=2, phase_name="Generation Pool",
            )
        return candidate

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

async def run_jury_critique_phase(state: PipelineState, services: WorkflowServices, critic_roles: list[str] | None = None) -> None:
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
        raw_scores = data.get('candidate_scores')
        # Models also answer with a list of {"generator_id": ..., <dims>}; .items()
        # on it raised and the paid critic was dropped (as IC handles at
        # iterative_critique_phases._parse_critic_dimensions).
        if isinstance(raw_scores, list):
            raw_scores = {
                str(e.get('generator_id')): e
                for e in raw_scores if isinstance(e, dict) and e.get('generator_id')
            }
        elif not isinstance(raw_scores, dict):
            raw_scores = {}
        for gen_id, dims in raw_scores.items():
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
                verdict_raw = str(v.get("verdict") or "UNKNOWN").strip().upper()
                evidence = str(v.get("evidence", ""))
                if verdict_raw in [e.value for e in ClaimLabel]:
                    verdict = ClaimLabel(verdict_raw)
                else:
                    # ClaimLabel has no REFUTED; keep the model's verdict in the
                    # evidence so a refuted claim does not pass as a plain UNKNOWN.
                    verdict = ClaimLabel.UNKNOWN
                    evidence = f"[{verdict_raw}] {evidence}".strip()
                    logger.warning(
                        "Jury verdict %r stored as UNKNOWN with the verdict kept in evidence",
                        verdict_raw,
                    )
                out.append(VerificationResult(
                    claim=str(v.get("claim", "")),
                    source_generator=str(v.get("source_generator", "")),
                    verdict=verdict,
                    evidence=evidence,
                    # None when the model gave none: 0.0 would read as "certainly wrong".
                    confidence=safe_float(v.get("confidence"), None, 0.0, 1.0),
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
                agreement_rate=safe_float(data.get("agreement_rate"), None, 0.0, 1.0),
                most_reliable_critic=str(data.get("most_reliable_critic", "")),
                least_reliable_critic=str(data.get("least_reliable_critic", "")),
                meta_insight=str(data.get("meta_insight", "")),
            )
        except Exception as exc:
            logger.warning("Malformed MetaEvaluation response: %s", exc)
            return MetaEvaluation(
                critic_reliability={},
                bias_analysis={},
                agreement_rate=None,
                most_reliable_critic="",
                least_reliable_critic="",
                meta_insight="",
            )

    # The two calls are independent: one failing must not cost the other's
    # result (method audit 4, finding 20). Credits/auth stop the run, and a
    # transient error goes back to the runner, which retries the phase.
    # 1. Verification
    try:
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
    except Exception as exc:
        if is_run_fatal(exc) or is_retryable(exc):
            raise
        state.errors.append(f"Jury: verification failed: {exc}")

    # 2. Meta Evaluation
    try:
        raw_m, _ = await services.call_llm(
            role="meta_evaluator",
            system_prompt=phases.JURY_META_EVAL_SYSTEM,
            user_prompt=phases.jury_meta_eval_prompt(state),
            state=state
        )
        m_data = extract_json(raw_m)
        state.meta_evaluation = _parse_meta_evaluation(m_data)
    except Exception as exc:
        if is_run_fatal(exc) or is_retryable(exc):
            raise
        state.errors.append(f"Jury: meta-evaluation failed: {exc}")

async def run_jury_weighted_ranking_phase(state: PipelineState, services: WorkflowServices) -> None:
    reliability: dict[str, float] = {}
    if state.meta_evaluation:
        reliability = state.meta_evaluation.critic_reliability or {}
    # Without a meta-evaluation every critic weighs the same, so say so.
    services.log(
        "JURY",
        "Computing reliability-weighted ranking..." if reliability
        else "No critic reliability; ranking by unweighted mean...",
        state,
    )

    # A weighted mean, not a sum: summing ranked a generator scored by fewer
    # critics below an equal one scored by more (audit 8, WS2-7).
    weighted: dict[str, float] = {}
    total_weight: dict[str, float] = {}

    def _reliability(critic_id: str) -> float | None:
        rel = reliability.get(critic_id)
        # Models answer {"critic_1": {"score": 9.5}}, as _render_jury.py reads.
        if isinstance(rel, dict):
            rel = rel.get("score", rel.get("reliability", rel.get("value")))
        return safe_float(rel, None)

    weights = {cs.critic_id: _reliability(cs.critic_id) for cs in state.critic_scores}
    known = [w for w in weights.values() if w is not None]
    # The mean of the scored critics, not 1.0: on the 0-10 scale 1.0 all but
    # muted a critic the meta-evaluation left unscored.
    fallback = sum(known) / len(known) if known else 1.0
    for cs in state.critic_scores:
        weight = weights[cs.critic_id]
        if weight is None:
            logger.warning(
                "Jury: no usable reliability for %s; weighting it %.2f (the mean)",
                cs.critic_id, fallback,
            )
            weight = fallback
        for gen_id, dims in cs.candidate_scores.items():
            # .total applies confidence_vs_accuracy_penalty; the raw sum ignored it.
            score = dims.total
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

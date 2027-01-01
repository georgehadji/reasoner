"""Brainstorming phase logic."""

from __future__ import annotations

import logging

from reasoner.application.flows.base import WorkflowServices
from reasoner.application.flows.synthesis_phase import finalize_solution
from reasoner.application.services.run_steps import record_answerability
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import EmptyReplyError, PhaseError, is_run_fatal
from reasoner.domain.pipeline_state import PipelineState
from reasoner.parsing import coerce_bool, coerce_records, extract_json, safe_float
from reasoner.phases.brainstorming import (
    VS_CLUSTER_SYSTEM,
    VS_DEVELOP_SYSTEM,
    VS_GENERATION_SYSTEM,
    VS_SYNTHESIS_SYSTEM,
    vs_cluster_prompt,
    vs_develop_prompt,
    vs_generation_prompt,
    vs_synthesis_prompt,
)

logger = logging.getLogger(__name__)
_LOG_TAG = "BRAINSTORM"


def _idea_score(idea: dict) -> float:
    """The cluster prompt's three 0-10 scores, summed; a missing or junk score counts 0."""
    return sum(safe_float(idea.get(k)) for k in ("feasibility", "novelty", "impact"))


async def run_brainstorm_generate_phase(state: PipelineState, services: WorkflowServices) -> None:
    cfg: dict = state.brainstorming_state.setdefault("config", {})
    rounds: int = cfg.get("rounds", 3)
    k: int = cfg.get("k", 5)
    threshold: float = cfg.get("threshold", 0.10)
    n_tail: int = cfg.get("n_tail", 2)
    use_cot: bool = cfg.get("use_cot", False)

    all_ideas: list[dict] = []
    for rnd in range(1, rounds + 1):
        services.log(_LOG_TAG, f"VS round {rnd}/{rounds} (k={k}, threshold={threshold})…", state)
        prompt = vs_generation_prompt(
            state, rnd, k, threshold, n_tail,
            previous_ideas=all_ideas,
            use_cot=use_cot,
        )
        try:
            raw, _ = await services.call_llm(
                role="brainstorm_generate",
                system_prompt=VS_GENERATION_SYSTEM.format(threshold=threshold),
                user_prompt=prompt,
                state=state,
            )
            data = extract_json(raw)
            ideas = coerce_records(data.get("ideas"), "title")
            all_ideas.extend(ideas)
            services.log(_LOG_TAG, f"Round {rnd}: +{len(ideas)} ideas (total {len(all_ideas)})", state)
        except Exception as exc:
            # A failed round costs that round only; credits/auth stop the run.
            if is_run_fatal(exc):
                raise
            services.log(_LOG_TAG, f"Round {rnd} failed: {exc}", state)
            state.errors.append(f"VS round {rnd}: {exc}")

    if not all_ideas:
        # Retryable: every round failing is often a brief outage or bad replies.
        raise EmptyReplyError(
            "VS generation produced no ideas in any round", phase=2, phase_name="VS Idea Generation"
        )
    state.brainstorming_state["raw_ideas"] = all_ideas
    state.brainstorming_state["raw_idea_count"] = len(all_ideas)

async def run_brainstorm_cluster_phase(state: PipelineState, services: WorkflowServices) -> None:
    raw_ideas: list[dict] = state.brainstorming_state.get("raw_ideas", [])
    # Critical phase: a failure must raise, or the runner counts it complete.
    if not raw_ideas:
        raise PhaseError(
            "VS generation produced no raw ideas to cluster", phase=3, phase_name="Cluster & Score"
        )

    services.log(_LOG_TAG, f"Clustering {len(raw_ideas)} raw ideas…", state)
    raw, _ = await services.call_llm(
        role="brainstorm_cluster",
        system_prompt=VS_CLUSTER_SYSTEM,
        user_prompt=vs_cluster_prompt(state, raw_ideas),
        state=state,
    )
    try:
        data = extract_json(raw)
        clusters = coerce_records(data.get("clusters"), "theme")
        state.brainstorming_state["clusters"] = clusters
        state.brainstorming_state["deduplicated_count"] = data.get("deduplicated_count", 0)
        top_ideas: list[dict] = [
            idea
            for cluster in clusters
            for idea in coerce_records(cluster.get("ideas"), "title")
            if coerce_bool(idea.get("keep"), default=True)
        ]
        # Best first: Develop takes the head of this list, not the first clusters.
        top_ideas.sort(key=_idea_score, reverse=True)
        if not top_ideas:
            # Nothing usable came back, or nothing was kept. The raw ideas are
            # paid for and still answer the question, so go on with those.
            top_ideas = degraded(
                "brainstorming.cluster", raw_ideas, state=state,
                exc=EmptyReplyError(
                    "clustering kept no idea", phase=3, phase_name="Cluster & Score"
                ),
                detail="the ideas are not scored or grouped",
            )
        state.brainstorming_state["top_ideas"] = top_ideas
        services.log(
            _LOG_TAG,
            f"Clustered into {len(clusters)} themes; {len(top_ideas)} ideas kept.",
            state,
        )
    except Exception as exc:
        raise PhaseError(
            f"Cluster parse error: {exc}", phase=3, phase_name="Cluster & Score"
        ) from exc

async def run_brainstorm_develop_phase(state: PipelineState, services: WorkflowServices) -> None:
    top_ideas: list[dict] = state.brainstorming_state.get("top_ideas", [])
    max_develop: int = state.brainstorming_state.get("config", {}).get("max_develop", 3)
    ideas_to_develop = top_ideas[:max_develop]

    if not ideas_to_develop:
        services.log(_LOG_TAG, "No top ideas to develop — skipping.", state)
        state.errors.append("Brainstorming: no ideas survived clustering; development skipped.")
        return

    services.log(_LOG_TAG, f"Developing top {len(ideas_to_develop)} ideas…", state)
    raw, _ = await services.call_llm(
        role="brainstorm_develop",
        system_prompt=VS_DEVELOP_SYSTEM,
        user_prompt=vs_develop_prompt(state, ideas_to_develop),
        state=state,
    )
    try:
        data = extract_json(raw)
        developments = coerce_records(data.get("developments"), "title")
        state.brainstorming_state["developments"] = developments
        services.log(_LOG_TAG, f"Developed {len(developments)} ideas.", state)
    except Exception as exc:
        services.log(_LOG_TAG, f"Develop parse error: {exc}", state)
        state.errors.append(f"VS develop: {exc}")

async def run_brainstorm_synthesis_phase(state: PipelineState, services: WorkflowServices) -> None:
    developments: list[dict] = state.brainstorming_state.get("developments", [])
    clusters: list[dict] = state.brainstorming_state.get("clusters", [])

    if not developments:
        top_ideas: list[dict] = state.brainstorming_state.get("top_ideas", [])
        if top_ideas:
            services.log(
                _LOG_TAG,
                "No developments found — synthesizing from top_ideas directly.",
                state,
            )
            developments = top_ideas
        else:
            # Returning here ended the run as done, with no answer and no error.
            raise PhaseError("No ideas to synthesize", phase=5, phase_name="Synthesis")

    services.log(_LOG_TAG, f"Synthesizing {len(developments)} developed ideas…", state)
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=VS_SYNTHESIS_SYSTEM,
        user_prompt=vs_synthesis_prompt(state, developments, clusters),
        state=state,
    )

    # The shared finishing step every method uses: link check, artifact scrub,
    # high-stakes scope and missing-facts questions.
    solution = finalize_solution(raw, state, services)
    # VS_SYNTHESIS returns the audit fields at the top level, not under meta_audit.
    try:
        data = extract_json(raw)
    except Exception:
        data = {}
    if isinstance(data, dict):
        for key in ("most_dangerous_assumption", "dominant_bias", "remaining_uncertainty"):
            if not getattr(solution.meta_audit, key) and isinstance(data.get(key), str):
                setattr(solution.meta_audit, key, data[key])
    state.final_solution = solution
    # As run_synthesis_phase does: the web path never reaches ReasonerPipeline.run,
    # so without this a high-stakes run's synthesis frame carries reliability {}.
    record_answerability(state)
    services.log(_LOG_TAG, "Brainstorming synthesis complete.", state)

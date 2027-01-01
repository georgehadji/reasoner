"""Perspective and critique phases logic."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.application.flows.search_phases import vet_results
from reasoner.core.constants import (
    MP_CANDIDATE_CAP,
    MP_TOP_K,
    get_token_budget,
)
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import is_run_fatal
from reasoner.core.ports.model_registry_port import get_model_registry_port
from reasoner.domain.core_types import (
    ScenarioType,
    SolutionCandidate,
    StressTestResult,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.domain.preset_core import get_preset_price_tier
from reasoner.infrastructure.search.discovery import get_search_client_for_method
from reasoner.models import (
    PerspectiveRegistry,
)
from reasoner.parsing import (
    _parse_critique_scores,
    _parse_review_hypotheses,
    coerce_list,
    extract_json,
    safe_float,
)

logger = logging.getLogger(__name__)

# Shared between perspective and stress-test filtering — text an English-language
# LLM sometimes leaks when it garbles non-English source material instead of
# actually reasoning about it.
_HALLUCINATION_KEYWORDS = {
    "greek text", "greek characters", "parsing errors", "encoding issues", "unicode problems",
    # Self-referential — the model describing its own generation process
    # (truncation, context limits) instead of a real solution risk.
    "truncated output", "context window exceeded", "token limit reached",
}


async def run_multi_perspective_research_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for evidence to ground perspective generation."""
    services.log("PHASE-2", "Gathering evidence for multi-perspective analysis...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("multi_perspective", tier, source_type="general")

        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.MP_EVIDENCE_PLAN_SYSTEM,
            user_prompt=phases.mp_evidence_plan_prompt(state),
            state=state
        )
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]

        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("multi_perspective.research_search", [], exc=exc, state=state)

        results = await asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)

        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("PHASE-2", f"Found {len(flattened)} relevant sources.", state)
            # Vet before anything downstream sees them: the perspectives read
            # web_discovery_results and synthesis reads vetted_context, and a
            # raw search hit is untrusted text. vet_results drops flagged
            # sources and records context_quality.
            await vet_results(state, state.web_discovery_results, services)
            for r in state.vetted_context:
                r.setdefault("summary", r.get("snippet", ""))
            state.web_discovery_results = list(state.vetted_context)
    except Exception as e:
        services.log("PHASE-2", f"Evidence search failed: {e}", state)
        degraded(
            "multi_perspective.research_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_perspectives_phase(
    state: PipelineState,
    services: WorkflowServices,
    parallel: bool | None = None,
    perspectives: list[Any] = None
) -> None:
    services.log("PHASE-2", "Running multi-perspective analysis...", state)

    if parallel is None:
        # The runner passes no kwargs; --sequential arrives on the services
        # (method audit 4, D8). getattr for the same reason as below.
        parallel = getattr(services, "parallel", True)

    if perspectives is None:
        from reasoner.core import DEFAULT_PERSPECTIVES
        # getattr: WorkflowServices exposes this (see PipelineWorkflowServices
        # .perspectives), but the port is also implemented by lighter test
        # stand-ins that predate it and have no such attribute.
        perspectives = getattr(services, "perspectives", None) or list(DEFAULT_PERSPECTIVES)

    def _perspective_name(p) -> str:
        return p.name if hasattr(p, 'name') else str(p)

    # A duplicated entry would run the same generator twice (double spend, and
    # two identical candidates masquerading as independent perspectives).
    perspectives = list({_perspective_name(p): p for p in perspectives}.values())

    # Warn on diversity collapse: all perspectives resolve to the same model, or
    # all to a single geopolitical bloc. Cross-bloc spread (not just cross-company)
    # is what mitigates creator ideology (Buyl et al. npj AI 2026) — so we surface
    # both failure modes and recommend keys across blocs, not one ecosystem.
    # Computed over the roles actually active, not all four: a narrowed set
    # would otherwise be judged against models it never calls.
    _perspective_roles = {_perspective_name(p) for p in perspectives}
    _active_models = {
        getattr(services.router.routing_table.get(r, services.router.primary), "model", "")
        for r in _perspective_roles
    }
    # One bloc table for the whole codebase: the registry port (a local copy of
    # the vendor sets here used to drift from infrastructure.llm.registry).
    _port = get_model_registry_port()

    def _bloc(model: str) -> str:
        return _port.bloc_of(model)

    _active_blocs = {_bloc(m) for m in _active_models if m} - {"OTHER"}
    # One active perspective cannot "collapse" onto itself: nothing to compare.
    _can_compare = len(perspectives) >= 2
    _warned_before_run = False
    if _can_compare and len(_active_models) < 2:
        state.pending_events.append({
            "type": "phase_warning",
            "message": "All perspectives using the same model — diversity collapsed. Add API keys spanning blocs (e.g. Anthropic/OpenAI 🇺🇸, DeepSeek/Qwen 🇨🇳, Mistral 🇪🇺) to restore cross-bloc reasoning.",
        })
        _warned_before_run = True
    elif _can_compare and len(_active_blocs) < 2:
        state.pending_events.append({
            "type": "phase_warning",
            "message": "All perspectives resolve to a single geopolitical bloc — creator-ideology bias is not mitigated. Add API keys from a different bloc (🇺🇸/🇨🇳/🇪🇺) for cross-bloc diversity.",
        })
        _warned_before_run = True

    def _is_perspective_hallucinated(candidate: SolutionCandidate) -> bool:
        if state.language != "English":
            return False
        text = f"{candidate.content} {' '.join(candidate.key_insights)}".lower()
        return any(kw in text for kw in _HALLUCINATION_KEYWORDS)

    async def _get_perspective(p_name: str):
        p_enum = PerspectiveRegistry.coerce(p_name)
        base_system = phases.PERSPECTIVE_SYSTEMS.get(p_name, "")
        lang_instruction = phases.get_language_instruction(state)
        system_prompt = f"{lang_instruction}\n\n{base_system}"
        user_prompt = phases.perspective_prompt(state, p_name)

        raw, meta = await services.call_llm(
            role=p_name,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            state=state,
            max_tokens=get_token_budget(p_name)
        )
        data = extract_json(raw)
        core_analysis = data.get("core_analysis") or ""
        if not isinstance(core_analysis, str):
            core_analysis = json.dumps(core_analysis, ensure_ascii=False) if isinstance(core_analysis, (dict, list)) else str(core_analysis)

        if not core_analysis and isinstance(data, dict) and len(data) > 1:
            core_analysis = json.dumps(data, ensure_ascii=False)
            key_insights = []
            services.log("PHASE-2", f"Perspective '{p_name}' returned non-standard schema; using full JSON as content.", state)
        else:
            key_insights = data.get("key_insights") or []
            if not isinstance(key_insights, list):
                key_insights = [key_insights]
            # A model can put objects or numbers in the list; the hallucination
            # filter joins them as text outside any try, so one such item failed
            # the whole parallel fan-out and dropped every sibling's paid answer.
            key_insights = [
                x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                for x in key_insights if x
            ]

        return SolutionCandidate(
            perspective=p_enum,
            content=core_analysis,
            key_insights=key_insights,
            model_used=(meta or {}).get("model", ""),
        )

    # Accumulate locally and write to `state` once, after the loop. Two reasons,
    # both load-bearing:
    #   1. Every executor (SSE path, runner, services fallback) drops the phase
    #      function's return value, so results have to be written to `state`
    #      here or the candidates are lost and Phase 3 skips silently — see
    #      tests/test_perspectives_reach_state.py.
    #   2. Phase-2 generators must not see each other (CLAUDE.md section 5;
    #      tests/test_mind_virus_resistance.py::TestPhaseTwoGeneratorsAreBlind).
    #      The deferred write is the structural half of that guarantee, and it
    #      matters most on the sequential branch below, which builds each prompt
    #      after the previous candidate already exists.
    # Do not append to `state.candidates` inside either loop.
    # See docs/adr/006-mutable-pipeline-state.md.
    new_candidates: list[SolutionCandidate] = []
    new_errors: list[str] = []
    causes: list[BaseException] = []  # a run-fatal one stops the run (require_survivors)

    if parallel:
        tasks = [_get_perspective(_perspective_name(p)) for p in perspectives]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, r in enumerate(results):
            p_name = _perspective_name(perspectives[i])
            if isinstance(r, Exception):
                msg = f"Perspective '{p_name}' failed: {r}"
                services.log("PHASE-2", msg, state)
                new_errors.append(msg)
                causes.append(r)
            elif not r.content or not r.content.strip():
                msg = f"Perspective '{p_name}' returned empty content — skipping"
                services.log("PHASE-2", msg, state)
                new_errors.append(msg)
            else:
                if _is_perspective_hallucinated(r):
                    services.log("PHASE-2", f"Filtering hallucinated perspective '{p_name}'; regenerating once.", state)
                    try:
                        replacement = await _get_perspective(p_name)
                        if replacement.content and replacement.content.strip():
                            new_candidates.append(replacement)
                        else:
                            msg = f"Regeneration for '{p_name}' also empty — skipping"
                            services.log("PHASE-2", msg, state)
                            new_errors.append(msg)
                    except Exception as exc:
                        msg = f"Regeneration failed for '{p_name}': {exc}"
                        services.log("PHASE-2", msg, state)
                        new_errors.append(msg)
                        causes.append(exc)
                else:
                    new_candidates.append(r)
    else:
        for p in perspectives:
            p_name = _perspective_name(p)
            try:
                candidate = await _get_perspective(p_name)
                if not candidate.content or not candidate.content.strip():
                    services.log("PHASE-2", f"Perspective '{p_name}' returned empty content — skipping", state)
                    new_errors.append(f"Perspective '{p_name}' returned empty content")
                    continue
                if _is_perspective_hallucinated(candidate):
                    services.log("PHASE-2", f"Filtering hallucinated perspective '{p_name}'; regenerating once.", state)
                    candidate = await _get_perspective(p_name)
                    if not candidate.content or not candidate.content.strip():
                        services.log("PHASE-2", f"Regeneration for '{p_name}' also empty — skipping", state)
                        continue
                new_candidates.append(candidate)
            except Exception as e:
                msg = f"Perspective '{p_name}' failed: {e}"
                services.log("PHASE-2", msg, state)
                new_errors.append(msg)
                causes.append(e)
                if is_run_fatal(e):
                    break  # every later call fails the same way or bills past the limit

    state.candidates.extend(new_candidates)
    state.errors.extend(new_errors)

    # Routing can be diverse while the run is not: a fallback after a provider
    # error lands several perspectives on one model. The pre-run check above
    # only sees routing, so look at what actually served the candidates.
    if not _warned_before_run and len(new_candidates) >= 2:
        _served = {c.model_used for c in new_candidates if c.model_used}
        if len(_served) == 1:
            state.pending_events.append({
                "type": "phase_warning",
                "message": (
                    "Perspectives were all served by the same model (fallbacks "
                    "collapsed the routing) — diversity is lost for this run."
                ),
            })
        elif len(_served) >= 2 and len({_bloc(m) for m in _served} - {"OTHER"}) < 2:
            state.pending_events.append({
                "type": "phase_warning",
                "message": (
                    "Perspectives were all served from a single geopolitical bloc "
                    "(fallbacks collapsed the routing) — creator-ideology bias is "
                    "not mitigated for this run."
                ),
            })

    # Zero survivors is an execution failure, not a low score: the runner
    # treats an exhausted quality gate as a completion, so without this raise
    # the run would reach synthesis with nothing to synthesise from.
    #
    # A run-fatal cause (exhausted credits, a rejected key) is re-raised even when
    # other perspectives survived, as every other fan-out does (audit 7, finding 4).
    require_survivors(new_candidates, new_errors, phase=2, phase_name="Perspectives", causes=causes)
    # Only when the loss was involuntary: a deliberately narrowed set of one
    # perspective has nothing to rank by design and must not warn.
    if len(new_candidates) == 1 and len(perspectives) >= 2:
        state.pending_events.append({
            "type": "phase_warning",
            "message": "Only one perspective survived — ranking between candidates is meaningless.",
        })

_UNRANKED_WARNING = (
    "The scorer returned nothing usable; the candidates passed on to "
    "synthesis were not independently ranked."
)

async def run_critique_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PHASE-3", "Running adversarial critique and scoring...", state)
    if not state.candidates:
        services.log("PHASE-3", "No candidates to critique. Skipping.", state)
        return
    # --top-k from the run options (method audit 4, D8).
    top_k = getattr(services, "top_k", None)
    top_k = top_k if isinstance(top_k, int) and top_k > 0 else MP_TOP_K

    # VS critique is a premium-tier opt-in: budget runs stay byte-identical.
    preset_name = getattr(state, "preset_name", None) or getattr(state.meta, "preset_name", None) or ""
    with_hypotheses = get_preset_price_tier(preset_name) == "premium"

    raw, _ = await services.call_llm(
        role="scoring",
        system_prompt=phases.CRITIQUE_SYSTEM,
        user_prompt=phases.critique_prompt(state, with_hypotheses=with_hypotheses),
        state=state,
    )
    try:
        data = extract_json(raw)
        scores = _parse_critique_scores(data.get("scores", []))
        if not scores:
            raise ValueError("scorer returned no usable scores")
        state.scores = scores
        # A retry that scored well replaces the failed attempt's warning: leaving
        # it would tell the user a ranked answer was not ranked (audit 4, S8).
        state.ranking_degraded = False
        state.degradations[:] = [d for d in state.degradations if not d.startswith("mp.critique:")]
        state.errors[:] = [e for e in state.errors if not e.startswith("Scoring failed: ")]
        state.pending_events[:] = [
            e for e in state.pending_events if e.get("message") != _UNRANKED_WARNING
        ]

        if with_hypotheses:
            hypotheses = _parse_review_hypotheses(data.get("review_hypotheses", []))
            state.review_hypotheses = hypotheses
            if hypotheses:
                top = hypotheses[0]
                services.log(
                    "PHASE-3",
                    f"VS critique: {len(hypotheses)} failure hypotheses "
                    f"(top: {top.severity} p={top.probability:.2f} — {top.claim[:80]})",
                    state,
                )

        # Rank candidates by score
        score_map = {s.perspective: s.total for s in scores}
        state.candidates.sort(key=lambda c: score_map.get(c.perspective, 0.0), reverse=True)
        # Cap candidates to prevent unbounded memory growth (P4)
        if len(state.candidates) > MP_CANDIDATE_CAP:
            state.candidates = state.candidates[:MP_CANDIDATE_CAP]
        state.top_candidates = state.candidates[:top_k]
        services.log("PHASE-3", f"Top candidates selected: {[c.perspective.value for c in state.top_candidates]}", state)
    except Exception as e:
        services.log("PHASE-3", f"Scoring failed: {e}", state)
        state.errors.append(f"Scoring failed: {e}")
        # No ranking exists: the head of the list is arbitrary, not "best".
        # Record that, so the run's output and synthesis do not claim otherwise.
        state.top_candidates = state.candidates[:top_k]
        state.ranking_degraded = True
        degraded(
            "mp.critique",
            None,
            exc=e,
            state=state,
            detail="candidates were not independently scored",
        )
        state.pending_events.append({"type": "phase_warning", "message": _UNRANKED_WARNING})

def _stress_perspective(entry: dict, allowed: set[str]) -> str | None:
    """The candidate a stress entry names, "" when it names none, None to drop it.

    An entry naming a perspective outside the stressed candidates is noise the
    model invented; one naming nothing is kept, since models that ignore the
    schema still produce usable scenario results.
    """
    raw = entry.get("perspective")
    if not raw or not str(raw).strip():
        return ""
    try:
        persp = PerspectiveRegistry.coerce(str(raw).strip())
    except ValueError:
        return None
    name = getattr(persp, "value", persp)
    return name if name in allowed else None


async def run_stress_test_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("PHASE-4", "Running scenario-based stress testing...", state)
    if not state.top_candidates:
        services.log("PHASE-4", "No top candidates to stress test. Skipping.", state)
        return

    raw, _ = await services.call_llm(
        role="stress_testing",
        system_prompt=phases.STRESS_SYSTEM,
        user_prompt=phases.stress_test_prompt(state),
        state=state,
    )
    try:
        data = extract_json(raw)
        # Same garbled-non-English-source hallucination as perspectives (Phase 2) —
        # only meaningful to filter when the problem itself is actually English.
        filter_hallucinations = state.language == "English"
        allowed = {c.perspective.value for c in state.top_candidates}
        # Per entry: one malformed entry ("40%", null, a string) used to discard
        # every scenario the call paid for (WS2-3).
        results: list[StressTestResult] = []
        for st in coerce_list(data.get("stress_tests")):
            if not isinstance(st, dict):
                continue
            try:
                failure_mode = str(st.get("failure_mode") or "")
                if filter_hallucinations and any(
                    kw in failure_mode.lower() for kw in _HALLUCINATION_KEYWORDS
                ):
                    continue
                persp = _stress_perspective(st, allowed)
                if persp is None:
                    continue
                results.append(StressTestResult(
                    scenario=ScenarioType.coerce(st.get("scenario", "optimal")),
                    survival_rate=safe_float(st.get("survival_rate"), 0.0, 0.0, 1.0),
                    failure_mode=failure_mode,
                    recovery_path=str(st.get("recovery_path") or ""),
                    perspective=persp,
                ))
            except Exception as exc:
                services.log("PHASE-4", f"Skipping malformed stress test entry: {exc}", state)
        state.stress_results = results
    except Exception as e:
        services.log("PHASE-4", f"Stress test failed: {e}", state)
        state.errors.append(f"Stress test failed: {e}")

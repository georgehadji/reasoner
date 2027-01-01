"""Synthesis phase logic."""

from __future__ import annotations

import logging
import re

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices
from reasoner.application.services.run_steps import record_answerability
from reasoner.core.constants import (
    get_token_budget,
)
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import EmptyReplyError
from reasoner.domain.citation_url import BARE_URL_RE, MARKDOWN_LINK_RE, url_identity
from reasoner.domain.core_types import (
    FinalSolution,
    MetaCognitiveAudit,
)
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import (
    ClaimLabel,
)
from reasoner.parsing import (
    ParseError,
    coerce_list,
    extract_json,
    extract_solution_prose,
    parse_evidence_bundles,
    parse_missing_facts,
    strip_json_fences,
)
from reasoner.sanitization import clean_llm_artifacts_with_report, map_prose, scrub_strings

logger = logging.getLogger(__name__)

CITATION_REMOVED = "[citation removed: not in retrieved sources]"

# What marks a fenced block as the reply's own data rather than part of the answer.
_REPLY_KEYS = frozenset({
    "core_solution", "critical_insights", "action_blueprint", "open_questions",
    "claim_labels", "evidence", "answer_basis", "meta_audit", "sources", "layout_hints",
})


def _retrieved_urls(state: PipelineState) -> set[str]:
    """Every web page this run retrieved: the only URLs that can back VERIFIED."""
    prism = state.method_state.get("prism") if getattr(state, "method_state", None) else None
    results = [
        *(state.vetted_context or []),
        *(state.web_discovery_results or []),
        # Writing and Article keep their sources here, not in web_discovery_results.
        *(state.writing_state.get("retrieved_sources") or []),
        *((prism or {}).get("citations") or []),
    ]
    urls: list = []
    for r in results:
        if isinstance(r, dict):
            # One Perplexity search is one result that rests on several pages. A caller of
            # /api/run-with-context can send any type here.
            pages = r.get("citations")
            urls += [r.get("url"), *(pages if isinstance(pages, list) else [])]
    # A search without source links stores a perplexity://synthetic/ placeholder: not a page.
    return {
        url_identity(u) for u in urls
        if isinstance(u, str) and u.lower().startswith(("http://", "https://"))
    }


def _allowed_citation_urls(state: PipelineState) -> set[str]:
    """Every URL this run may legitimately cite: what it retrieved, and what the user gave."""
    given = BARE_URL_RE.findall(state.problem or "")
    return _retrieved_urls(state) | {url_identity(u) for u in given}


def enforce_citations(text: str, allowed_urls: set[str]) -> tuple[str, list[str]]:
    """Unlink every URL in prose whose ``url_identity`` is not in ``allowed_urls``.

    A markdown link becomes its title plus a removal marker; a bare URL is
    dropped. Code (fenced or inline) is left alone: a URL there is an example
    in the answer, not a citation. Returns the new text and the removed URLs,
    in order of first appearance.
    """
    removed: list[str] = []

    def _link(m: re.Match[str]) -> str:
        if url_identity(m.group(2)) in allowed_urls:
            return m.group(0)
        removed.append(m.group(2))
        return f"{m.group(1)} {CITATION_REMOVED}"

    def _bare(m: re.Match[str]) -> str:
        if url_identity(m.group(0)) in allowed_urls:
            return m.group(0)
        removed.append(m.group(0).strip("<>"))
        return ""

    text = map_prose(text, lambda part: BARE_URL_RE.sub(_bare, MARKDOWN_LINK_RE.sub(_link, part)))
    return text, list(dict.fromkeys(removed))


def _question(state: PipelineState) -> str:
    """The user's question, without the attached files (WS12-3).

    The stakes checks read this: a medical paper attached to a formatting
    request must not make the run high-stakes.
    """
    from reasoner.phases._context import ATTACHMENT_BLOCK_START

    return (state.problem or "").split(ATTACHMENT_BLOCK_START, 1)[0]


def _stakes_block(state: PipelineState) -> str:
    """Scope instruction for a high-stakes run in active mode; "" otherwise."""
    from reasoner.application.services.stakes_service import (
        active_profile,
        scope_for,
        scope_prompt_block,
    )

    profile = active_profile(_question(state))
    return scope_prompt_block(profile.domain, scope_for(_question(state))) if profile else ""


def _rank_sources_by_authority(state: PipelineState) -> None:
    """Active high-stakes run: put primary sources first, so the synthesis context keeps them."""
    from reasoner.application.services.stakes_service import (
        active_profile,
        resolve_jurisdiction,
    )
    from reasoner.domain.authority_sources import rank_by_authority

    profile = active_profile(_question(state))
    if not profile:
        return
    country = resolve_jurisdiction(_question(state))
    if state.vetted_context:
        state.vetted_context = rank_by_authority(state.vetted_context, profile.domain, country)
    if state.web_discovery_results:
        state.web_discovery_results = rank_by_authority(
            state.web_discovery_results, profile.domain, country
        )


async def run_synthesis_phase(state: PipelineState, services: WorkflowServices) -> None:
    await _synthesize(state, services)
    # Inside the phase, not after the run: the SSE driver serializes this
    # phase's frame (reliability included) the moment the phase returns, and
    # the web path never reaches ReasonerPipeline.run (audit A-01).
    record_answerability(state)


async def _synthesize(state: PipelineState, services: WorkflowServices) -> None:
    services.log("SYNTHESIS", "Synthesizing final solution...", state)
    _rank_sources_by_authority(state)

    # Simplified synthesis logic extracted from pipeline.py
    from reasoner.pipeline import USE_PHASE_SUBAGENTS

    # ── Subagent path (opt-in via env) ────────────────────────────
    if USE_PHASE_SUBAGENTS["synthesis"]:
        from reasoner.subagents.synthesis.hyper_agent import SynthesisHyperAgent
        agent = SynthesisHyperAgent()
        try:
            state.final_solution = await agent.execute(state, services.router)
            services.log("SYNTHESIS", "SynthesisHyperAgent complete.", state)
            return
        except Exception as exc:
            services.log("SYNTHESIS", f"SynthesisHyperAgent failed ({exc}), falling back to legacy.", state)

    # ── Legacy monolithic path ─────────────────────────────────────
    system_prompt = phases.SYNTHESIS_SYSTEM
    raw, _ = await services.call_llm(
        role="synthesis",
        system_prompt=system_prompt,
        user_prompt=phases.synthesis_prompt(state) + _stakes_block(state),
        state=state,
        max_tokens=get_token_budget("synthesis")
    )

    state.final_solution = finalize_solution(raw, state, services)


def finalize_solution(raw: str, state: PipelineState, services: WorkflowServices) -> FinalSolution:
    """Turn a synthesis reply into a FinalSolution. Shared by every method.

    The prompt differs per method; everything after the model call does not:
    prose extraction and fallbacks, the artifact scrub, claim labels, evidence
    with the promotion rules, blueprint sanitising, the provenance report and
    the citation check. Writes state.meta.provenance_report; the caller
    assigns the returned solution to state.final_solution.
    """
    try:
        json_data = extract_json(raw) or {}
    except ParseError as exc:
        services.log("SYNTHESIS", f"Failed to parse JSON from synthesis: {exc}", state)
        json_data = {}

    def _reconstruct_prose(data: dict) -> str:
        parts = []
        # coerce_list: a bare string printed one bullet per character (WS2-8).
        insights = coerce_list(data.get("critical_insights"))
        if insights:
            parts.append("Critical Insights:\n" + "\n".join(f"- {i}" for i in insights))
        # A step may be a plain string; a dict-only filter printed the heading
        # with nothing under it. An empty "step" printed ": action".
        steps = [
            "- " + ": ".join(str(v) for v in (b.get("step"), b.get("action")) if v)
            if isinstance(b, dict) else f"- {b}"
            for b in coerce_list(data.get("action_blueprint"))
            if b and (not isinstance(b, dict) or b.get("step") or b.get("action"))
        ]
        if steps:
            parts.append("Action Blueprint:\n" + "\n".join(steps))
        oq = coerce_list(data.get("open_questions"))
        if oq:
            parts.append("Open Questions:\n" + "\n".join(f"- {q}" for q in oq))
        return "\n\n".join(parts)

    core_solution = extract_solution_prose(raw)
    if not core_solution:
        # A dict or list here raised in the artifact scrub, and the run ended
        # with no answer (WS2-8): only a string is an answer.
        cs = json_data.get("core_solution")
        core_solution = cs if isinstance(cs, str) else ""
    if not core_solution:
        core_solution = _reconstruct_prose(json_data)
    if not core_solution:
        core_solution = strip_json_fences(raw, _REPLY_KEYS)
        # A bare JSON reply whose fields are all null or empty has no answer in
        # it; its braces are not one.
        if core_solution.startswith("{") and _REPLY_KEYS & json_data.keys():
            core_solution = ""
    if not core_solution:
        # Retryable. Returned empty, the run ended as done with nothing to read.
        raise EmptyReplyError("synthesis returned no answer", phase=5, phase_name="Synthesis")

    core_solution, core_solution_report = clean_llm_artifacts_with_report(core_solution)

    # Citation integrity: a link the run never retrieved is a model invention.
    # Enforced here, before the optional Layer B egress rewrite, so the rewrite
    # (which must not drop a citation present before it) only ever sees allowed ones.
    allowed_urls = _allowed_citation_urls(state)
    core_solution, removed_urls = enforce_citations(core_solution, allowed_urls)
    for url in removed_urls:
        services.log(
            "SYNTHESIS", f"Citation integrity warning: {url} not found in current context", state
        )

    # Safely handle claim labels
    raw_labels = json_data.get("claim_labels", {})
    if not isinstance(raw_labels, dict): raw_labels = {}
    clean_labels = {}
    for k, v in raw_labels.items():
        try:
            if v in [e.value for e in ClaimLabel]:
                clean_labels[k] = ClaimLabel(v)
            else:
                clean_labels[k] = ClaimLabel.UNKNOWN
        except Exception:
            clean_labels[k] = ClaimLabel.UNKNOWN

    # Parse evidence bundles
    raw_evidence = json_data.get("evidence", {})
    evidence_bundles = parse_evidence_bundles(raw_evidence)

    # A narrower answer can be proven while the question stays open, so the model
    # reports what the question itself still needs. If it does not say exactly which
    # claims are the answer, every claim is capped.
    basis = json_data.get("answer_basis")
    if isinstance(basis, dict) and parse_missing_facts(basis.get("missing_facts")):
        answers = {str(c) for c in coerce_list(basis.get("claims"))}
        if not answers or not answers <= clean_labels.keys():
            answers = set(clean_labels)
        for claim in answers & evidence_bundles.keys():
            if evidence_bundles[claim].label == "VERIFIED":
                evidence_bundles[claim].label = "HYPOTHESIS"

    # Apply promotion rules: model-sourced VERIFIED is capped at HYPOTHESIS
    # This import is lazy to avoid circular dependency at module level
    scope: dict = {}
    try:
        from reasoner.application.services.evidence_service import (
            HighStakesPolicy,
            apply_promotion_rules,
            reconcile_labels,
        )
        from reasoner.application.services.stakes_service import active_profile, scope_for
        from reasoner.domain.stakes import Jurisdiction, StakesProfile

        profile = active_profile(_question(state))
        # Never assigned before, so a high-stakes answer shipped with no scope
        # and without the missing-facts questions below (WS2-2).
        scope = scope_for(_question(state)) if profile else {}
        policy = (
            HighStakesPolicy(
                StakesProfile(
                    domain=profile.domain,
                    confidence=profile.confidence,
                    jurisdiction=Jurisdiction(country=scope["jurisdiction"]),
                )
            )
            if profile
            else None
        )
        evidence_bundles = apply_promotion_rules(
            evidence_bundles, _retrieved_urls(state), policy
        )
        clean_labels = reconcile_labels(clean_labels, evidence_bundles)
    except Exception as exc:
        # Silence here is the worst possible outcome for this particular call:
        # promotion rules are what cap a model-sourced VERIFIED claim down to
        # HYPOTHESIS. Skipping them leaves the run overclaiming its own
        # epistemic status, which is the one thing the labels exist to prevent.
        degraded("synthesis.promotion_rules", None, exc=exc, state=state)

    # Safely handle meta audit
    meta_audit_data = json_data.get("meta_audit", {})
    if not isinstance(meta_audit_data, dict): meta_audit_data = {}

    # Safely coerce sources
    def _coerce_sources(items):
        out = []
        for item in items:
            if isinstance(item, dict) and "title" in item:
                out.append({"title": str(item.get("title", "")), "url": str(item.get("url", ""))})
            elif isinstance(item, str):
                m = re.search(r"\[([^\]]+)\]\(([^)]+)\)", item)
                if m:
                    out.append({"title": m.group(1).strip(), "url": m.group(2).strip()})
                else:
                    out.append({"title": item.strip(), "url": ""})
        return out

    # Sanitize action blueprint
    raw_bp = coerce_list(json_data.get("action_blueprint"))
    clean_bp = []
    for step in raw_bp:
        if isinstance(step, dict):
            if not any(k in step for k in ("step", "action", "time_horizon", "go_criteria", "fallback")):
                continue
            if not str(step.get("step", "") or "").strip() and not str(step.get("action", "") or "").strip():
                continue
            clean_bp.append(step)
        elif step is not None and str(step).strip():
            clean_bp.append({"step": "", "action": str(step).strip(), "time_horizon": "", "go_criteria": "", "fallback": ""})

    # Egress Layer A scrub on the remaining user-facing prose fields --
    # core_solution was already scrubbed above via clean_llm_artifacts_with_report.
    def _scrub_blueprint_steps(items: list[dict]) -> tuple[list[dict], int]:
        changed = 0
        cleaned: list[dict] = []
        for step in items:
            new_step = dict(step)
            for key in ("step", "action", "time_horizon", "go_criteria", "fallback"):
                if key in new_step and new_step[key]:
                    text, report = clean_llm_artifacts_with_report(str(new_step[key]))
                    new_step[key] = text
                    if report is not None:
                        changed += report.suspicious_total
            cleaned.append(new_step)
        return cleaned, changed

    critical_insights, insights_changed = scrub_strings(
        coerce_list(json_data.get("critical_insights"))
    )
    open_questions, questions_changed = scrub_strings(coerce_list(json_data.get("open_questions")))
    if scope and "Facts I am stating" not in _question(state):
        # A non-interactive caller never saw the gate's questions: surface them here.
        from reasoner.application.services.stakes_service import detect_stakes, missing_facts

        domain = detect_stakes(_question(state)).domain
        for question in missing_facts(_question(state), domain, scope["jurisdiction"]):
            if question not in open_questions:
                open_questions.append(question)
    clean_bp, blueprint_changed = _scrub_blueprint_steps(clean_bp)

    all_sources = _coerce_sources(coerce_list(json_data.get("sources")))
    sources = [s for s in all_sources if not s["url"] or url_identity(s["url"]) in allowed_urls]
    removed_urls = list(dict.fromkeys(
        removed_urls + [s["url"] for s in all_sources if s not in sources]
    ))

    state.meta.provenance_report = {
        "core_solution": core_solution_report.to_dict() if core_solution_report else None,
        "critical_insights_removed": insights_changed,
        "action_blueprint_removed": blueprint_changed,
        "open_questions_removed": questions_changed,
        "citations_removed": len(removed_urls),
    }
    if removed_urls:
        state.pending_events.append({
            "type": "phase_warning",
            "message": (
                f"{len(removed_urls)} link(s) in the answer were not in the retrieved "
                "sources and were removed."
            ),
        })

    return FinalSolution(
        core_solution=core_solution,
        critical_insights=critical_insights,
        action_blueprint=clean_bp,
        open_questions=open_questions,
        claim_labels=clean_labels,
        meta_audit=MetaCognitiveAudit(
            most_dangerous_assumption=meta_audit_data.get("most_dangerous_assumption", ""),
            dominant_bias=meta_audit_data.get("dominant_bias", ""),
            remaining_uncertainty=meta_audit_data.get("remaining_uncertainty", ""),
            assumption_failure_impact=meta_audit_data.get("assumption_failure_impact", ""),
            non_obvious_insight=meta_audit_data.get("non_obvious_insight", "")
        ),
        sources=sources,
        layout_hints=json_data.get("layout_hints", {}),
        evidence=evidence_bundles,
        scope=scope,
    )

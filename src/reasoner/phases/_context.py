"""The context dict a phase prompt is built from.

Lives in ``phases/`` because prompts are its only consumer, and because the
domain layer may not import ``application`` (audit 8, WS1-5). The domain used to
reach up to ``PipelineService`` for this; ``PipelineService.to_context_dict``
now delegates down to it instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from reasoner.core.constants import TRUNCATION
from reasoner.core.sanitization import neutralize_for_replay, sanitize_filename_for_prompt
from reasoner.domain.models import ClaimLabel

if TYPE_CHECKING:
    from reasoner.domain.pipeline_state import PipelineState

# Where ReasonerPipeline.run appends the rendered attachments to the problem.
ATTACHMENT_BLOCK_START = "\n\n=== ATTACHED FILES"


def to_context_dict(
    state: PipelineState,
    phase: str = "default",
    compression: str = "balanced",
    use_neuro: bool = False,
) -> dict[str, Any]:
    """Serialize PipelineState into a context dict for LLM calls.

    PipelineState.to_summary() provides the raw data; this function applies
    compression, truncation, and field selection.

    Args:
        state: PipelineState to serialize.
        phase: Current phase name (determines what data to include).
        compression: Compression level - "aggressive" | "balanced" | "none".
        use_neuro: If True, use neuro-compression for text content.

    Returns:
        Context dictionary optimized for token efficiency.
    """
    summary = state.to_summary()
    problem = summary["problem"]
    if summary["attachments"]:
        # ReasonerPipeline.run appended the rendered files to the problem for
        # the other phases. Here they are sent once, in the list below: the
        # consumer wraps this whole dict, which would turn the block's own
        # markers into "[delimiter removed]" noise (WS12-3).
        problem = problem.split(ATTACHMENT_BLOCK_START, 1)[0]
    context: dict[str, Any] = {
        "problem": problem,
        "task_type": summary["task_type"],
        "language": summary["language"],
        "reflexion_memory": summary["reflexion_memory"],
    }

    if summary["attachments"]:
        # Uploaded text is caller-controlled. AttachmentRef neutralizes it at
        # the API boundary, but state can also arrive from a resumed file,
        # so it is neutralized again here, and the filename (printed next to
        # it) is reduced to one clean line. No delimiter is added: the one
        # consumer, synthesis_prompt(), wraps the whole context dict as
        # external content, and a nested wrap would be stripped to noise.
        context["attachments"] = [
            {
                "filename": sanitize_filename_for_prompt(a.get("filename", "unknown")),
                "extracted_text": neutralize_for_replay(
                    a.get("extracted_text", "") or "", max_length=TRUNCATION.LARGE_CONTENT
                )[0],
            }
            for a in summary["attachments"]
        ]

    if compression == "aggressive":
        context["problem"] = problem[:TRUNCATION.PROBLEM]
        if phase in ("perspective", "constructive", "destructive", "systemic", "minimalist"):
            context["decomposition_summary"] = _get_decomposition_summary(summary)
        elif phase in ("scoring", "critique"):
            context["candidates_summary"] = _get_candidates_summary(summary, max_candidates=3, max_chars=200)
        elif phase in ("stress_testing",):
            context["top_candidates_summary"] = _get_candidates_summary(summary, max_candidates=2, max_chars=150)
        return context

    def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
        if obj is None:
            return default
        if hasattr(obj, key):
            return getattr(obj, key, default)
        if isinstance(obj, dict):
            return obj.get(key, default)
        return default

    def _get_value(obj: Any) -> Any:
        return obj.value if hasattr(obj, "value") else obj

    content_limit = TRUNCATION.LARGE_CONTENT if phase in ("synthesis", "stress_testing", "verification") else TRUNCATION.CONTENT

    method_states: dict[str, Any] = {
        f"{k}_state" if k not in ("debate", "jury") else (
            "debate_rounds" if k == "debate" else "jury_guidelines"
        ): v
        for k, v in summary["method_state_data"].items()
        # "prism" holds the caller's user id and file ids; its citations reach
        # synthesis through build_synthesis_context (method audit 4, D2).
        if v and k not in ("debate", "jury", "prism")
    }
    mstate = summary["method_state_data"]
    if "jury" in mstate:
        jury = mstate["jury"]
        if jury.get("guidelines"):
            method_states["jury_guidelines"] = jury["guidelines"]
        if jury.get("weighted_ranking"):
            method_states["jury_weighted_ranking"] = jury["weighted_ranking"]
    if "debate" in mstate:
        debate = mstate["debate"]
        if debate.get("rounds"):
            method_states["debate_rounds"] = debate["rounds"]

    web_results = [
        f"{r.get('title', 'Unknown')}: {r.get('snippet', '')[:TRUNCATION.SNIPPET]}"
        for r in (summary["web_discovery_results"] or [])
    ] or None
    if web_results:
        method_states["web_discovery_results"] = web_results
    context.update(method_states)

    decomp = summary["decomposition"]
    candidates_data = summary["candidates"] or []
    top_candidates_data = summary["top_candidates"] or []
    scores_data = summary["scores"] or []
    stress_data = summary["stress_results"] or []

    context.update({
        "sub_problems": [
            {
                "id": _get_attr(sp, "id"),
                "description": (_get_attr(sp, "description", "")[:TRUNCATION.API_STORAGE] if use_neuro
                                else _get_attr(sp, "description", "")),
                "inputs": _get_attr(sp, "inputs", []),
                "outputs": _get_attr(sp, "outputs", []),
                "constraints": _get_attr(sp, "constraints", []),
            }
            for sp in _get_attr(decomp, "sub_problems", [])
        ],
        "assumptions": [
            {"text": (_get_attr(a, "text", "")[:TRUNCATION.ASSUMPTION] if use_neuro
                      else _get_attr(a, "text", "")),
             "label": _get_value(_get_attr(a, "label", ClaimLabel.UNKNOWN))}
            for a in _get_attr(decomp, "assumptions", [])
        ],
        "candidates": [
            {
                "perspective": _get_value(_get_attr(c, "perspective")),
                "content": str(_get_attr(c, "content", "") or "")[:content_limit],
                "key_insights": (_get_attr(c, "key_insights", [])[:TRUNCATION.KEY_INSIGHTS]
                                 if use_neuro else _get_attr(c, "key_insights", [])),
            }
            for c in (
                candidates_data if phase == "synthesis" and candidates_data
                else top_candidates_data or candidates_data
            )
        ],
        "scores": [
            {
                "perspective": _get_value(_get_attr(s, "perspective")),
                "total": round(_get_attr(s, "total", 0), 2),
                "bias_flags": _get_attr(s, "bias_flags", []),
            }
            for s in scores_data
        ],
        "stress_results": [
            {
                "scenario": _get_value(_get_attr(sr, "scenario")),
                "survival_rate": _get_attr(sr, "survival_rate", 0),
                "failure_mode": (_get_attr(sr, "failure_mode", "")[:TRUNCATION.SESSION_EXCERPT]
                                 if use_neuro else _get_attr(sr, "failure_mode", "")),
                "recovery_path": (_get_attr(sr, "recovery_path", "")[:TRUNCATION.SESSION_EXCERPT]
                                  if use_neuro else _get_attr(sr, "recovery_path", "")),
                "perspective": _get_attr(sr, "perspective", ""),
            }
            for sr in stress_data
        ],
    })

    gc_data = summary["generation_candidates"] or []
    cs_data = summary["critic_scores"] or []
    vr_data = summary["verification_results"] or []

    context.update({
        "generation_candidates": [
            {
                "generator_id": gc.generator_id,
                "model_used": gc.model_used,
                "solution": gc.solution[:TRUNCATION.SOLUTION],
                "confidence": gc.confidence,
                "key_claims": gc.key_claims[:TRUNCATION.KEY_INSIGHTS] if use_neuro else gc.key_claims,
                "approach_summary": gc.approach_summary[:TRUNCATION.API_STORAGE] if use_neuro else gc.approach_summary,
            }
            for gc in gc_data
        ],
        "critic_scores": [
            {
                "critic_id": cs.critic_id,
                "critic_model": cs.critic_model,
                "candidate_scores": {
                    gen_id: {
                        "factuality": ds.factuality,
                        "reasoning": ds.reasoning,
                        "completeness": ds.completeness,
                        "helpfulness": ds.helpfulness,
                        "total": round(ds.total, 2),
                    }
                    for gen_id, ds in cs.candidate_scores.items()
                },
                "ranking": cs.ranking,
                "dissenting_note": cs.dissenting_note[:TRUNCATION.SESSION_EXCERPT] if use_neuro else cs.dissenting_note,
            }
            for cs in cs_data
        ],
        "verification_results": [
            {
                "claim": vr.claim[:TRUNCATION.API_STORAGE] if use_neuro else vr.claim,
                "source_generator": vr.source_generator,
                "verdict": vr.verdict.value,
                "evidence": vr.evidence[:TRUNCATION.API_STORAGE] if use_neuro else vr.evidence,
                "confidence": vr.confidence,
            }
            for vr in vr_data
        ],
    })

    return context


def _get_decomposition_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Get condensed decomposition summary for token efficiency."""
    decomp = summary.get("decomposition")
    if not decomp:
        return {}
    return {
        "causal_chain_length": len(decomp.sub_problems) if hasattr(decomp, "sub_problems") else 0,
        "key_assumptions": [
            {"text": a.text[:TRUNCATION.SESSION_EXCERPT], "label": a.label.value}
            for a in (decomp.assumptions[:TRUNCATION.KEY_INSIGHTS] if decomp.assumptions else [])
        ],
    }


def _get_candidates_summary(
    summary: dict[str, Any],
    max_candidates: int = 3,
    max_chars: int = 200,
) -> list[dict]:
    """Get condensed candidates summary for token efficiency."""
    candidates = summary.get("top_candidates") or summary.get("candidates") or []
    return [
        {
            "perspective": c.perspective.value,
            "one_liner": c.content[:max_chars],
            "key_insights": c.key_insights[:TRUNCATION.MEMORY],
        }
        for c in candidates[:max_candidates]
    ]

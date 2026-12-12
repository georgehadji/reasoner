"""Phase-5 and synthesis SSE serializers, plus the shared ``_get_v`` reader.

Moved out of ``serializers.py`` (audit 8 WS12-14), which re-exports every name
here. ``_get_v`` lives here so the two modules share it without an import cycle.
"""

from __future__ import annotations

from typing import Any

from reasoner.domain.pipeline_state import PipelineState


def _get_v(obj, key, default=None):
    if obj is None: return default
    if isinstance(obj, dict):
        val = obj.get(key, default)
        return default if val is None else val
    val = getattr(obj, key, default)
    return default if val is None else val


def _ser_citations(state: PipelineState) -> list[dict]:
    # Only the research flow writes "prism"; any other method_state lacks it.
    prism = (_get_v(state, "method_state", None) or {}).get("prism") or {}
    return prism.get("citations", [])


def _ser_5(state: PipelineState) -> dict:
    # ── Writing flow — Humanize (check first: most recent state wins) ──
    writing = _get_v(state, 'writing_state', {})
    if writing and writing.get("humanized_article"):
        return {
            "writing_state": {
                "humanized_article": writing["humanized_article"],
                "ai_tells_found": writing.get("ai_tells_found", []),
                "humanize_skipped": writing.get("humanize_skipped", False),
                "humanize_skip_reason": writing.get("humanize_skip_reason", ""),
                # This branch returns before the Final Assembly branch below, and
                # it serves article phases 6, 7 and 8 as well as the writing
                # flow. Without this line the bibliography disappears from the
                # payload of every phase after the humanize pass has run.
                "sources_cited": writing.get("sources_cited", []),
                # The article's answer card is one of those phases, so it needs
                # what the Final Assembly branch below sends as well.
                "title": writing.get("title", ""),
                "claim_traceability": writing.get("claim_traceability", []),
                "metrics": writing.get("metrics", {}),
            },
            "tokens": state.phase_tokens.get("Phase 5.5: Humanize", {"input": 0, "output": 0}),
        }

    # ── Writing flow — Final Assembly ──
    if writing and writing.get("final_article"):
        return {
            "writing_state": {
                "final_article": writing["final_article"],
                "title": writing.get("title", ""),
                "sources_cited": writing.get("sources_cited", []),
                "claim_traceability": writing.get("claim_traceability", []),
                "metrics": writing.get("metrics", {}),
                "humanize_skipped": writing.get("humanize_skipped", False),
                "humanize_skip_reason": writing.get("humanize_skip_reason", ""),
            },
            "tokens": state.phase_tokens.get("Phase 5: Final Assembly", {"input": 0, "output": 0}),
        }

    # ── Method-specific Phase 5 data ──
    cove = _get_v(state, 'cove_state', {})
    if cove and cove.get("revised_answer"):
        return {
            "cove_state": {
                "revised_answer": cove["revised_answer"],
                "changes_made": cove.get("changes_made", []),
                "remaining_uncertainties": cove.get("remaining_uncertainties", []),
            },
            "tokens": state.phase_tokens.get("Phase 5: Final Revision", {"input": 0, "output": 0}),
        }

    pre_mortem = _get_v(state, 'pre_mortem_state', {})
    if pre_mortem and pre_mortem.get("hardened_solution"):
        return {
            "pre_mortem_state": {
                "hardened_solution": pre_mortem["hardened_solution"],
                "safeguards": pre_mortem.get("safeguards", []),
                "checkpoints": pre_mortem.get("checkpoints", []),
                "rollback_plan": pre_mortem.get("rollback_plan", ""),
            },
            "tokens": state.phase_tokens.get("Phase 5: Hardened Redesign", {"input": 0, "output": 0}),
        }

    bayesian = _get_v(state, 'bayesian_state', {})
    if bayesian and bayesian.get("sensitivity_results"):
        return {
            "bayesian_state": {
                "sensitivity_results": bayesian["sensitivity_results"],
                "most_sensitive_assumption": bayesian.get("most_sensitive_assumption", ""),
            },
            "tokens": state.phase_tokens.get("Phase 5: Sensitivity Analysis", {"input": 0, "output": 0}),
        }

    dialectical = _get_v(state, 'dialectical_state', {})
    if dialectical and dialectical.get("aufhebung"):
        return {
            "dialectical_state": {
                "aufhebung": dialectical["aufhebung"],
                "preserved_from_thesis": dialectical.get("preserved_from_thesis", []),
                "preserved_from_antithesis": dialectical.get("preserved_from_antithesis", []),
                "transcended": dialectical.get("transcended", ""),
                "new_insights": dialectical.get("new_insights", []),
            },
            "tokens": state.phase_tokens.get("Phase 5: Aufhebung", {"input": 0, "output": 0}),
        }

    analogical = _get_v(state, 'analogical_state', {})
    if analogical and analogical.get("transferred_solution"):
        return {
            "analogical_state": {
                "transferred_solution": analogical["transferred_solution"],
                "transfer_steps": analogical.get("transfer_steps", []),
                "adaptations_required": analogical.get("adaptations_required", []),
                "broken_analogies": analogical.get("broken_analogies", []),
                "transfer_confidence": analogical.get("transfer_confidence", ""),
                "caveats": analogical.get("caveats", []),
            },
            "tokens": state.phase_tokens.get("Phase 5: Transfer", {"input": 0, "output": 0}),
        }

    tot = _get_v(state, 'tot_state', {})
    if tot and tot.get("backtrack_decision"):
        return {
            "tot_state": {
                "backtrack_decision": tot["backtrack_decision"],
                "final_path": tot.get("final_path", []),
                "tot_confidence": tot.get("tot_confidence", 0.0),
            },
            "tokens": state.phase_tokens.get("Phase 5: Backtrack", {"input": 0, "output": 0}),
        }

    delphi = _get_v(state, 'delphi_state', {})
    if delphi and (delphi.get("consensus") or delphi.get("dissent")):
        # Phases 5, 5.2 (round 3) and 5.5 (dissent) all serialize through here.
        keys = ("consensus", "converged", "round_3_estimates", "dissent")
        result = {"delphi_state": {k: delphi[k] for k in keys if k in delphi}}
        result["tokens"] = state.phase_tokens.get("Phase 5: Convergence", {"input": 0, "output": 0})
        return result

    coding = _get_v(state, 'coding_state', {})
    if coding and coding.get("final_files"):
        return {
            "coding_state": {
                "final_files": [
                    # The content is the run's answer: Final Assembly is the
                    # coding flow's last phase, so without it the UI has no code.
                    {
                        "path": f.get("path", ""),
                        "content": f.get("content", ""),
                        "language": f.get("language") or coding.get("language", ""),
                        "changed": f.get("changed", False),
                    }
                    for f in coding["final_files"]
                ],
                "readme": coding.get("readme", ""),
                "fixes_applied": coding.get("fixes_applied", []),
                "known_limitations": coding.get("known_limitations", []),
                "language": coding.get("language", ""),
                "framework": coding.get("framework", ""),
            },
            "tokens": state.phase_tokens.get("Phase 5: Final Assembly", {"input": 0, "output": 0}),
        }

    return _ser_run_extras(state)


def _ser_run_extras(state: PipelineState) -> dict:
    """Run-wide data a final phase carries beside its answer: citations, pivot."""
    extras: dict[str, Any] = {}
    citations = _ser_citations(state)
    if citations:
        extras["citations"] = citations
    cross_lang = _ser_cross_language(state)
    if cross_lang:
        extras["cross_language"] = cross_lang
    return extras


def _ser_egress_rewrite(state: PipelineState) -> dict:
    """Serialize the Layer B rewrite outcome, or {} when the phase didn't run."""
    provenance = _get_v(_get_v(state, "meta", None), "provenance_report", {})
    if not isinstance(provenance, dict):
        return {}
    return provenance.get("egress_rewrite", {})


def _ser_cross_language(state: PipelineState) -> dict:
    """Serialize the cross-language pivot metadata, or {} when no pivot ran.

    Keys mirror what _phase_cross_language_translate_in/out actually write to
    cross_language_state. The previous inline version in _ser_synthesis asked
    for target_language/back_translated, which the pipeline never sets, so it
    emitted two constant-empty fields and dropped original_problem -- leaving
    the client unable to show what the user originally typed.
    """
    cross_lang = _get_v(state, "cross_language_state", {})
    if not cross_lang or not cross_lang.get("source_language"):
        return {}
    return {
        "source_language": cross_lang["source_language"],
        "original_problem": cross_lang.get("original_problem", ""),
        "direction": cross_lang.get("direction", ""),
        "translated": bool(
            cross_lang.get("translated_problem") or cross_lang.get("translated_synthesis")
        )
        or cross_lang.get("direction") == "out",
    }


def _ser_synthesis(state: PipelineState) -> dict:
    """Universal Synthesis serializer."""
    # ── Default (Synthesis) ──
    # Check final_solution first so the Synthesis phase shows the clean synthesized
    # output.  writing_state.final_article is the fallback for Final Assembly.
    fs = _get_v(state, "final_solution")
    if fs is not None:
        meta = _get_v(fs, "meta_audit", {})

        # Action blueprint handling
        raw_bp = _get_v(fs, "action_blueprint", [])
        clean_bp = []
        for step in (raw_bp if isinstance(raw_bp, list) else []):
            if isinstance(step, dict):
                # Only accept dicts that have at least one expected key or a non-empty action
                if not any(
                    k in step
                    for k in (
                        "step",
                        "action",
                        "time_horizon",
                        "go_criteria",
                        "fallback",
                    )
                ):
                    continue
                entry = {
                    "step": _get_v(step, "step", ""),
                    "action": _get_v(step, "action", ""),
                    "time_horizon": _get_v(step, "time_horizon", ""),
                    "go_criteria": _get_v(step, "go_criteria", ""),
                    "fallback": _get_v(step, "fallback", ""),
                }
                if entry["step"] or entry["action"]:
                    clean_bp.append(entry)
            elif step is not None and str(step).strip():
                clean_bp.append(
                    {
                        "step": "",
                        "action": str(step).strip(),
                        "time_horizon": "",
                        "go_criteria": "",
                        "fallback": "",
                    }
                )

        # Claim labels handling
        raw_labels = _get_v(fs, "claim_labels", {})
        clean_labels = {
            k: (v.value if hasattr(v, "value") else str(v))
            for k, v in (
                raw_labels.items() if isinstance(raw_labels, dict) else {}
            )
        }

        # Aggregate tokens across all phases
        total_input = sum(t.get("input", 0) for t in state.phase_tokens.values())
        total_output = sum(t.get("output", 0) for t in state.phase_tokens.values())

        # Build meta_audit only when source data exists
        meta_audit: dict[str, Any] = {}
        if meta:
            meta_audit = {
                "most_dangerous_assumption": _get_v(
                    meta, "most_dangerous_assumption", ""
                ),
                "dominant_bias": _get_v(meta, "dominant_bias", ""),
                "remaining_uncertainty": _get_v(meta, "remaining_uncertainty", ""),
                "assumption_failure_impact": _get_v(
                    meta, "assumption_failure_impact", ""
                ),
                "non_obvious_insight": _get_v(meta, "non_obvious_insight", ""),
            }

        # W2 premise audit (docs/plans/sycophancy-mitigation.md §2d) — the
        # load-bearing, user-origin premises the synthesis was built on, so an
        # API/MCP consumer sees what was taken on trust alongside the answer.
        dec = _get_v(state, 'decomposition')
        raw_assumptions = _get_v(dec, 'assumptions', []) if dec is not None else []
        premises: list[dict[str, Any]] = []
        if raw_assumptions:
            from reasoner.core.parsing import _parse_premises
            premises = [
                {
                    "text": p.text,
                    "origin": p.origin,
                    "label": p.label.value,
                    "load_bearing": p.load_bearing,
                    "falsifier": p.falsifier,
                    "resolvable_by": p.resolvable_by,
                }
                for p in _parse_premises(raw_assumptions)
                if p.origin in ("user_stated", "user_implied")
            ]

        result = {
            "core_solution": _get_v(fs, "core_solution", ""),
            "critical_insights": _get_v(fs, "critical_insights", []),
            "action_blueprint": clean_bp,
            "open_questions": _get_v(fs, "open_questions", []),
            "claim_labels": clean_labels,
            "scope": _get_v(fs, "scope", {}) or {},
            "reliability": _get_v(fs, "reliability", {}) or {},
            "premises": premises,
            # EvidenceBundle dataclasses from synthesis_phase; a resumed state
            # may already hold plain dicts. The SSE encoder takes neither raw.
            "evidence": {
                claim: bundle.to_dict() if hasattr(bundle, "to_dict") else bundle
                for claim, bundle in (_get_v(fs, "evidence", {}) or {}).items()
            },
            # Already filtered by synthesis_phase to URLs the run retrieved.
            "sources": _get_v(fs, "sources", []),
            "meta_audit": meta_audit,
            "layout_hints": _get_v(fs, "layout_hints", {}),
            "tokens": {"input": total_input, "output": total_output},
        }

        # Cross-language metadata, and the research flow's Prism citations,
        # which rode this step's payload while it was serialized by _ser_5.
        result.update(_ser_run_extras(state))

        # Provenance/watermark scrub report (domain.watermark, set in synthesis_phase.py) --
        # written onto state.meta but otherwise never left it; the frontend has
        # nothing to show a ProvenanceBadge for without this.
        provenance_report = _get_v(_get_v(state, "meta", None), "provenance_report", {})
        if provenance_report:
            result["provenance_report"] = provenance_report

        return result

    writing = _get_v(state, "writing_state", {})
    if writing and writing.get("humanized_article"):
        return {
            "writing_state": {
                "final_article": writing["humanized_article"],
                "ai_tells_found": writing.get("ai_tells_found", []),
                "metrics": writing.get("metrics", {}),
                "cove_changes_made": writing.get("cove_changes_made", []),
            },
            "tokens": state.phase_tokens.get(
                "Phase 5.5: Humanize", {"input": 0, "output": 0}
            ),
        }
    if writing and writing.get("final_article"):
        return {
            "writing_state": {
                "final_article": writing["final_article"],
                "final_abstract": writing.get("final_abstract", ""),
                "sources_cited": writing.get("sources_cited", []),
                "confidence_notice": writing.get("confidence_notice", ""),
                "final_word_count": writing.get("final_word_count", 0),
                "metrics": writing.get("metrics", {}),
                "claim_traceability": writing.get("claim_traceability", []),
                "gaps_noted": writing.get("gaps_noted", []),
                "sot_skeleton": writing.get("sot_skeleton", []),
                "sot_sections": writing.get("sot_sections", []),
                "pre_mortem": writing.get("pre_mortem", {}),
                "cove_changes_made": writing.get("cove_changes_made", []),
            },
            "tokens": state.phase_tokens.get(
                "Phase 5: Final Assembly", {"input": 0, "output": 0}
            ),
        }

    # Synthesis produced nothing: still send what the run gathered.
    return _ser_run_extras(state)


# _event is re-exported from sse_utils (imported at top of file).

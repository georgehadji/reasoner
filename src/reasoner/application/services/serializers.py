from __future__ import annotations

from reasoner.application.services.serializers_synthesis import (  # noqa: F401  (re-exported)
    _get_v,
    _ser_5,
    _ser_citations,
    _ser_cross_language,
    _ser_egress_rewrite,
    _ser_run_extras,
    _ser_synthesis,
)
from reasoner.domain.pipeline_state import PipelineState


def _ser_2(state: PipelineState) -> dict:
    # ── Method-specific Phase 2 data ──
    scientific = _get_v(state, 'scientific_state', {})
    if scientific and scientific.get("hypotheses"):
        return {
            "scientific_state": {"hypotheses": scientific["hypotheses"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    socratic = _get_v(state, 'socratic_state', {})
    if socratic and socratic.get("questions"):
        return {
            "socratic_state": {"questions": socratic["questions"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    pre_mortem = _get_v(state, 'pre_mortem_state', {})
    if pre_mortem and pre_mortem.get("failure_narrative"):
        return {
            "pre_mortem_state": {"failure_narrative": pre_mortem["failure_narrative"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    bayesian = _get_v(state, 'bayesian_state', {})
    if bayesian and bayesian.get("hypotheses_with_priors"):
        return {
            "bayesian_state": {"hypotheses_with_priors": bayesian["hypotheses_with_priors"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    dialectical = _get_v(state, 'dialectical_state', {})
    if dialectical and dialectical.get("thesis"):
        return {
            "dialectical_state": {
                "thesis": dialectical["thesis"],
                "key_commitments": dialectical.get("key_commitments", []),
                "thesis_assumptions": dialectical.get("thesis_assumptions", []),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    analogical = _get_v(state, 'analogical_state', {})
    if analogical and analogical.get("abstract_structure"):
        return {
            "analogical_state": {
                "abstract_structure": analogical["abstract_structure"],
                "constraints": analogical.get("constraints", []),
                "objectives": analogical.get("objectives", []),
                "actors": analogical.get("actors", []),
                "core_dynamics": analogical.get("core_dynamics", []),
                "structural_type": analogical.get("structural_type", ""),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    debate = _get_v(state, 'debate_rounds', [])
    if debate:
        return {
            "debate_rounds": debate,
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    cove = _get_v(state, 'cove_state', {})
    if cove and cove.get("draft_answer"):
        return {
            "cove_state": {
                "draft_answer": cove["draft_answer"],
                "claims": cove.get("claims", []),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    sot = _get_v(state, 'sot_state', {})
    if sot and sot.get("sub_problems"):
        return {
            "sot_state": {"sub_problems": sot["sub_problems"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    tot = _get_v(state, 'tot_state', {})
    if tot and tot.get("decision_points"):
        return {
            "tot_state": {"decision_points": tot["decision_points"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    pot = _get_v(state, 'pot_state', {})
    if pot and pot.get("code"):
        return {
            "pot_state": {
                "code": pot["code"],
                "explanation": pot.get("explanation", ""),
                "expected_output_type": pot.get("expected_output_type", ""),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    sd = _get_v(state, 'self_discover_state', {})
    if sd and sd.get("selected_modules"):
        return {
            "self_discover_state": {
                "selected_modules": sd["selected_modules"],
                "composition_strategy": sd.get("composition_strategy", ""),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    delphi = _get_v(state, 'delphi_state', {})
    if delphi and delphi.get("round_1_estimates"):
        return {
            "delphi_state": {"round_1_estimates": delphi["round_1_estimates"]},
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    # ── Research Phase 2: deep web search results ────────────────────────────
    research_results = _get_v(state, 'web_discovery_results', [])
    if research_results and getattr(state, 'method', None) == "research":
        clean = [r for r in research_results if r.get("url") and r.get("title")][:20]
        return {
            "web_discovery_results": clean,
            "tokens": next(
                (v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")),
                {"input": 0, "output": 0},
            ),
        }

    # ── Brainstorming Phase 2: raw VS idea pool ───────────────────────────────
    bs = _get_v(state, 'brainstorming_state', {})
    if bs and bs.get("raw_ideas"):
        return {
            "brainstorming_state": {
                "raw_ideas": bs["raw_ideas"],
                "raw_idea_count": bs.get("raw_idea_count", 0),
            },
            "tokens": next(
                (v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")),
                {"input": 0, "output": 0},
            ),
        }

    coding = _get_v(state, 'coding_state', {})
    if coding and coding.get("spec"):
        return {
            "coding_state": {
                "spec": coding["spec"],
                "language": coding.get("language", ""),
                "framework": coding.get("framework", ""),
                "files_to_generate": coding.get("files_to_generate", []),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    writing = _get_v(state, 'writing_state', {})
    if writing and "retrieved_sources" in writing:
        # "Retrieve Sources" phase completed — show sources, not subquestions
        return {
            "writing_state": {
                "retrieved_sources": [
                    {
                        "title": s.get("title", ""),
                        "url": s.get("url", ""),
                        "date": s.get("date", ""),
                        "excerpt": s.get("excerpt", "")[:300],
                        "authority_score": s.get("authority_score", 0.0),
                        "source_type": s.get("source_type", "website"),
                    }
                    for s in writing["retrieved_sources"][:20]
                ],
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2.5:")), {"input": 0, "output": 0}),
        }
    if writing and writing.get("subquestions"):
        return {
            "writing_state": {
                "subquestions": writing["subquestions"],
                "topic": writing.get("topic", ""),
                "definitions_required": writing.get("definitions_required", []),
                "unknowns": writing.get("unknowns", []),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }
    if writing and writing.get("outline"):
        return {
            "writing_state": {
                "outline": writing["outline"],
                "suggested_title": writing.get("suggested_title", ""),
                "total_word_count": writing.get("total_word_count", 0),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
        }

    # ── Default (Multi-Perspective / Jury / etc.) ──
    candidates = _get_v(state, 'candidates', [])
    gen_candidates = _get_v(state, 'generation_candidates', [])

    result = {
        "candidates": [
            {
                "perspective": (lambda x: x.value if hasattr(x, 'value') else str(x))(_get_v(c, 'perspective', '')),
                "content": _get_v(c, 'content', ''),
                "key_insights": _get_v(c, 'key_insights', []),
                "model_used": _get_v(c, 'model_used', ''),
            } for c in candidates
        ],
        "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 2:")), {"input": 0, "output": 0}),
    }

    if gen_candidates:
        result["generation_candidates"] = [
            {
                "generator_id": _get_v(gc, 'generator_id', ''),
                "model_used": _get_v(gc, 'model_used', ''),
                "solution": _get_v(gc, 'solution', ''),
                "confidence": _get_v(gc, 'confidence', 0),
                "key_claims": _get_v(gc, 'key_claims', []),
                "approach_summary": _get_v(gc, 'approach_summary', ''),
            } for gc in gen_candidates
        ]

    # Include web discovery results for research method phases
    web_discovery = _get_v(state, 'web_discovery_results', [])
    if web_discovery:
        result["web_discovery_results"] = web_discovery

    return result

def _ser_3(state: PipelineState) -> dict:
    # ── Method-specific Phase 3 data ──
    scientific = _get_v(state, 'scientific_state', {})
    if scientific and scientific.get("test_results"):
        return {
            "scientific_state": {"test_results": scientific["test_results"]},
            "tokens": state.phase_tokens.get("Phase 3: Falsification Tests", {"input": 0, "output": 0}),
        }

    socratic = _get_v(state, 'socratic_state', {})
    if socratic and socratic.get("answers"):
        # Phase 2 already showed the first round's questions; Phase 3 adds the follow-ups.
        follow_ups = [
            q for q in socratic.get("questions") or []
            if isinstance(q, dict) and q.get("round", 1) != 1
        ]
        socratic_out = {
            "answers": socratic["answers"],
            "rounds_completed": socratic.get("rounds_completed"),
            "elenchus_stop_reason": socratic.get("elenchus_stop_reason"),
        }
        if follow_ups:
            socratic_out["questions"] = follow_ups
        return {
            "socratic_state": socratic_out,
            "tokens": state.phase_tokens.get("Phase 3: Dialectic Answers", {"input": 0, "output": 0}),
        }

    pre_mortem = _get_v(state, 'pre_mortem_state', {})
    if pre_mortem and pre_mortem.get("root_cause"):
        return {
            "pre_mortem_state": {"root_cause": pre_mortem["root_cause"]},
            "tokens": state.phase_tokens.get("Phase 3: Root Cause Analysis", {"input": 0, "output": 0}),
        }

    bayesian = _get_v(state, 'bayesian_state', {})
    if bayesian and bayesian.get("evidence_likelihoods"):
        return {
            "bayesian_state": {
                "evidence_likelihoods": bayesian["evidence_likelihoods"],
                "observations": bayesian.get("observations", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Likelihood Update", {"input": 0, "output": 0}),
        }

    dialectical = _get_v(state, 'dialectical_state', {})
    if dialectical and dialectical.get("antithesis"):
        return {
            "dialectical_state": {
                "antithesis": dialectical["antithesis"],
                "contradictions_exposed": dialectical.get("contradictions_exposed", []),
                "negated_commitments": dialectical.get("negated_commitments", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Antithesis", {"input": 0, "output": 0}),
        }

    analogical = _get_v(state, 'analogical_state', {})
    if analogical and analogical.get("source_domains"):
        return {
            "analogical_state": {"source_domains": analogical["source_domains"]},
            "tokens": state.phase_tokens.get("Phase 3: Domain Search", {"input": 0, "output": 0}),
        }

    debate = _get_v(state, 'debate_rounds', [])
    if debate and len(debate) > 1:
        return {
            "debate_rounds": debate,
            "tokens": state.phase_tokens.get("Phase 3: Rebuttals", {"input": 0, "output": 0}),
        }

    cove = _get_v(state, 'cove_state', {})
    if cove and cove.get("verification_questions"):
        return {
            "cove_state": {"verification_questions": cove["verification_questions"]},
            "tokens": state.phase_tokens.get("Phase 3: Verification", {"input": 0, "output": 0}),
        }

    sot = _get_v(state, 'sot_state', {})
    if sot and sot.get("solutions"):
        return {
            "sot_state": {"solutions": sot["solutions"]},
            "tokens": state.phase_tokens.get("Phase 3: Solve", {"input": 0, "output": 0}),
        }

    critic_scores = _get_v(state, 'critic_scores', [])
    if critic_scores:
        serialized_scores = []
        for cs in critic_scores:
            candidate_scores = _get_v(cs, 'candidate_scores', {})
            serialized_candidates = {}

            # Extract items from candidate_scores safely
            items = candidate_scores.items() if hasattr(candidate_scores, 'items') else []
            for gid, ds in items:
                serialized_candidates[gid] = {
                    "factuality": _get_v(ds, 'factuality'),
                    "reasoning": _get_v(ds, 'reasoning'),
                    "completeness": _get_v(ds, 'completeness'),
                    "helpfulness": _get_v(ds, 'helpfulness'),
                    "total": _get_v(ds, 'total'),
                }

            serialized_scores.append({
                "critic_id": _get_v(cs, 'critic_id'),
                "critic_model": _get_v(cs, 'critic_model'),
                "candidate_scores": serialized_candidates,
                "ranking": _get_v(cs, 'ranking'),
                "dissenting_note": _get_v(cs, 'dissenting_note'),
            })

        return {
            "critic_scores": serialized_scores,
            "tokens": state.phase_tokens.get("Phase 3: Critic Pool", {"input": 0, "output": 0}),
        }

    tot = _get_v(state, 'tot_state', {})
    if tot and tot.get("current_candidates"):
        return {
            "tot_state": {
                "current_candidates": tot["current_candidates"],
                "current_path": tot.get("current_path", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Generate", {"input": 0, "output": 0}),
        }

    pot = _get_v(state, 'pot_state', {})
    if pot and pot.get("execution_output") is not None:
        return {
            "pot_state": {
                "execution_output": pot["execution_output"],
                "execution_success": pot.get("execution_success", False),
                "execution_error": pot.get("execution_error", ""),
                "intermediate_steps": pot.get("intermediate_steps", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Execute", {"input": 0, "output": 0}),
        }

    sd = _get_v(state, 'self_discover_state', {})
    if sd and sd.get("adapted_modules"):
        return {
            "self_discover_state": {"adapted_modules": sd["adapted_modules"]},
            "tokens": state.phase_tokens.get("Phase 3: Adapt Modules", {"input": 0, "output": 0}),
        }

    delphi = _get_v(state, 'delphi_state', {})
    if delphi and delphi.get("aggregated_stats"):
        return {
            "delphi_state": {"aggregated_stats": delphi["aggregated_stats"]},
            "tokens": state.phase_tokens.get("Phase 3: Aggregation", {"input": 0, "output": 0}),
        }

    # ── Brainstorming Phase 3: clusters + scoring ─────────────────────────────
    bs = _get_v(state, 'brainstorming_state', {})
    if bs and bs.get("clusters"):
        return {
            "brainstorming_state": {
                "clusters": bs["clusters"],
                "top_ideas": bs.get("top_ideas", []),
                "deduplicated_count": bs.get("deduplicated_count", 0),
            },
            "tokens": next(
                (v for k, v in state.phase_tokens.items() if k.startswith("Phase 3:")),
                {"input": 0, "output": 0},
            ),
        }

    coding = _get_v(state, 'coding_state', {})
    if coding and coding.get("generated_files"):
        return {
            "coding_state": {
                "generated_files": [
                    {"path": f.get("path", ""), "language": f.get("language", ""), "key_decisions": f.get("key_decisions", [])}
                    for f in coding["generated_files"]
                ],
                "review": coding.get("review", {}),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 3:")), {"input": 0, "output": 0}),
        }

    writing = _get_v(state, 'writing_state', {})
    if writing and "cove_draft_claims" in writing:
        return {
            "writing_state": {
                "cove_draft_claims": writing.get("cove_draft_claims", []),
                "cove_verification_questions": writing.get("cove_verification_questions", []),
                "cove_verification_answers": writing.get("cove_verification_answers", []),
                "claims": writing.get("claims", []),
                "cove_changes_made": writing.get("cove_changes_made", []),
                "cove_remaining_uncertainties": writing.get("cove_remaining_uncertainties", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Extract Claims (CoVE)", {"input": 0, "output": 0}),
        }
    if writing and "claims" in writing:
        return {
            "writing_state": {
                "claims": writing.get("claims", []),
                "verifications": writing.get("verifications", []),
                "metrics": writing.get("metrics", {}),
            },
            "tokens": state.phase_tokens.get("Phase 3: Extract Claims", {"input": 0, "output": 0}),
        }
    if writing and writing.get("article"):
        return {
            "writing_state": {
                "article": writing["article"],
                "abstract": writing.get("abstract", ""),
                "draft_word_count": writing.get("draft_word_count", 0),
                "sections_written": writing.get("sections_written", []),
            },
            "tokens": state.phase_tokens.get("Phase 3: Draft Writing", {"input": 0, "output": 0}),
        }

    # ── Default (Critique & Pruning) ──
    scores = _get_v(state, 'scores', [])
    top_candidates = _get_v(state, 'top_candidates', [])
    top_perspectives = {(_get_v(c, 'perspective').value if hasattr(_get_v(c, 'perspective'), 'value') else str(_get_v(c, 'perspective'))) for c in top_candidates}

    result = {
        "scores": [
            {
                "perspective": (lambda x: x.value if hasattr(x, 'value') else str(x))(_get_v(s, 'perspective', '')),
                "logical_consistency": _get_v(s, 'logical_consistency', 0),
                "evidence_support": _get_v(s, 'evidence_support', 0),
                "failure_resilience": _get_v(s, 'failure_resilience', 0),
                "feasibility": _get_v(s, 'feasibility', 0),
                "total": round(_get_v(s, 'total', 0), 2),
                "bias_flags": _get_v(s, 'bias_flags', []),
                "steel_man": _get_v(s, 'steel_man', ''),
                "is_top": (lambda x: x.value if hasattr(x, 'value') else str(x))(_get_v(s, 'perspective')) in top_perspectives,
            } for s in sorted(scores, key=lambda x: _get_v(x, 'total', 0), reverse=True)
        ],
        "tokens": state.phase_tokens.get("Phase 3: Critique & Pruning", {"input": 0, "output": 0}),
    }

    return result

def _ser_4(state: PipelineState) -> dict:
    # ── Method-specific Phase 4 data ──
    cove = _get_v(state, 'cove_state', {})
    if cove and cove.get("verification_answers"):
        return {
            "cove_state": {"verification_answers": cove["verification_answers"]},
            "tokens": state.phase_tokens.get("Phase 4: Verification Answers", {"input": 0, "output": 0}),
        }

    pre_mortem = _get_v(state, 'pre_mortem_state', {})
    if pre_mortem and pre_mortem.get("early_signals"):
        return {
            "pre_mortem_state": {
                "early_signals": pre_mortem["early_signals"],
                "monitoring_cadence": pre_mortem.get("monitoring_cadence", ""),
            },
            "tokens": state.phase_tokens.get("Phase 4: Early Warning Signals", {"input": 0, "output": 0}),
        }

    bayesian = _get_v(state, 'bayesian_state', {})
    if bayesian and bayesian.get("posteriors"):
        return {
            "bayesian_state": {
                "posteriors": bayesian["posteriors"],
                "most_probable": bayesian.get("most_probable", ""),
            },
            "tokens": state.phase_tokens.get("Phase 4: Posterior Analysis", {"input": 0, "output": 0}),
        }

    dialectical = _get_v(state, 'dialectical_state', {})
    if dialectical and (dialectical.get("irreconcilable") or dialectical.get("compatible") or dialectical.get("synthesis_candidates")):
        return {
            "dialectical_state": {
                "irreconcilable": dialectical.get("irreconcilable", []),
                "compatible": dialectical.get("compatible", []),
                "synthesis_candidates": dialectical.get("synthesis_candidates", []),
            },
            "tokens": state.phase_tokens.get("Phase 4: Contradictions", {"input": 0, "output": 0}),
        }

    analogical = _get_v(state, 'analogical_state', {})
    if analogical and analogical.get("analogy_mappings"):
        return {
            "analogical_state": {
                "analogy_mappings": analogical["analogy_mappings"],
                "unmapped_elements": analogical.get("unmapped_elements", []),
                "mapping_quality": analogical.get("mapping_quality", ""),
            },
            "tokens": state.phase_tokens.get("Phase 4: Mapping", {"input": 0, "output": 0}),
        }

    sot = _get_v(state, 'sot_state', {})
    if sot and sot.get("assembled_answer"):
        return {
            "sot_state": {
                "assembled_answer": sot["assembled_answer"],
                "transitions": sot.get("transitions", []),
                "resolved_conflicts": sot.get("resolved_conflicts", []),
            },
            "tokens": state.phase_tokens.get("Phase 4: Assemble", {"input": 0, "output": 0}),
        }

    tot = _get_v(state, 'tot_state', {})
    if tot and tot.get("evaluations"):
        return {
            "tot_state": {
                "evaluations": tot["evaluations"],
                "best_candidate": tot.get("best_candidate", ""),
                "current_path": tot.get("current_path", []),
                "search_incomplete": bool(tot.get("search_incomplete")),
            },
            "tokens": state.phase_tokens.get("Phase 4: Evaluate", {"input": 0, "output": 0}),
        }

    pot = _get_v(state, 'pot_state', {})
    if pot and pot.get("interpretation"):
        return {
            "pot_state": {
                "interpretation": pot["interpretation"],
                "computed_answer": pot.get("computed_answer", ""),
                "caveats": pot.get("caveats", []),
            },
            "tokens": state.phase_tokens.get("Phase 4: Interpret", {"input": 0, "output": 0}),
        }

    sd = _get_v(state, 'self_discover_state', {})
    if sd and sd.get("module_outputs"):
        return {
            "self_discover_state": {
                "module_outputs": sd["module_outputs"],
                "final_answer": sd.get("final_answer", ""),
            },
            "tokens": state.phase_tokens.get("Phase 4: Implement", {"input": 0, "output": 0}),
        }

    delphi = _get_v(state, 'delphi_state', {})
    if delphi and delphi.get("round_2_estimates"):
        return {
            "delphi_state": {"round_2_estimates": delphi["round_2_estimates"]},
            "tokens": state.phase_tokens.get("Phase 4: Round 2 Estimates", {"input": 0, "output": 0}),
        }

    # ── Brainstorming Phase 4: full developments ──────────────────────────────
    bs = _get_v(state, 'brainstorming_state', {})
    if bs and bs.get("developments"):
        return {
            "brainstorming_state": {
                "developments": bs.get("developments", []),
                "top_ideas": bs.get("top_ideas", []),
            },
            "tokens": next(
                (v for k, v in state.phase_tokens.items() if k.startswith("Phase 4:") or k.startswith("Phase 7:")),
                {"input": 0, "output": 0},
            ),
        }

    coding = _get_v(state, 'coding_state', {})
    if coding and coding.get("tests"):
        return {
            "coding_state": {
                "tests": {
                    "test_files": [
                        {"path": tf.get("path", ""), "covers": tf.get("covers", [])}
                        for tf in coding["tests"].get("test_files", [])
                    ],
                    "coverage_estimate": coding["tests"].get("coverage_estimate", ""),
                    "missing_coverage": coding["tests"].get("missing_coverage", []),
                },
                "review": coding.get("review", {}),
            },
            "tokens": next((v for k, v in state.phase_tokens.items() if k.startswith("Phase 4:")), {"input": 0, "output": 0}),
        }

    # Writing flow — SoT synthesis (check before pre_mortem/critic since article persists)
    writing = _get_v(state, 'writing_state', {})
    if writing and (writing.get("article") or writing.get("sot_sections") or writing.get("sections")):
        return {
            "writing_state": {
                "article": writing.get("article", ""),
                "title": writing.get("title", ""),
                "abstract": writing.get("abstract", ""),
                "sections": writing.get("sections", []),
                "sot_skeleton": writing.get("sot_skeleton", []),
                "sot_sections": writing.get("sot_sections", []),
                "gaps_noted": writing.get("gaps_noted", []),
            },
            "tokens": state.phase_tokens.get("Phase 4: Synthesize (SoT)", {"input": 0, "output": 0}),
        }

    # Writing flow — Journal Review (checked before pre_mortem since both may exist)
    if writing and writing.get("critic_corrections"):
        return {
            "writing_state": {
                "critic_corrections": writing["critic_corrections"],
                "critic_score": writing.get("critic_score", 0),
                "must_revise": writing.get("must_revise", False),
            },
            "tokens": state.phase_tokens.get("Phase 4.5: Journal Review", {"input": 0, "output": 0}),
        }

    # Writing flow — Pre-Mortem
    if writing and writing.get("pre_mortem"):
        pm = writing["pre_mortem"]
        return {
            "writing_state": {
                "pre_mortem": {
                    "failure_narrative": pm.get("failure_narrative", ""),
                    "root_causes": pm.get("root_causes", []),
                    "weak_sections": pm.get("weak_sections", []),
                    "challenged_claims": pm.get("challenged_claims", []),
                },
            },
            "tokens": state.phase_tokens.get("Phase 4.25: Pre-Mortem", {"input": 0, "output": 0}),
        }

    if writing and writing.get("factcheck_reviews"):
        return {
            "writing_state": {
                "factcheck_reviews": writing["factcheck_reviews"],
                "overall_confidence": writing.get("overall_confidence", 0.0),
                "hallucination_risk": writing.get("hallucination_risk", "unknown"),
                "needs_rewrite": writing.get("needs_rewrite", False),
            },
            "tokens": state.phase_tokens.get("Phase 4: Fact-Check", {"input": 0, "output": 0}),
        }

    # ── Default (Stress Testing) ──
    stress = _get_v(state, 'stress_results', [])
    verif = _get_v(state, 'verification_results', [])
    meta = _get_v(state, 'meta_evaluation')
    scores = _get_v(state, 'scores', [])

    result = {
        "tests": [
            {
                "scenario": (lambda x: x.value if hasattr(x, 'value') else str(x))(_get_v(sr, 'scenario', '')),
                "survival_rate": _get_v(sr, 'survival_rate', 0),
                "failure_mode": _get_v(sr, 'failure_mode', ''),
                "recovery_path": _get_v(sr, 'recovery_path', ''),
                "perspective": _get_v(sr, 'perspective', ''),
            } for sr in stress
        ],
        "tokens": state.phase_tokens.get("Phase 4: Stress Testing", {"input": 0, "output": 0}),
    }

    if verif:
        result["verification_results"] = [
            {
                "claim": _get_v(vr, 'claim', ''),
                "source_generator": _get_v(vr, 'source_generator', ''),
                "verdict": (lambda x: x.value if hasattr(x, 'value') else str(x))(_get_v(vr, 'verdict', '')),
                "evidence": _get_v(vr, 'evidence', ''),
                "confidence": _get_v(vr, 'confidence', 0),
            } for vr in verif
        ]

    if meta:
        result["meta_evaluation"] = {
            "critic_reliability": _get_v(meta, 'critic_reliability', {}),
            "bias_analysis": _get_v(meta, 'bias_analysis', {}),
            "agreement_rate": _get_v(meta, 'agreement_rate', 0),
            "most_reliable_critic": _get_v(meta, 'most_reliable_critic', ''),
            "least_reliable_critic": _get_v(meta, 'least_reliable_critic', ''),
            "meta_insight": _get_v(meta, 'meta_insight', ''),
        }

    return result

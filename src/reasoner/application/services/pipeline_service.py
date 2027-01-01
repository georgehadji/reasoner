"""Service for creating and managing ReasonerPipeline instances."""

from __future__ import annotations

import logging
from typing import Any

from reasoner.core.parsing import coerce_bool
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.phases._context import to_context_dict as _context_dict
from reasoner.pipeline import ReasonerPipeline

logger = logging.getLogger(__name__)

class PipelineService:
    """Service to create ReasonerPipeline instances."""

    def create_pipeline(
        self,
        router: ProviderRouter,
        preset_name: str | None = None,
        top_k: int = 2,
        parallel_perspectives: bool = True,
        source_type: str = "general",
        domain: str | None = None,
        enhance_prompt: bool = False,
        complexity: str | None = None,
        initial_state: PipelineState | None = None,
        augmentation_methods: list[str] | None = None,
        user_id: str | None = None,
    ) -> ReasonerPipeline:
        """Create a configured ReasonerPipeline instance."""
        return ReasonerPipeline(
            router=router,
            initial_state=initial_state,
            top_k=top_k,
            parallel_perspectives=parallel_perspectives,
            verbose=False,
            preset_name=preset_name,
            source_type=source_type,
            domain=domain,
            enhance_prompt=enhance_prompt,
            complexity=complexity,
            augmentation_methods=augmentation_methods,
            user_id=user_id,
        )

    # ── Context Serialization ────────────────────────────────────────

    @staticmethod
    def to_context_dict(
        state: PipelineState,
        phase: str = "default",
        compression: str = "balanced",
        use_neuro: bool = False,
    ) -> dict[str, Any]:
        """Serialize PipelineState into a context dict for LLM calls.

        Delegates down to ``phases._context``, where the body lives so the
        domain layer never has to reach up here for it (audit 8, WS1-5).
        """
        return _context_dict(state, phase=phase, compression=compression, use_neuro=use_neuro)


import json
from collections import deque
from dataclasses import asdict
from dataclasses import fields as dc_fields
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from reasoner.core.constants import TRUNCATION
from reasoner.domain.core_types import (
    Assumption,
    CriticDimensionScore,
    CriticScore,
    CritiqueScore,
    Decomposition,
    EvidenceBundle,
    FinalSolution,
    GenerationCandidate,
    MetaCognitiveAudit,
    MetaEvaluation,
    ReviewHypothesis,
    ScenarioType,
    SolutionCandidate,
    StressTestResult,
    SubProblem,
    VerificationResult,
)
from reasoner.domain.models import ClaimLabel, PerspectiveRegistry, TaskType



def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


class PipelineSerializationService:
    @staticmethod
    def to_dict(state: PipelineState) -> dict[str, Any]:
        """Serialize complete state to dictionary (for persistence)."""
        def serialize(obj: Any) -> Any:
            if isinstance(obj, Enum):
                return obj.value
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, deque):
                return list(obj)
            if isinstance(obj, list):
                return [serialize(item) for item in obj]
            if isinstance(obj, dict):
                return {k: serialize(v) for k, v in obj.items()}
            if hasattr(obj, '__dataclass_fields__'):
                return {k: serialize(v) for k, v in asdict(obj).items()}
            return obj

        from reasoner.core.logging_utils import redacted_errors

        data = serialize(asdict(state))
        # --save-state writes this to disk; keys echoed in exception text must not.
        core = data.get("core")
        if isinstance(core, dict):
            for key in ("errors", "phase_warnings"):
                if key in core:
                    core[key] = redacted_errors(core[key])
        return data

    @staticmethod
    def save(state: PipelineState, path: str | Path) -> None:
        """
        Save state to JSON file.
        
        Args:
            path: File path to save to
            
        Raises:
            PermissionError: If write permission is denied
            OSError: If disk is full or path is invalid
            TypeError: If state contains non-serializable data
        """
        import logging
        logger = logging.getLogger(__name__)

        path = Path(path)
        if ".." in path.parts:
            raise ValueError("Invalid path: directory traversal not allowed")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(PipelineSerializationService.to_dict(state), f, indent=2, ensure_ascii=False)
            logger.info(f"PipelineState saved to {path}")
        except PermissionError as e:
            logger.error(f"Permission denied saving PipelineState to {path}: {e}")
            raise
        except OSError as e:
            logger.error(f"OS error saving PipelineState to {path}: {e}")
            raise
        except TypeError as e:
            logger.error(f"Cannot serialize PipelineState: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error saving PipelineState to {path}: {e}")
            raise

    @staticmethod
    def load(path: str | Path) -> PipelineState:
        """
        Load state from JSON file.
        
        Args:
            path: File path to load from
            
        Returns:
            Reconstructed PipelineState instance
            
        Raises:
            FileNotFoundError: If the file does not exist
            PermissionError: If read permission is denied
            json.JSONDecodeError: If the file contains invalid JSON
            ValueError: If the file is corrupted or incomplete
        """
        import logging
        logger = logging.getLogger(__name__)

        path = Path(path)
        if ".." in path.parts:
            raise ValueError("Invalid path: directory traversal not allowed")
        try:
            if not path.exists():
                raise FileNotFoundError(f"PipelineState file not found: {path}")

            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(
                    f"expected a saved state object, found a JSON {type(data).__name__}"
                )

            state = PipelineSerializationService._from_dict(data)
            logger.info(f"PipelineState loaded from {path}")
            return state
        except FileNotFoundError:
            raise
        except PermissionError as e:
            logger.error(f"Permission denied loading PipelineState from {path}: {e}")
            raise
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in PipelineState file {path}: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error loading PipelineState from {path}: {e}")
            raise ValueError(f"Failed to load PipelineState: {e}") from e

    @staticmethod
    def _from_dict(data: dict[str, Any]) -> PipelineState:
        """Deserialize dictionary to PipelineState with proper type reconstruction."""
        # ── Phase A: Migrate old flat-format to new nested structure FIRST ──
        # This ensures all downstream reconstruction works on the new layout.

        # Migrate old-format flat method state fields into method_state
        _METHOD_KEYS = [
            'jury_guidelines', 'debate_rounds', 'scientific_state',
            'socratic_state', 'jury_weighted_ranking', 'pre_mortem_state',
            'bayesian_state', 'dialectical_state', 'analogical_state',
            'delphi_state', 'cove_state', 'sot_state', 'tot_state', 'pot_state',
            'self_discover_state', 'writing_state', 'coding_state',
            'brainstorming_state', 'cross_language_state',
        ]
        if 'method_state' not in data:
            raw: dict[str, Any] = {}
            for key in _METHOD_KEYS:
                val = data.pop(key, None)
                if val is not None and val != [] and val != {}:
                    if key == 'debate_rounds':
                        raw.setdefault('debate', {})['rounds'] = val
                    elif key == 'jury_guidelines':
                        raw.setdefault('jury', {})['guidelines'] = val
                    elif key == 'jury_weighted_ranking':
                        raw.setdefault('jury', {})['weighted_ranking'] = val
                    else:
                        method_name = key.replace('_state', '')
                        raw[method_name] = val
            if raw:
                data['method_state'] = {'data': raw}

        # Migrate old-format flat cost fields into cost_state
        if 'cost_state' not in data:
            cost_fields = {}
            for key in ('total_cost_usd', 'phase_costs', 'detailed_token_usage',
                        'phase_costs_by_key', '_phase_models_by_key'):
                if key in data:
                    cost_fields[key] = data.pop(key)
            if cost_fields:
                data['cost_state'] = cost_fields

        # Migrate old-format flat conversation fields into conversation_state
        if 'conversation_state' not in data:
            conv_fields = {}
            for key in ('conversation_history', 'conversation_id', 'turn_number',
                        'previous_synthesis', 'agent_model'):
                if key in data:
                    conv_fields[key] = data.pop(key)
            if conv_fields:
                data['conversation_state'] = conv_fields

        # Migrate old-format flat fields into core/meta/remainder sub-objects
        if 'core' not in data:
            core_fields = {}
            for key in ('problem', 'enhanced_problem', 'task_type', 'task_type_rationale',
                        'language', 'complexity', 'decomposition', 'candidates', 'scores',
                        'review_hypotheses', 'top_candidates', 'stress_results',
                        'final_solution', 'errors',
                        'attachments', 'generation_candidates', 'critic_scores',
                        'verification_results', 'meta_evaluation'):
                if key in data:
                    core_fields[key] = data.pop(key)
            if core_fields:
                data['core'] = core_fields

        if 'meta' not in data:
            meta_fields = {}
            for key in ('started_at', 'phase_logs', 'phase_tokens', 'phase_durations',
                        'phase_models', 'phase_results', 'quality_hints', 'quality_history',
                        'preset_name', 'method', 'context_quality'):
                if key in data:
                    meta_fields[key] = data.pop(key)
            if meta_fields:
                data['meta'] = meta_fields

        if 'remainder' not in data:
            remainder_fields = {}
            for key in ('neuro_context', 'reflexion_memory', 'web_discovery_results',
                        'vetted_context', 'synthesis_subagent_outputs',
                        'critique_subagent_outputs', 'decomposition_subagent_outputs',
                        'enhancement_subagent_outputs', 'search_subagent_outputs',
                        'pending_events', '_followup_cache'):
                if key in data:
                    remainder_fields[key] = data.pop(key)
            if remainder_fields:
                data['remainder'] = remainder_fields

        # ── Phase B: Reconstruct nested types in the new layout ──
        core = data.get('core', {})
        meta = data.get('meta', {})

        # Convert string enums back to Enum types
        if core.get('task_type'):
            try:
                core['task_type'] = TaskType(core['task_type'])
            except ValueError:
                core['task_type'] = None
        if meta.get('started_at'):
            dt = datetime.fromisoformat(meta['started_at'])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            meta['started_at'] = dt

        # Reconstruct decomposition inside core
        # The LLM returns extra keys (causal_chain, critical_sources, …) that are
        # not in the Decomposition dataclass.  Strip unknown keys before unpacking
        # so that a saved state with any LLM-generated decomposition can be resumed.
        # CRITICAL: Use defensive .get() for ALL nested dataclasses to handle
        # truncated or corrupted state files gracefully.
        if core.get('decomposition'):
            dec = core['decomposition']
            # SubProblem reconstruction with error handling and type coercion
            _sub_problems = []
            for sp in dec.get('sub_problems', []):
                try:
                    # Coerce list fields to lists in case LLM returned wrong type
                    _inputs = sp.get('inputs', [])
                    if not isinstance(_inputs, list):
                        _inputs = [str(_inputs)] if _inputs else []
                    _outputs = sp.get('outputs', [])
                    if not isinstance(_outputs, list):
                        _outputs = [str(_outputs)] if _outputs else []
                    _constraints = sp.get('constraints', [])
                    if not isinstance(_constraints, list):
                        _constraints = [str(_constraints)] if _constraints else []

                    _sub_problems.append(SubProblem(
                        id=str(sp.get('id', '')),
                        description=str(sp.get('description', '')),
                        inputs=_inputs,
                        outputs=_outputs,
                        constraints=_constraints,
                    ))
                except (TypeError, ValueError, KeyError):
                    pass  # skip malformed sub_problem entry
            dec['sub_problems'] = _sub_problems

            # Use .get() with fallbacks: a missing 'rationale' or 'label' key in a
            # saved assumption entry must not crash the entire resume.  Direct
            # subscript access caused KeyError for any partially-written state file.
            _assumptions = []
            for a in dec.get('assumptions', []):
                try:
                    _assumptions.append(Assumption(
                        text=str(a.get('text', '')),
                        label=ClaimLabel(str(a.get('label', ClaimLabel.UNKNOWN.value))),
                        rationale=str(a.get('rationale', '')),
                        source_hint=str(a.get('source_hint', '')),
                        # W2 premise audit fields — absent on pre-W2 state files,
                        # which is why every one of these has a safe default.
                        origin=str(a.get('origin', 'analyst')),
                        load_bearing=coerce_bool(a.get('load_bearing')),
                        falsifier=str(a.get('falsifier', '')),
                        resolvable_by=str(a.get('resolvable_by', '')),
                    ))
                except (ValueError, KeyError):
                    pass  # skip malformed assumption entry
            dec['assumptions'] = _assumptions

            # Preserve critical_sources if present
            _cs = dec.get('critical_sources', [])
            dec['critical_sources'] = [dict(cs) for cs in _cs if isinstance(cs, dict)]

            # Strip unknown keys before constructing Decomposition
            _known = {f.name for f in dc_fields(Decomposition)}
            core['decomposition'] = Decomposition(**{k: v for k, v in dec.items() if k in _known})

        # Reconstruct candidates with PerspectiveType
        if core.get('candidates'):
            _candidates = []
            for c in core['candidates']:
                try:
                    _candidates.append(SolutionCandidate(
                        perspective=PerspectiveRegistry.coerce(c['perspective']),
                        content=c['content'],
                        key_insights=c['key_insights'],
                        model_used=c['model_used']
                    ))
                except (ValueError, KeyError):
                    pass # skip malformed candidate
            core['candidates'] = _candidates

        # Reconstruct scores with PerspectiveType
        if core.get('scores'):
            _scores = []
            for s in core['scores']:
                try:
                    _scores.append(CritiqueScore(
                        perspective=PerspectiveRegistry.coerce(s['perspective']),
                        logical_consistency=s['logical_consistency'],
                        evidence_support=s['evidence_support'],
                        failure_resilience=s['failure_resilience'],
                        feasibility=s['feasibility'],
                        bias_flags=s['bias_flags'],
                        steel_man=s['steel_man']
                    ))
                except (ValueError, KeyError):
                    pass # skip malformed score
            core['scores'] = _scores

        # Reconstruct review_hypotheses (VS critique). All-optional fields, so
        # use .get() and skip malformed entries — older state files omit this
        # block entirely and must still load.
        if core.get('review_hypotheses'):
            _hypotheses: list[ReviewHypothesis] = []
            for h in core['review_hypotheses']:
                try:
                    _hypotheses.append(ReviewHypothesis(
                        claim=h.get('claim', ''),
                        probability=float(h.get('probability') or 0.0),
                        severity=h.get('severity', 'LOW'),
                        evidence_for=h.get('evidence_for', ''),
                        evidence_against=h.get('evidence_against', ''),
                        verification=h.get('verification', ''),
                        cost_if_wrong=h.get('cost_if_wrong', ''),
                    ))
                except (ValueError, TypeError, AttributeError):
                    pass  # skip malformed hypothesis entry
            core['review_hypotheses'] = _hypotheses

        # Reconstruct top_candidates
        if core.get('top_candidates'):
            _top_candidates = []
            for c in core['top_candidates']:
                try:
                    _top_candidates.append(SolutionCandidate(
                        perspective=PerspectiveRegistry.coerce(c['perspective']),
                        content=c['content'],
                        key_insights=c['key_insights'],
                        model_used=c['model_used']
                    ))
                except (ValueError, KeyError):
                    pass # skip malformed candidate
            core['top_candidates'] = _top_candidates

        # Reconstruct stress_results with ScenarioType.
        # BUG-021: _from_dict used direct subscripts sr['scenario'] etc. — a
        # truncated or older state file missing any field crashed with KeyError.
        # Use .get() + coerce (matching the live-pipeline fix from BUG-015) and
        # skip malformed entries with a warning instead of crashing the load.
        if core.get('stress_results'):
            _stress_results: list[StressTestResult] = []
            for sr in core['stress_results']:
                try:
                    _stress_results.append(StressTestResult(
                        scenario=ScenarioType.coerce(sr.get('scenario', 'optimal')),
                        survival_rate=float(sr.get('survival_rate') or 0),
                        failure_mode=sr.get('failure_mode', ''),
                        recovery_path=sr.get('recovery_path', ''),
                        perspective=sr.get('perspective', ''),
                    ))
                except (ValueError, TypeError):
                    pass  # skip malformed stress result entry
            core['stress_results'] = _stress_results

        # Reconstruct final_solution with ClaimLabel and MetaCognitiveAudit
        if core.get('final_solution'):
            fs = core['final_solution']
            # If it's already a FinalSolution object (unlikely here but for safety)
            if hasattr(fs, '__dataclass_fields__'):
                pass  # already a FinalSolution; the old branch wrote it to the wrong dict
            else:
                # Ensure it's a dict
                fs_dict = fs if isinstance(fs, dict) else {}

                # Safely reconstruct meta_audit
                ma = fs_dict.get('meta_audit', {})
                if not isinstance(ma, dict): ma = {}
                meta_audit_obj = MetaCognitiveAudit(
                    most_dangerous_assumption=ma.get('most_dangerous_assumption', ''),
                    dominant_bias=ma.get('dominant_bias', ''),
                    remaining_uncertainty=ma.get('remaining_uncertainty', ''),
                    assumption_failure_impact=ma.get('assumption_failure_impact', ''),
                    non_obvious_insight=ma.get('non_obvious_insight', '')
                )

                # Safely reconstruct claim_labels
                raw_labels = fs_dict.get('claim_labels', {})
                if not isinstance(raw_labels, dict): raw_labels = {}
                clean_labels = {}
                for k, v in raw_labels.items():
                    try:
                        clean_labels[k] = ClaimLabel(v)
                    except ValueError:
                        clean_labels[k] = ClaimLabel.UNKNOWN

                core['final_solution'] = FinalSolution(
                    core_solution=fs_dict.get('core_solution', ''),
                    critical_insights=fs_dict.get('critical_insights', []),
                    action_blueprint=fs_dict.get('action_blueprint', []),
                    open_questions=fs_dict.get('open_questions', []),
                    claim_labels=clean_labels,
                    meta_audit=meta_audit_obj,
                    sources=fs_dict.get('sources', []),
                    generator_attribution=fs_dict.get('generator_attribution', {}),
                    critic_weighting=fs_dict.get('critic_weighting', {}),
                    # Dropped before, so a saved high-stakes "refer" answer came
                    # back with no reliability, scope or evidence (WS2-6).
                    layout_hints=_dict(fs_dict.get('layout_hints')),
                    verification_audit=_dict(fs_dict.get('verification_audit')),
                    evidence={
                        str(k): EvidenceBundle.from_dict(v)
                        for k, v in _dict(fs_dict.get('evidence')).items()
                        if isinstance(v, dict)
                    },
                    scope=_dict(fs_dict.get('scope')),
                    reliability=_dict(fs_dict.get('reliability')),
                )

        # Reconstruct generation_candidates
        if core.get('generation_candidates'):
            core['generation_candidates'] = [
                GenerationCandidate(**gc) for gc in core['generation_candidates']
            ]

        # Reconstruct critic_scores.
        # CriticDimensionScore(**v) and CriticScore(**cs) have required fields with
        # no defaults — a truncated or partially-written state file causes TypeError.
        # Build each object explicitly with .get() fallbacks and skip bad entries.
        if core.get('critic_scores'):
            new_scores = []
            for cs in core['critic_scores']:
                try:
                    safe_dim: dict[str, CriticDimensionScore] = {}
                    for k, v in cs.get('candidate_scores', {}).items():
                        try:
                            safe_dim[k] = CriticDimensionScore(
                                factuality=float(v.get('factuality') or 0),
                                reasoning=float(v.get('reasoning') or 0),
                                completeness=float(v.get('completeness') or 0),
                                helpfulness=float(v.get('helpfulness') or 0),
                                confidence_vs_accuracy_penalty=float(v.get('confidence_vs_accuracy_penalty') or 0),
                            )
                        except (TypeError, ValueError):
                            pass  # skip this dimension entry
                    new_scores.append(CriticScore(
                        critic_id=cs.get('critic_id', ''),
                        critic_model=cs.get('critic_model', ''),
                        candidate_scores=safe_dim,
                        ranking=cs.get('ranking') or [],
                        dissenting_note=cs.get('dissenting_note') or '',
                    ))
                except (TypeError, ValueError, KeyError):
                    pass  # skip malformed critic score entry
            core['critic_scores'] = new_scores

        # Reconstruct verification_results with ClaimLabel.
        # BUG-022: _from_dict used direct subscripts vr['claim'] etc. — a
        # truncated or older state file missing any field crashed with KeyError.
        # Use .get() fallbacks + try/except so malformed entries are skipped.
        if core.get('verification_results'):
            _vresults: list[VerificationResult] = []
            for vr in core['verification_results']:
                try:
                    _vresults.append(VerificationResult(
                        claim=vr.get('claim', ''),
                        source_generator=vr.get('source_generator', ''),
                        verdict=ClaimLabel(vr.get('verdict', ClaimLabel.UNKNOWN.value)),
                        evidence=vr.get('evidence', ''),
                        # None: the verifier gave no confidence; 0.0 would read as a real zero.
                        confidence=(
                            None if vr.get('confidence') is None else float(vr['confidence'])
                        ),
                    ))
                except (TypeError, ValueError, KeyError):
                    pass  # skip malformed verification result entry
            core['verification_results'] = _vresults

        # Reconstruct meta_evaluation
        if core.get('meta_evaluation'):
            core['meta_evaluation'] = MetaEvaluation(**core['meta_evaluation'])

        return PipelineState(**data)

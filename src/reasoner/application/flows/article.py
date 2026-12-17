"""Article reasoning workflow strategy."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from reasoner.domain.article_domain import Context

from reasoner.application.flows.article_phases import (
    run_article_adversarial_verify_phase,
    run_article_developmental_edit_phase,
    run_article_draft_phase,
    run_article_final_audit_phase,
    run_article_outline_phase,
    run_article_retrieve_sources_phase,
    run_article_structural_review_phase,
    run_article_style_copy_edit_phase,
)
from reasoner.application.flows.base import PhaseStep, WorkflowServices, WorkflowStrategy
from reasoner.application.flows.synthesis_phase import run_synthesis_phase
from reasoner.application.services.serializers import _ser_2, _ser_3, _ser_4, _ser_5
from reasoner.domain.pipeline_state import PipelineState

logger = logging.getLogger(__name__)

# Feature flag: set ARTICLE_USE_ADAPTERS=1 to use the 11-phase adapter pipeline
# with Gap Retrieval, Surface Signals, and budget guards.
_USE_ADAPTERS = os.environ.get("ARTICLE_USE_ADAPTERS", "0") == "1"


async def _adapter_bridge(
    adapter_fn, state: PipelineState, services: WorkflowServices, critical: bool = False, **kwargs
):
    """Bridge from adapter (Context, Deps) -> Result back to PhaseStep.fn (state, services) -> None.

    A critical phase raises on failure so the runner's ``critical`` flag can
    stop the run; any other phase logs and lets the run go on.
    """
    name = getattr(adapter_fn, "__name__", "?")
    from reasoner.application.flows.article_adapters import (
        AdapterDeps,
    )
    from reasoner.domain.article_domain import Context

    # Build Context from current PipelineState
    ctx = Context(
        problem=state.problem,
        content_class=state.meta.preset_name or "article",
        language=state.language,
        preset_name=state.meta.preset_name or "",
    )
    # Populate from writing_state
    ws = state.writing_state.copy() if hasattr(state, "writing_state") else {}
    if ws:
        try:
            ctx = context_to_writing_state_reverse(ctx, ws)
        except Exception:
            pass

    deps = AdapterDeps(services=services, state=state)
    try:
        result = await adapter_fn(ctx, deps)
    except Exception as exc:
        if critical:
            raise
        logger.warning("Adapter '%s' crashed: %s", name, exc, exc_info=True)
        return

    from reasoner.domain.article_domain import Err, Ok
    if isinstance(result, Ok):
        new_ctx = result.value
        # Write back to state
        if new_ctx.doc is not None:
            state.writing_state["final_article"] = new_ctx.doc.markdown
            state.writing_state["suggested_title"] = new_ctx.doc.title
        if new_ctx.sources:
            state.writing_state["retrieved_sources"] = list(new_ctx.sources)
        if new_ctx.outline is not None:
            state.writing_state["outline"] = new_ctx.outline.get("outline", [])
            state.writing_state["argument_map"] = new_ctx.outline.get("argument_map", {})
        if new_ctx.metrics is not None:
            state.writing_state["metrics"] = new_ctx.metrics
        if new_ctx.ledger:
            state.writing_state["claim_ledger"] = [
                {"claim": c.text, "source": c.sources[0] if c.sources else None, "status": c.verdict.value}
                for c in new_ctx.ledger
            ]
        if new_ctx.verification is not None:
            state.writing_state["verification"] = new_ctx.verification
        if new_ctx.editorial_audit is not None:
            state.writing_state["editorial_audit"] = new_ctx.editorial_audit
        if new_ctx.structural_critique is not None:
            state.writing_state["structural_critique"] = new_ctx.structural_critique
        # No copy of new_ctx.errors: the phase ran on this state, so its errors
        # are already in state.errors, and new_ctx.errors repeats them.
    elif isinstance(result, Err):
        if critical:
            # _run_phase_adapter already logged the underlying exception.
            raise RuntimeError(f"Article adapter '{name}' failed: {result.error.value}")
        logger.warning("Adapter '%s' returned error: %s", name, result.error.value)
        if result.fallback is not None and isinstance(result.fallback, Context):
            fb = result.fallback
            if fb.doc is not None:
                state.writing_state["final_article"] = fb.doc.markdown


def context_to_writing_state_reverse(ctx: Context, ws: dict) -> Context:
    """Populate Context fields from the writing_state dict.

    Carries ledger, verification, critique, audit, metrics and outline as well
    as the document and sources: keeping only those two meant the developmental
    edit never saw the structural critique and gap retrieval never saw a gap.
    """
    from reasoner.application.flows.article_adapters import writing_state_to_context

    return writing_state_to_context(ctx, ws, deps=None)


class ArticleFlow(WorkflowStrategy):
    """
    Publication-grade editorial pipeline:
    1.  [Augmentation] — debate/critique pre-processing for deep questions
    2.  Evidence Collection
    2.5 Argument Map / Outline
    3.  First Draft
    4.  Fact Check + Claim Ledger
    4.5 Structural Adversarial Review
    5.  Developmental Edit
    6.  Style + Copy Edit
    7.  Final Editorial Audit
    8.  Synthesis
    """

    def get_phases(self, state: PipelineState) -> list[PhaseStep]:
        if _USE_ADAPTERS:
            return self._get_phases_adapter(state)
        return self._get_phases_legacy(state)

    def _get_phases_legacy(self, state: PipelineState) -> list[PhaseStep]:
        """Original 9-phase sequence (direct phase functions, no adapters).

        First Draft and Synthesis are critical in both sequences: without a
        draft every later phase edits nothing (audit 8, WS2-1).
        """
        return [
            PhaseStep(2,   "Evidence Collection",     run_article_retrieve_sources_phase,    _ser_2),
            PhaseStep(2.5, "Argument Map / Outline",   run_article_outline_phase,             _ser_2),
            PhaseStep(3,   "First Draft",              run_article_draft_phase,               _ser_3, critical=True),
            PhaseStep(4,   "Fact Check + Ledger",      run_article_adversarial_verify_phase,  _ser_4),
            PhaseStep(4.5, "Structural Review",         run_article_structural_review_phase,   _ser_4),
            PhaseStep(5,   "Developmental Edit",        run_article_developmental_edit_phase,  _ser_4),
            PhaseStep(6,   "Style + Copy Edit",        run_article_style_copy_edit_phase,     _ser_5),
            PhaseStep(7,   "Final Audit",              run_article_final_audit_phase,         _ser_5),
            PhaseStep(8,   "Synthesis",                run_synthesis_phase,                   _ser_5, critical=True),
        ]

    def _get_phases_adapter(self, state: PipelineState) -> list[PhaseStep]:
        """11-phase adapter-based sequence with Gap Retrieval, Surface Signals, budget guards."""
        from reasoner.application.flows.article_adapters import (
            adapter_build_outline,
            adapter_developmental_edit,
            adapter_draft,
            adapter_fact_check,
            adapter_final_audit,
            adapter_gap_retrieval,
            adapter_retrieve_sources,
            adapter_structural_review,
            adapter_style_copy_edit,
            adapter_surface_signals,
        )

        def step(num, name, adapter_fn, serializer, critical=False):
            async def wrapped(state, services, **kwargs):
                await _adapter_bridge(adapter_fn, state, services, critical=critical, **kwargs)
            wrapped.__name__ = f"adapter_bridge_{adapter_fn.__name__}"
            return PhaseStep(num, name, wrapped, serializer, critical=critical)

        return [
            step(2,   "Evidence Collection",      adapter_retrieve_sources,    _ser_2),
            step(2.5, "Argument Map / Outline",    adapter_build_outline,      _ser_2),
            step(3,   "First Draft",               adapter_draft,              _ser_3, critical=True),
            step(4,   "Fact Check + Ledger",       adapter_fact_check,         _ser_4),
            step(4.5, "Gap Retrieval",             adapter_gap_retrieval,      _ser_2),
            step(5,   "Structural Review",          adapter_structural_review,  _ser_4),
            step(5.5, "Developmental Edit",         adapter_developmental_edit, _ser_4),
            step(6,   "Style + Copy Edit",         adapter_style_copy_edit,    _ser_5),
            step(7,   "Final Audit",               adapter_final_audit,        _ser_5),
            step(7.5, "Surface Signals",           adapter_surface_signals,    _ser_5),
            # Synthesis writes state.final_solution, so it runs on the state
            # itself, as in the legacy sequence (method audit 4, E1).
            PhaseStep(8, "Synthesis", run_synthesis_phase, _ser_5, critical=True),
        ]

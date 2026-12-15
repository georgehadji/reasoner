"""Unbilled run-level steps that every driver (CLI, headless, SSE) must apply.

These used to live on ``ReasonerPipeline.run`` only, which the web path never
calls: it hands the strategy straight to ``WorkflowRunner``. Anything that
makes no LLM call and that a consumer reads belongs here, not on one driver.
Billed steps live on ``ReasonerPipeline`` (``_phase_fusion``, ``_finish_answer``),
which both drivers call in the same order (method audit 4, section 8).
"""

from __future__ import annotations

import logging
from typing import Any

from reasoner.core.degrade import degraded
from reasoner.domain.pipeline_state import PipelineState

logger = logging.getLogger(__name__)


def compress_candidates(state: PipelineState, enabled: bool | None) -> None:
    """E3: compress the candidates after fusion, when the flag is on."""
    if enabled and state.candidates:
        try:
            import dataclasses as _dc

            from reasoner.neuro.compression import smart_compress
            compressed = []
            for c in state.candidates:
                content = getattr(c, "content", None) or (c.get("content") if isinstance(c, dict) else None)
                if not content:
                    compressed.append(c)
                    continue
                compressed_content = smart_compress(content, level="minimal")
                if hasattr(c, "model_copy"):  # Pydantic v2
                    compressed.append(c.model_copy(update={"content": compressed_content}))
                elif _dc.is_dataclass(c) and not isinstance(c, type):  # stdlib dataclass
                    compressed.append(_dc.replace(c, content=compressed_content))
                elif isinstance(c, dict):  # plain dict
                    compressed.append({**c, "content": compressed_content})
                else:
                    compressed.append(c)
            state.candidates = compressed
            logger.debug("E3: Compressed %d candidates after fusion", len(compressed))
        except Exception as exc:
            degraded("pipeline.compression", None, exc=exc, state=state)
    else:
        logger.debug("E3: Context compression disabled or no candidates")


def record_answerability(state: PipelineState) -> None:
    """Imperative shell: record the pure assessment on a high-stakes run's solution."""
    fs = state.final_solution
    if fs is None or not fs.scope:  # scope is set only for an active high-stakes run
        return
    try:
        from reasoner.application.services.answerability import assess_answerability

        picks = [c.ranking[0] for c in state.critic_scores if c.ranking]
        fs.reliability = assess_answerability(
            fs.claim_labels, fs.verification_audit, picks
        ).to_dict()
    except Exception as exc:
        degraded("pipeline.answerability", None, exc=exc, state=state)


def drain_fallback_events(state: PipelineState, router: Any) -> None:
    """Move fallback events the router buffered (E4) onto the run's state.

    The buffer is attached in ``PipelineOrchestrator.preflight``. Draining
    clears it, so calling this more than once never duplicates an event.
    """
    buffer = getattr(router, "_fallback_buffer", None)
    if buffer:
        state.meta.fallback_events.extend(buffer)
        buffer.clear()

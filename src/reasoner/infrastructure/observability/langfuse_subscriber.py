"""
Langfuse EventBus Subscriber

Subscribes to LLMGenerationCompleted events and maps them to Langfuse traces.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import Any

# Lazy imports to handle missing/version-mismatched langfuse gracefully
try:
    from langfuse import Langfuse as _Langfuse
    from langfuse.model import (
        CreateGeneration as _CreateGeneration,
    )
    from langfuse.model import (
        CreateSpan as _CreateSpan,
    )
    from langfuse.model import (
        CreateTrace as _CreateTrace,
    )
    from langfuse.model import (
        UpdateGeneration as _UpdateGeneration,
    )
    _LANGFUSE_AVAILABLE = True
except ImportError:
    _Langfuse = None
    _CreateTrace = _CreateSpan = _CreateGeneration = _UpdateGeneration = None
    _LANGFUSE_AVAILABLE = False

from reasoner.core.events.domain_events import LLMGenerationCompleted
from reasoner.core.ports.tracing_port import set_tracing_client
from reasoner.metrics import OBSERVABILITY_EVENTS_DROPPED_TOTAL  # New import

logger = logging.getLogger(__name__)

def _redact(text: Any) -> str:
    """Length + hash instead of user text. Traces carry no user_id, so they cannot
    be erased per user (GDPR); raw prompts/problem/solution are never exported."""
    t = "" if text is None else str(text)
    return f"[redacted len={len(t)} sha256={hashlib.sha256(t.encode('utf-8')).hexdigest()[:12]}]"


# Global Langfuse client instance
_langfuse_client = None
_langfuse_lock = asyncio.Lock()
_is_langfuse_enabled = False

def _setup_langfuse() -> None:
    global _langfuse_client, _is_langfuse_enabled
    if not _LANGFUSE_AVAILABLE:
        logger.info("Langfuse library not available — observability disabled.")
        _is_langfuse_enabled = False
        return
    if _langfuse_client is None:
        public_key = os.environ.get("LANGFUSE_PUBLIC_KEY")
        secret_key = os.environ.get("LANGFUSE_SECRET_KEY")
        host = os.environ.get("LANGFUSE_HOST")

        if public_key and secret_key:
            try:
                _langfuse_client = _Langfuse(public_key=public_key, secret_key=secret_key, host=host)
                _is_langfuse_enabled = True
                set_tracing_client(_langfuse_client)  # phase spans read it from the port
                logger.info("Langfuse client initialized successfully.")
            except Exception as e:
                logger.error(f"Failed to initialize Langfuse client: {e}")
                _is_langfuse_enabled = False
        else:
            logger.info("LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY not found. Langfuse disabled.")
            _is_langfuse_enabled = False


class LangfuseSubscriber:
    """
    Subscribes to relevant domain events and sends them to Langfuse.
    """

    def __init__(self):
        _setup_langfuse() # Initialize Langfuse when subscriber is created
        if not _is_langfuse_enabled:
            logger.warning("LangfuseSubscriber initialized but Langfuse is disabled. Observability events will be dropped.")
            OBSERVABILITY_EVENTS_DROPPED_TOTAL.inc() # Increment counter if disabled

        self._active_traces: dict[str, Any] = {}
        self._active_spans: dict[str, Any] = {}

    @property
    def is_enabled(self) -> bool:
        """True when the SDK imported and the client was created."""
        return _is_langfuse_enabled

    async def handle_llm_generation_completed(self, event: LLMGenerationCompleted) -> None:
        if not _is_langfuse_enabled or _langfuse_client is None: return

        trace_id = event.pipeline_id
        span_id = f"{trace_id}-{event.phase_name}"

        # Create or retrieve trace
        if trace_id not in self._active_traces:
            self._active_traces[trace_id] = _langfuse_client.trace(
                _CreateTrace(id=trace_id, name=f"Pipeline: {trace_id}", metadata={"problem": _redact("")})
            )
            logger.debug(f"Langfuse: Created trace {trace_id}")

        # Create or retrieve span for the phase
        if span_id not in self._active_spans:
            self._active_spans[span_id] = self._active_traces[trace_id].span(
                _CreateSpan(id=span_id, name=f"Phase: {event.phase_name}", input={"system_prompt": _redact(event.system_prompt), "user_prompt": _redact(event.user_prompt)})
            )
            logger.debug(f"Langfuse: Created span {span_id}")

        # Create generation
        try:
            generation = self._active_spans[span_id].generation(
                _CreateGeneration(
                    name=f"LLM Call: {event.model_name}",
                    model=event.model_name,
                    input={
                        "system_prompt": _redact(event.system_prompt),
                        "user_prompt": _redact(event.user_prompt),
                    },
                    output={
                        "raw_response": _redact(event.raw_response),
                    },
                    usage={
                        "promptTokens": event.prompt_tokens,
                        "completionTokens": event.completion_tokens,
                        "totalTokens": event.total_tokens,
                    },
                    metadata={
                        "cost": event.cost,
                        "duration": event.duration_seconds,
                        "cached": event.metadata.get("cached", False),
                        "degraded": event.metadata.get("degraded", False),
                        "empty_response": event.metadata.get("empty_response", False),
                        "cascading": event.metadata.get("cascading", False),
                        "error": event.metadata.get("error"),
                    },
                    start_time=event.timestamp,
                    end_time=event.timestamp + event.duration_seconds if event.duration_seconds is not None else event.timestamp,
                )
            )
            logger.debug(f"Langfuse: Created generation {generation.id}")
            generation.update(_UpdateGeneration(
                output={
                    "raw_response": _redact(event.raw_response),
                },
                usage={
                    "promptTokens": event.prompt_tokens,
                    "completionTokens": event.completion_tokens,
                    "totalTokens": event.total_tokens,
                },
                end_time=event.timestamp + event.duration_seconds if event.duration_seconds is not None else event.timestamp,
            ))
            logger.debug(f"Langfuse: Updated generation {generation.id}")

        except Exception as e:
            logger.error(f"Langfuse: Failed to send generation event for pipeline {trace_id}, phase {event.phase_name}: {e}")

    async def _close_trace(self, trace_id: str) -> None:
        """Forget a finished run's trace and its phase spans, then flush.

        Spans were never removed, so every phase of every run stayed in
        _active_spans. flush() is a blocking network call: off the loop.
        """
        self._active_traces.pop(trace_id, None)
        for span_id in [s for s in self._active_spans if s.startswith(f"{trace_id}-")]:
            del self._active_spans[span_id]
        await asyncio.to_thread(_langfuse_client.flush)
        logger.debug(f"Langfuse: Flushed and cleaned up trace {trace_id}")

    async def handle_pipeline_started(self, event: Any) -> None:
        if not _is_langfuse_enabled or _langfuse_client is None: return
        trace_id = event.aggregate_id
        if trace_id not in self._active_traces:
            self._active_traces[trace_id] = _langfuse_client.trace(
                _CreateTrace(id=trace_id, name=f"Pipeline: {trace_id}", metadata={"problem": _redact(event.problem), "preset": event.preset, "method": event.method})
            )
            logger.debug(f"Langfuse: Initialized trace {trace_id} from PipelineStarted event.")

    async def handle_pipeline_completed(self, event: Any) -> None:
        if not _is_langfuse_enabled or _langfuse_client is None: return
        trace_id = event.aggregate_id
        if trace_id in self._active_traces:
            self._active_traces[trace_id].update(
                name=f"Pipeline: {trace_id} (Completed)",
                output=_redact(event.solution),
                metadata={
                    "total_tokens": event.total_tokens,
                    "total_duration_seconds": event.total_duration_seconds,
                    "phases_completed": event.phases_completed,
                }
            )
            await self._close_trace(trace_id)

    async def handle_pipeline_failed(self, event: Any) -> None:
        if not _is_langfuse_enabled or _langfuse_client is None: return
        trace_id = event.aggregate_id
        if trace_id in self._active_traces:
            self._active_traces[trace_id].update(
                name=f"Pipeline: {trace_id} (Failed)",
                status="ERROR",
                status_message=event.error,
                metadata={
                    "phase_at_failure": event.phase_at_failure,
                    "phases_completed": event.phases_completed,
                }
            )
            await self._close_trace(trace_id)


_langfuse_subscriber: LangfuseSubscriber | None = None
_subscriber_lock = asyncio.Lock()

async def get_langfuse_subscriber() -> LangfuseSubscriber:
    global _langfuse_subscriber
    async with _subscriber_lock:
        if _langfuse_subscriber is None:
            _langfuse_subscriber = LangfuseSubscriber()
    return _langfuse_subscriber


def reset_langfuse() -> None:
    global _langfuse_client, _is_langfuse_enabled, _langfuse_subscriber
    if _langfuse_client:
        _langfuse_client.flush()
        _langfuse_client = None
    _is_langfuse_enabled = False
    _langfuse_subscriber = None
    set_tracing_client(None)  # or phase spans keep writing to the dropped client
    logger.debug("Langfuse global state reset.")

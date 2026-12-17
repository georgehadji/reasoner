"""Core pipeline streaming logic — SSE generators for run, follow-up, cache, direct answer, and web search."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from reasoner.application.services.pipeline_service import PipelineService
from reasoner.application.services.preset_service import PresetService
from reasoner.core.constants import (
    PIPELINE_ABSOLUTE_TIMEOUT_SECONDS,
    SSE_FLUSH_INTERVAL,
)
from reasoner.core.degrade import degraded
from reasoner.core.logging_utils import get_correlation_id
from reasoner.domain.pipeline_state import PipelineState
from reasoner.presets import (
    get_preset_price_tier,
)

from .cache import _cache_key, _load_cache, _save_cache
from .schemas import FollowupRequest, RunRequest

# SSE protocol helpers shared across streaming endpoints.
from .sse_utils import _event

logger = logging.getLogger(__name__)


def _get_phase_subagents(state: PipelineState, phase_name: str) -> list[dict[str, Any]]:
    """Return subagent outputs for a given phase name."""
    mapping = {
        "Decomposition": "decomposition_subagent_outputs",
        "Critique & Pruning": "critique_subagent_outputs",
        "Synthesis": "synthesis_subagent_outputs",
        "Deep Research": "search_subagent_outputs",
    }
    attr = mapping.get(phase_name)
    if attr:
        outputs = getattr(state, attr, [])
        if isinstance(outputs, list):
            return outputs
    return []


async def _emit_widget_event(
    widget_result: dict[str, Any],
) -> str:
    """Emit a widget event into the SSE stream.

    Usage: yield await _emit_widget_event({...})
    """
    return _event({
        "type": "widget",
        "data": {
            "widget_type": widget_result.get("widget_type", ""),
            "name": widget_result.get("name", ""),
            "result": widget_result.get("data", {}),
            "citations": widget_result.get("citations", []),
        },
    })


async def run_stream(
    req: RunRequest,
    initial_state: PipelineState | None = None,
    user_id: str | None = None,
    preset_service: PresetService | None = None,
    pipeline_service: PipelineService | None = None,
    request=None,
) -> AsyncGenerator[str, None]:

    from reasoner.application.commands import RunPipelineCommand
    from reasoner.application.handlers.handlers import get_handler_registry

    run_id = req.client_run_id or str(uuid.uuid4())
    command = RunPipelineCommand(
        command_id=run_id,
        timestamp=time.time(),
        problem=req.problem,
        preset=req.preset,
        method=getattr(req, "method", None),
        top_k=getattr(req, "top_k", 2),
        source_type=getattr(req, "source_type", "general"),
        domain=getattr(req, "domain", None), parallel=not getattr(req, "sequential", False),
        user_id=user_id, metadata={"request": req},  # the full request: DAT-2
    )

    queue = asyncio.Queue(maxsize=256)
    error_sent = False  # a pipeline-level error frame (no "phase" key) has gone out
    consumer_gone = False  # set when this generator stops reading; emits then drop frames

    async def sse_emit(event: dict | str) -> None:
        nonlocal error_sent
        error_sent = error_sent or (isinstance(event, dict) and event.get("type") == "error"
                                    and event.get("phase") is None)
        if consumer_gone:
            return
        await queue.put(_event(event) if isinstance(event, dict) else event)

    async def run_task():
        try:
            # The executor is an api concrete, so the api passes it in; the
            # application layer may not import it (audit 8, WS1-9). The registry
            # is a process singleton: only the call that creates it keeps the
            # executor, and api.get_architecture_components passes the same
            # class, so whichever runs first, the executor is the same.
            from reasoner.api.execution.pipeline import PipelineExecutionService
            registry = get_handler_registry(pipeline_executor=PipelineExecutionService())
            handler = registry.command_handlers["RunPipelineCommand"]
            await handler.handle(command, sse_emit=sse_emit, initial_state=initial_state)
        except asyncio.CancelledError:
            # asyncio.wait_for() cancels our task on timeout via CancelledError,
            # NOT TimeoutError. TimeoutError is raised to the _timed_task wrapper.
            # We catch CancelledError here so the error event is emitted before
            # the stream closes.
            await sse_emit({
                "type": "error",
                "error": f"Pipeline exceeded absolute timeout of {PIPELINE_ABSOLUTE_TIMEOUT_SECONDS}s",
                "code": "PIPELINE_TIMEOUT",
            })
        except Exception:
            correlation_id = get_correlation_id()  # never reaches api/error_handler.py
            logger.exception("Unhandled pipeline stream error (correlation_id=%s)", correlation_id)
            if not error_sent:
                await sse_emit({
                    "type": "error", "code": "INTERNAL_ERROR",
                    "error": f"Internal error (correlation_id={correlation_id}). See server logs.",
                })
        finally:
            if not consumer_gone:
                await queue.put(None)

    # Emit a phase_start keepalive BEFORE any pipeline work.
    # This ensures the SSE client sees its first event immediately,
    # even when preflight (HyperGate LLM call + neuro recall) takes
    # several seconds. Without this, the client hangs on an empty
    # connection until preflight completes — which can take 3-5s.
    yield _event({
        "type": "phase_start",
        "phase": "Preflight",
        "phase_index": 0,
        "total_phases": 0,
        "status": "preparing",
        "message": "Preparing pipeline (resolving preset, routing, and recall)",
    })

    timeout = PIPELINE_ABSOLUTE_TIMEOUT_SECONDS
    has_timeout = timeout > 0

    if has_timeout:
        # Wrap the run_task in an absolute wall-clock timeout
        # so no SSE connection stays open longer than the configured limit.
        async def _timed_task():
            try:
                await asyncio.wait_for(run_task(), timeout=timeout)
            except TimeoutError:
                # run_task catches CancelledError (thrown by wait_for's
                # internal cancel) and emits the error event + queue sentinel.
                # Nothing left to do — just return cleanly.
                pass

        task = asyncio.create_task(_timed_task())
    else:
        task = asyncio.create_task(run_task())

    # Phase 2.2: Poll for SSE client disconnect every 10 iterations
    _disconnect_check_counter = 0
    _disconnect_probe_failed = False
    try:
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            yield chunk
            _disconnect_check_counter += 1
            if _disconnect_check_counter % 10 == 0 and request is not None:
                try:
                    if await request.is_disconnected():
                        logger.info("SSE client disconnected — cancelling pipeline run %s", run_id)
                        break  # the finally below cancels the run
                except Exception as exc:
                    if not _disconnect_probe_failed:
                        # The only thing that cancels a run whose client is gone:
                        # while it is broken the pipeline bills for nobody. Once
                        # per stream -- this runs every ten chunks.
                        _disconnect_probe_failed = True
                        degraded("streaming.disconnect_probe", None, exc=exc)
    finally:
        # Whatever ends the stream (sentinel, disconnect probe, or Starlette closing
        # this generator) stops the run; only the probe used to (RUN-1). Not awaited:
        # this generator is the queue's only consumer, so awaiting a task blocked on
        # queue.put() against the full queue (maxsize=256) deadlocks. Bare `except
        # Exception` would also swallow a CancelledError aimed at this generator.
        consumer_gone = True
        task.cancel()


async def run_followup_stream(
    req: FollowupRequest, request=None, user_id: str | None = None
) -> AsyncGenerator[str, None]:
    """Run the full Reasoner pipeline for a follow-up question with conversation context."""
    from reasoner.domain.preset_core import is_western_preset
    from reasoner.presets import FOLLOWUP_AGENT_MODELS, FOLLOWUP_AGENT_MODELS_WESTERN

    tier = get_preset_price_tier(req.preset)
    defaults = (
        FOLLOWUP_AGENT_MODELS_WESTERN if is_western_preset(req.preset) else FOLLOWUP_AGENT_MODELS
    )
    agent_model = req.agent_model or defaults.get(tier)
    if agent_model:
        logger.info("Follow-up tier=%s -> agent_model=%s", tier, agent_model)

    state = PipelineState(
        problem=req.question,
        preset_name=req.preset,
        conversation_id=req.conversation_id,
        conversation_history=req.history,
        previous_synthesis=req.previous_synthesis,
        turn_number=(len(req.history) // 2) + 1,
        agent_model=agent_model,
    )
    run_req = RunRequest(
        problem=req.question,
        preset=req.preset,
        top_k=req.top_k,
        sequential=req.sequential,
        enhance_prompt=req.enhance_prompt,
        expert=req.expert,
        web_search=req.web_search,
        smart_search=req.smart_search,
        attachments=getattr(req, "attachments", []) or [],
        client_run_id=req.client_run_id,
    )
    # No learn() here. postflight (via run_stream) is the single memory writer
    # for a run. This second writer stored every follow-up twice, and when
    # synthesis was empty it stored the caller-supplied previous_synthesis as
    # the system's own answer (docs/plans/audit-remediation-2-2026-10-20.md SEC-8).
    async for chunk in run_stream(run_req, initial_state=state, user_id=user_id, request=request):
        yield chunk


async def run_stream_cached(
    req: RunRequest,
    request=None,
    user_id: str | None = None,
    preset_service: PresetService | None = None,
    pipeline_service: PipelineService | None = None,
) -> AsyncGenerator[str, None]:
    if preset_service is None:
        preset_service = PresetService()
    if pipeline_service is None:
        from reasoner.application.services.pipeline_service import PipelineService
        pipeline_service = PipelineService()

    key = _cache_key(req, user_id=user_id)
    # Anonymous callers all share one key, so they only use the cache when
    # sharing is switched on; otherwise one visitor would replay another's run.
    from reasoner.core.settings import settings
    use_cache = not req.no_cache and (user_id is not None or settings.CACHE_SHARE_ANONYMOUS)
    if use_cache:
        cached = await _load_cache(key, user_id=user_id)
        if cached:
            has_fatal_error = any(ev.get("type") == "done" and ev.get("errors") for ev in cached)
            # Also skip cache replay if any phase had errors — code may have been fixed.
            # Phase serialization records failures under the plural "errors" key
            # (singular "error" is kept for older cached payloads); missing it would
            # make a transient model failure sticky, replayed forever from cache.
            has_phase_error = any(
                ev.get("type") == "phase_complete"
                and (ev.get("data", {}).get("error") or ev.get("data", {}).get("errors"))
                for ev in cached
            )
            if not has_fatal_error and not has_phase_error:
                for ev in cached:
                    yield _event({**ev, "cached": True})  # billed at 0 (BIL-3)
                    if ev.get("type") in ("phase_start", "phase_complete"):
                        await asyncio.sleep(SSE_FLUSH_INTERVAL)
                return
            else:
                logger.info(f"Ignoring cached result for {key} due to stored errors.")

    MAX_COLLECTED_EVENTS = 200  # cap in-memory buffer (v3.4)
    collected: list[dict] = []
    counted = 0  # events against the cap: every one but a synthesis sentence
    _collect_failed = False
    truncated = False
    gen = run_stream(
        req,
        request=request,
        user_id=user_id,
        preset_service=preset_service,
        pipeline_service=pipeline_service,
    )
    try:
        async for chunk in gen:
            yield chunk
            await asyncio.sleep(SSE_FLUSH_INTERVAL)
            if chunk.startswith("data: "):
                try:
                    ev = json.loads(chunk[6:])
                except json.JSONDecodeError as exc:
                    # Our own serializers produced this line, and the old
                    # handler also skipped the `done` below -- the only thing
                    # that writes the cache. A serializer change could turn
                    # caching off for good and look like a cold cache.
                    if not _collect_failed:
                        _collect_failed = True
                        degraded("streaming.cache_collect", None, exc=exc)
                    continue
                ev.pop("stop_token", None)  # this caller's secret; a replay must not carry it
                # A synthesis sentence is not counted: a long answer streams hundreds,
                # and counting them left every long run uncached. The synthesis bounds them.
                if ev.get("type") == "text_chunk" or counted < MAX_COLLECTED_EVENTS:
                    counted += ev.get("type") != "text_chunk"
                    collected.append(ev)
                else:
                    truncated = True  # a replay missing events (incl. done) is worse than no cache
                if ev.get("type") == "done" and use_cache and not truncated:
                    try:
                        await _save_cache(key, collected, user_id=user_id)
                    except Exception as exc:
                        degraded("streaming.cache_save", None, exc=exc)
    finally:
        await gen.aclose()


# ── Backward-compat re-export ──
# _stream_direct_answer moved to reasoner.api.execution.direct; re-export from
# the legacy path for existing importers.
from reasoner.api.execution.direct import _stream_direct_answer  # noqa: E402,F401

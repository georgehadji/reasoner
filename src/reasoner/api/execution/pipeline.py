
import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC
from typing import Any

import anyio

from reasoner.api.execution.cancel import StreamingConnectionContext
from reasoner.api.execution.direct import CANCELLED, _stream_direct_answer, race_cancel
from reasoner.api.execution.sse_observer import RunStream
from reasoner.api.execution.web_search import _stream_web_search_results
from reasoner.api.history import HistoryEntry, history_repo
from reasoner.api.schemas import RunRequest
from reasoner.api.stop_token import new_anonymous_owner
from reasoner.application.commands import RunPipelineCommand
from reasoner.application.orchestrator import PipelineOrchestrator
from reasoner.application.ports.run_outcome import RunOutcome
from reasoner.application.services.adaptive_routing import build_adaptive_routing_service
from reasoner.application.services.online_learning import save_run_calls
from reasoner.application.services.pipeline_service import PipelineService
from reasoner.application.services.preset_service import PresetService
from reasoner.application.services.run_metering import track_run_spend
from reasoner.application.services.run_steps import drain_fallback_events
from reasoner.application.services.spend_limit_service import (
    RUN_TIER_LOOKUP_TIMEOUT_S,
    apply_spend_limits,
    check_run_allowed,
    resolve_user_tier,
)
from reasoner.core.constants import TRUNCATION
from reasoner.core.constants_limits import SETTLE_TIMEOUT_SECONDS
from reasoner.core.logging_utils import redact_capped, set_correlation_id
from reasoner.core.ports.pipeline_ownership_port import OwnershipConflictError
from reasoner.domain.models import TaskType
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.infrastructure.persistence.pipeline_ownership_repo import get_pipeline_ownership_repo
from reasoner.infrastructure.redis.run_state import _run_state_manager as _run_store
from reasoner.presets import get_method_from_preset
from reasoner.quality import PhaseMonitor

logger = logging.getLogger(__name__)

# Postflights a disconnect no longer waits on. Held here, as the loop keeps only
# a weak reference to a task, so one could be collected before it finished.
_DETACHED_POSTFLIGHTS: set[asyncio.Task] = set()


def _request_from_command(command: RunPipelineCommand) -> RunRequest:
    """The rest of this module predates RunPipelineCommand and reads a RunRequest.

    run_stream carries the validated request in ``metadata``. Rebuilding it from
    the command's narrow fields reset attachments, file_ids, enhance_prompt,
    force_pipeline, no_cache, web_search and expert to defaults, so a user was
    billed for an answer that never saw their upload
    (docs/plans/audit-remediation-2026-10-20.md DAT-2). The rebuild below is
    for callers that send a bare command.
    """
    carried = command.metadata.get("request")
    if isinstance(carried, RunRequest):
        return carried.model_copy(update={"client_run_id": command.command_id})
    return RunRequest(
        problem=command.problem,
        preset=command.preset,
        top_k=command.top_k,
        source_type=command.source_type,
        domain=command.domain,
        sequential=not command.parallel,
        no_cache=command.no_cache,
        client_run_id=command.command_id,
    )


async def _claim_ownership(run_id: str, user_id: str | None) -> None:
    try:
        await get_pipeline_ownership_repo().set_owner(run_id, user_id, run_id)
    except OwnershipConflictError:
        # Someone else owns this pipeline id. Running would write into their
        # aggregate, so the run stops here (SEC-7). admit_run refuses this
        # with a 409 first; this covers callers that skip admission.
        raise
    except Exception:
        # An ownership-write failure must not abort the run itself, but it does
        # mean the pipeline stays inaccessible (fail closed) until a human
        # intervenes -- log loudly rather than silently swallow it.
        logger.error(
            "Failed to record pipeline ownership for %s; pipeline will be "
            "inaccessible via ownership checks until this is fixed",
            run_id,
            exc_info=True,
        )


async def _answer_without_a_pipeline(
    preflight: Any,
    req: RunRequest,
    run_id: str,
    cancel_event: Any,
    stream: RunStream,
) -> str | None:
    """HyperGate said DIRECT or WEB_SEARCH: stream the answer here.

    None when a pipeline must run; otherwise how the stream ended, read off
    its last frame: "answered", "cancelled" or "failed" (a `done` frame with
    errors). The driver maps that to the run's outcome (method audit 4, D6).
    """
    from reasoner.core.settings import settings as _settings

    if preflight.action == "direct":
        chunks = _stream_direct_answer(
            preflight.router, req.problem, run_id, cancel_event,
            conversation_history=preflight.conversation_history,
            previous_synthesis=preflight.previous_synthesis,
            turn_number=preflight.turn_number,
            preset_name=preflight.effective_preset_name,
        )
    elif preflight.action == "web_search":
        if _settings.OPENROUTER_WEB_SEARCH_ENABLED:
            chunks = _stream_direct_answer(
                preflight.router, req.problem, run_id, cancel_event,
                conversation_history=preflight.conversation_history,
                previous_synthesis=preflight.previous_synthesis,
                turn_number=preflight.turn_number,
                web_search=True,
                preset_name=preflight.effective_preset_name,
            )
        else:
            chunks = _stream_web_search_results(req.problem, run_id, cancel_event=cancel_event)
    else:
        return None

    # The terminal frame decides, wherever it falls in the stream: a frame
    # after it must not turn a streamed answer into a failure.
    terminal: dict[str, Any] = {}
    async for chunk in chunks:
        await stream.emit(chunk)
        if chunk.startswith("data: "):  # both generators: json.dumps behind "data: "
            frame = json.loads(chunk.removeprefix("data: "))
            if frame.get("type") in ("done", "cancelled"):
                terminal = frame
    if terminal.get("type") == "cancelled":
        return "cancelled"
    if terminal.get("type") != "done" or terminal.get("errors"):
        return "failed"
    return "answered"


def _seed_state(
    req: RunRequest,
    preflight: Any,
    initial_state: PipelineState | None,
    user_id: str | None,
    user_tier: Any,
) -> tuple[PipelineState, str | None]:
    """The state a run starts from, and the method it settled on."""
    from reasoner.presets import PRESETS as _PRESETS

    preset_name = preflight.effective_preset_name
    state = initial_state or PipelineState(problem=req.problem, preset_name=preset_name)
    # Carry the ceilings into the run so the executor halts mid-pipeline if the
    # accumulated cost crosses one.
    apply_spend_limits(state, user_tier, user_id)
    # ReasonerPipeline.run copies the tier's augmentation methods; this driver
    # never calls run(). None stays None: [] is the budget tier's "none".
    augmentation_methods = getattr(preflight, "augmentation_methods", None)
    if augmentation_methods is not None:
        state.meta.augmentation_methods = augmentation_methods
    if preflight.recalled_chunks:
        state.neuro_context = preflight.recalled_chunks
    if getattr(req, "attachments", None):
        # ReasonerPipeline.run renders these into the problem (WS12-3).
        state.attachments = [a.model_dump() for a in req.attachments]

    file_ids = list(getattr(req, "file_ids", []) or [])
    if not file_ids and getattr(req, "attachments", None):
        file_ids = [a.file_id for a in req.attachments if getattr(a, "file_id", None)]
    if file_ids:
        # owner_id scopes the research flow's file search to the caller's uploads.
        state.method_state.set(
            "prism", {**state.method_state.get("prism"), "file_ids": file_ids, "owner_id": user_id}
        )

    # Inject VS runtime parameters from preset metadata before any phase runs,
    # so _phase_brainstorm_generate can read them.
    bs_preset = _PRESETS.get(preset_name)
    if bs_preset and bs_preset.brainstorming_config:
        state.brainstorming_state["config"] = bs_preset.brainstorming_config
        logger.debug(f"Injected brainstorming config: {bs_preset.brainstorming_config}")

    method = preflight.auto_selected_method
    # Article detection applies only to auto-detected methods, where the
    # orchestrator already settled on "writing". Explicit presets
    # (coding-budget, debate-budget, ...) set their own method and leave
    # auto_selected_method None.
    if method == "writing":
        state.task_type = TaskType.TECHNICAL
        state.decomposition = {
            "causal_chain": [], "assumptions": [], "failure_modes": [], "critical_sources": [],
        }
        state.method = "article"
        method = "article"
        logger.info("Article request detected in stream — routing to article method")

    return state, method


def _build_run(
    req: RunRequest,
    preflight: Any,
    initial_state: PipelineState | None,
    user_id: str | None,
    user_tier: Any,
    run_id: str,
) -> tuple[Any, PipelineState, Any, str | None]:
    """Everything the run needs in hand before the first phase executes."""
    from reasoner.application.event_bus.bus import get_event_bus
    from reasoner.application.services.event_emission_service import (
        EventEmissionService,
        set_event_emitter,
    )

    preset_name = preflight.effective_preset_name
    pipeline = PipelineService().create_pipeline(
        router=preflight.router,
        preset_name=preset_name,
        top_k=req.top_k,
        # --sequential applies to every preset; multi-perspective, the one flow
        # that runs perspectives, used to ignore it (method audit 4, D8).
        parallel_perspectives=not req.sequential,
        source_type=req.source_type,
        domain=req.domain,
        enhance_prompt=req.enhance_prompt,
        complexity=getattr(req, "complexity", None),
        initial_state=initial_state,
        user_id=user_id,
    )

    state, method = _seed_state(req, preflight, initial_state, user_id, user_tier)
    state.run_id = run_id
    # Read by LLMExecutor: a fresh run must not replay cached LLM answers.
    state._no_cache = bool(getattr(req, "no_cache", False))

    emitter = EventEmissionService(get_event_bus(), aggregate_id=run_id)
    set_event_emitter(emitter)

    return pipeline, state, emitter, method


async def _enhance_prompt(
    req: RunRequest, pipeline: Any, state: PipelineState, stream: RunStream
) -> None:
    if not req.enhance_prompt or state.enhanced_problem:
        return
    try:
        await pipeline._phase_enhance_prompt(state)
        if state.enhanced_problem and state.enhanced_problem != state.problem:
            await stream.emit({
                "type": "prompt_enhanced",
                "original": state.problem,
                "enhanced": state.enhanced_problem,
            })
    except Exception as exc:
        logger.warning("Prompt enhancement failed, using original: %s", exc)
        state.enhanced_problem = state.problem


def _build_runner(
    pipeline: Any, req: RunRequest, run_id: str, stream: RunStream, emitter: Any
) -> Any:
    """The engine, wired to this driver's observer and Langfuse spans."""
    from reasoner.api.execution.sse_observer import SseRunObserver
    from reasoner.application.flows.runner import WorkflowRunner
    from reasoner.application.flows.services import PipelineWorkflowServices
    from reasoner.core.observability.phase_span import PhaseSpan

    router = pipeline.router

    def _span(step: Any, st: PipelineState) -> Any:
        return PhaseSpan(
            run_id, phase_name=step.name, phase_number=step.num, router=router, state=st
        )

    runner = WorkflowRunner(
        PipelineWorkflowServices(pipeline),
        monitor=PhaseMonitor(router, preset_name=req.preset),
        # The steps after the phases (verify, probe, translate out) run before
        # the Synthesis frame is sent, not after the run: the client reads the
        # answer from that frame.
        observer=SseRunObserver(
            stream, router, emitter, req.preset or "",
            before_synthesis_frame=pipeline._finish_answer,
        ),
        span_factory=_span,
    )
    # Circular by nature: the runner needs services, and the services need the
    # runner so run_phase() delegates instead of taking its bare
    # `await step.fn(...)` fallback.
    runner.services = PipelineWorkflowServices(pipeline, runner=runner)
    return runner


_CANCEL_POLL_SECONDS = 2.0
_STOPPED = "stopped by user"
_ANSWERED = "answered without a pipeline"
_DIRECT_FAILED = "the direct answer failed"


async def _cancel_requested(run_id: str, cancel_event: Any) -> None:
    """Return once the run is cancelled on this worker or on any other.

    /api/stop can land on a different gunicorn worker; its flag reaches this
    one only through Redis, so the local event alone never fired.
    """
    while not cancel_event.is_set():
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=_CANCEL_POLL_SECONDS)
        except TimeoutError:
            if await _run_store.is_cancelled(run_id):
                return


async def _relay_remote_cancel(run_id: str, cancel_event: Any) -> None:
    """Set the local event when a Stop lands on another worker.

    Every stage of the run then sees it.
    """
    await _cancel_requested(run_id, cancel_event)
    cancel_event.set()


class _TranslatedQuestionBlockedError(Exception):
    """The question passed the front door; its English translation did not."""


async def _fuse_then_run(
    pipeline: Any,
    runner: Any,
    strategy: Any,
    state: PipelineState,
    finish_answer: Callable[[PipelineState], Awaitable[None]] | None = None,
) -> None:
    # The article route and a resumed run arrive with a decomposition already.
    if not getattr(state, "decomposition", None):
        try:
            await pipeline._phase_fusion(state)
        except Exception:
            # Classification only adds context; the phases run without it.
            logger.warning("Fusion failed; running the phases without it", exc_info=True)
    await runner.run(strategy, state)
    # A flow without Synthesis never reached the observer's hook. Once per run,
    # so a flow that did reach it is not finished twice.
    if finish_answer is not None and not getattr(state, "_run_fatal", False):
        await finish_answer(state)


async def _run_phases(
    pipeline: Any,
    state: PipelineState,
    req: RunRequest,
    run_id: str,
    stream: RunStream,
    emitter: Any,
    cancel_event: Any,
    method: str,
) -> bool:
    """Hand the run to WorkflowRunner. False when the caller cancelled it.

    This used to be a second phase loop -- its own retries, timeouts, quality
    gate and fatality rule -- kept here only so SSE frames could be emitted
    between the steps. The frames are an observer now, and WorkflowRunner runs
    the phases for this driver as it does for the CLI.

    The phase loop is shared, and so are the run-level steps around it, in
    ReasonerPipeline.run's order: pivot, enhance, attach (execute_run), fusion,
    compression, the phases, then _finish_answer (verify, answerability,
    probe, translate out). This driver runs _finish_answer before the Synthesis
    frame, since the client reads the answer there. Fusion runs here too: without it
    every web run reasoned with "Respond in English.", no task type, and empty
    Jury guidelines and Delphi sub-problems. Unbilled steps live in
    application/services/run_steps.py so both drivers apply them.
    """
    from reasoner.application.flows.factory import WorkflowFactory

    strategy = WorkflowFactory().get_strategy(method)
    if strategy is None:
        logger.error(f"No strategy found for method: {method}")
        return True

    runner = _build_runner(pipeline, req, run_id, stream, emitter)

    # Cancellation is a driver concern, so it stays out of the runner: a watcher
    # cancels the run task, which propagates into whichever phase coroutine is
    # in flight.
    run_task = asyncio.ensure_future(
        _fuse_then_run(pipeline, runner, strategy, state, pipeline._finish_answer)
    )
    # execute_run relays remote Stops into the event.
    cancel_watch = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {run_task, cancel_watch}, return_when=asyncio.FIRST_COMPLETED
        )

        # A run that finished in the same tick as the Stop is a finished run.
        if run_task not in done:
            run_task.cancel()
            # Not contextlib.suppress: that also swallowed a cancel of this driver
            # (disconnect, the absolute timeout) arriving during the wait.
            await asyncio.gather(run_task, return_exceptions=True)
            await stream.both({"type": "cancelled", "message": "Pipeline stopped by user"})
            return False

        await run_task
        return True
    finally:
        # asyncio.wait never cancels what it waits on. When this coroutine is
        # itself cancelled (client disconnect, the absolute timeout), the run
        # task used to carry on billing in the background with nobody reading
        # (docs/plans/audit-remediation-2026-10-20.md RUN-1).
        for task in (run_task, cancel_watch):
            task.cancel()
        await asyncio.gather(run_task, cancel_watch, return_exceptions=True)


def _token_totals(state: PipelineState) -> dict[str, int]:
    source = state.detailed_token_usage if state.detailed_token_usage else state.phase_tokens
    total_input = sum(t.get("input", 0) for t in source.values())
    total_output = sum(t.get("output", 0) for t in source.values())
    return {
        "input": total_input,
        "output": total_output,
        "total": total_input + total_output,
    }


async def _record_history(
    req: RunRequest, state: PipelineState, user_id: str | None, tokens: dict
) -> None:
    try:
        from datetime import datetime

        ts = datetime.now(UTC).isoformat()
        entry = HistoryEntry(
            id=hashlib.sha256(f"{req.problem}{ts}".encode()).hexdigest()[:16],
            user_id=user_id,
            problem=req.problem[:TRUNCATION.API_STORAGE],
            preset=req.preset,
            method=get_method_from_preset(req.preset),
            timestamp=ts,
            tokens=tokens,
            status="completed" if not state.errors else "error",
        )
        await history_repo().save(entry.model_dump())
    except Exception as e:
        logger.warning(f"Failed to save history: {e}")


async def _teardown(conn_context: StreamingConnectionContext, run_id: str) -> None:
    # Cancel all pending broadcast tasks for this run (B-13). A second cancel
    # during cleanup's drain must not leave the run registered.
    try:
        await conn_context.cleanup()
    finally:
        await _run_store.remove(run_id)
    # Close the neuro HTTP client to prevent connection pool exhaustion
    try:
        from reasoner.clients import close_neuro_client

        await close_neuro_client()
    except Exception:
        pass


async def _settle_preflight(
    orchestrator: PipelineOrchestrator,
    req: RunRequest,
    initial_state: PipelineState | None,
    user_id: str | None,
    user_tier: Any,
    run_id: str,
    cancel_event: Any,
    stream: RunStream,
) -> tuple[Any | None, str | None]:
    """Resolve preset, method and affordability.

    (preflight, None) to go ahead; (None, reason) when the run stops here
    because it was answered without a pipeline or refused by the caller's plan.
    """
    preflight = await race_cancel(
        orchestrator.preflight(req, initial_state, user_id=user_id), cancel_event
    )
    if preflight is CANCELLED:
        await stream.both({"type": "cancelled", "message": "Pipeline stopped by user"})
        return None, _STOPPED

    if preflight.gate_reasoning:
        await stream.emit({
            "type": "method_selected",
            "data": {
                "action": preflight.action,
                "method": preflight.auto_selected_method,
                "confidence": preflight.gate_confidence,
                "reasoning": preflight.gate_reasoning,
                "alternatives": preflight.gate_alternatives,
            },
        })

    # Refuse a run the caller's plan cannot pay for. Checked against the preset
    # preflight actually resolved, not the one requested -- auto presets only
    # settle on a tier here.
    if user_id:
        from reasoner.infrastructure.llm import spend_tracker

        await spend_tracker.refresh(user_id)  # see other workers' monthly spend
    rejection = check_run_allowed(
        preflight.effective_preset_name,
        user_tier,
        user_id,
        agent_model=getattr(initial_state, "agent_model", None),
    )
    if rejection is not None:
        logger.info(
            "Run %s refused: %s cap for tier %s (preset %s)",
            run_id, rejection.cap_type, user_tier.value, preflight.effective_preset_name,
        )
        await stream.rejected(rejection)
        return None, f"refused by plan limit ({rejection.cap_type})"

    # After the plan check: a direct answer is billed too (method audit 4, D10).
    ended = await _answer_without_a_pipeline(preflight, req, run_id, cancel_event, stream)
    if ended == "answered":
        return None, _ANSWERED
    if ended == "cancelled":
        return None, _STOPPED
    if ended == "failed":
        return None, _DIRECT_FAILED

    return preflight, None


async def _announce_start(
    req: RunRequest,
    preflight: Any,
    method: str | None,
    emitter: Any,
    user_id: str | None,
    stream: RunStream,
) -> None:
    logger.info(f"Pipeline start with routing: {preflight.router.describe()}")
    await stream.started(
        problem=req.problem,
        preset=preflight.effective_preset_name,
        method=get_method_from_preset(preflight.effective_preset_name) or "multi-perspective",
        auto_selected_method=method,
        options={"top_k": req.top_k, "source_type": req.source_type, "user_id": user_id},
        emitter=emitter,
    )


async def _finish_run(
    orchestrator: PipelineOrchestrator,
    req: RunRequest,
    state: PipelineState,
    user_id: str | None,
    run_id: str,
    run_start: float,
    stream: RunStream,
    router: Any,
) -> None:
    # Events that landed after the early drain in execute_run, before postflight
    # persists them (the CLI path drains at the end of ReasonerPipeline.run).
    drain_fallback_events(state, router)
    tokens = _token_totals(state)
    await _record_history(req, state, user_id, tokens)
    await stream.done(state, tokens, time.monotonic() - run_start)
    # Postflight: neuro persist. The client may hang up as soon as it has `done`,
    # and the UI does when the next question starts; that cancel cut the memory
    # write the follow-up needs. anyio's shield does not stop a native
    # task.cancel(), so the postflight runs as its own task and outlives it.
    postflight = asyncio.ensure_future(
        orchestrator.postflight(state, req, user_id=user_id, run_id=run_id, router=router)
    )
    _DETACHED_POSTFLIGHTS.add(postflight)
    postflight.add_done_callback(_DETACHED_POSTFLIGHTS.discard)
    await asyncio.shield(postflight)


class PipelineExecutionService:
    """Drives one streaming run: preflight, hand to WorkflowRunner, postflight.

    It executed the phases itself until Phase B-1; what is left is the shape of
    a run, with every step that has its own reason to exist extracted beside it.
    """

    async def execute_run(
        self,
        command: RunPipelineCommand,
        router: ProviderRouter,
        sse_emit: Callable[[dict | str], Awaitable[None]],
        user_id: str | None = None,
        initial_state: PipelineState | None = None,
    ) -> RunOutcome:
        """Run one streaming pipeline and say how it ended.

        The handler matches on the outcome's status. Returning the bare state
        let a Stop look like a finish (the success block ran) and a refused run
        look like nothing (None, dereferenced), and before that every path
        returned None against a `-> PipelineState` annotation.
        """
        req = _request_from_command(command)
        run_id = req.client_run_id or str(uuid.uuid4())
        set_correlation_id(run_id)
        await _claim_ownership(run_id, user_id)

        # Built before the run is registered: everything after add() runs inside
        # the try, so a cancel or raise there still reaches _teardown (an early
        # disconnect used to leave run_owner set and the cancel relay polling).
        orchestrator = PipelineOrchestrator(
            PresetService(), PipelineService(), adaptive_routing=build_adaptive_routing_service()
        )
        # Tracks per-run WS broadcast tasks so they can be cancelled on
        # disconnect (B-13).
        conn_context = StreamingConnectionContext(run_id)
        stream = RunStream(run_id, sse_emit, conn_context.tracked_broadcast)
        state: PipelineState | None = None
        preflight = None
        keepalive: asyncio.Future | None = None
        cancel_relay: asyncio.Future | None = None
        # An anonymous run has no account to authorise a stop, so its owner is the
        # hash of a token only this caller receives (on the connecting frame).
        stop_token, run_owner = (None, user_id) if user_id else new_anonymous_owner()
        cancel_event = await _run_store.add(run_id, user_id=run_owner)
        try:
            await stream.continue_history()

            # Emit immediately so the UI has content to render while preflight
            # (HyperGate LLM calls) completes.
            # Also the WS run-opening frame: a Stop during preflight on a reused
            # id must not be dropped as a late event of the previous run.
            await stream.both(
                {"type": "connecting", "message": "Running system check…"},
                sse_only={"stop_token": stop_token} if stop_token else None,
            )
            keepalive = asyncio.ensure_future(stream.keepalive())
            # Covers preflight, direct answers and the phases alike.
            cancel_relay = asyncio.ensure_future(_relay_remote_cancel(run_id, cancel_event))

            # Resolve the caller's plan up front -- the spend ceilings it
            # implies gate the run below and bound every LLM call inside it.
            user_tier = await resolve_user_tier(
                user_id, timeout=RUN_TIER_LOOKUP_TIMEOUT_S, use_fallback_cache=False
            )
            preflight, stopped_because = await _settle_preflight(
                orchestrator, req, initial_state, user_id, user_tier,
                run_id, cancel_event, stream,
            )
            if preflight is None:
                if stopped_because == _STOPPED:
                    await stream.cancelled(None, _STOPPED)
                    return RunOutcome("cancelled", reason=_STOPPED)
                if stopped_because == _ANSWERED:
                    await stream.answered()
                    return RunOutcome("answered", reason=_ANSWERED)
                if stopped_because == _DIRECT_FAILED:
                    # The stream already carried the error in its `done` frame.
                    await stream.direct_failed(_DIRECT_FAILED)
                    return RunOutcome("failed", reason=_DIRECT_FAILED)
                return RunOutcome("rejected", reason=stopped_because)

            pipeline, state, emitter, method = _build_run(
                req, preflight, initial_state, user_id, user_tier, run_id
            )
            # Cancelled, failed or disconnected runs end without a cost frame;
            # the metering wrapper reads the state's running total instead.
            run_state = state
            # Preflight's fallback events, so phase spans and the SSE frames see them.
            drain_fallback_events(state, preflight.router)
            track_run_spend(lambda: run_state.total_cost_usd or 0.0)
            await _announce_start(req, preflight, method, emitter, user_id, stream)
            # The one place this driver writes the run's method (method audit 4, D3).
            state.method = state.method or pipeline._get_method_from_preset()
            # ReasonerPipeline.run's order: pivot (+ sensitivity), enhance,
            # attach. Attached text never reaches the translator (D1).
            try:
                # Raced against Stop, as the phases are: the pivot is a billed call.
                pivoted = await race_cancel(
                    pipeline._phase_pivot_in(state, state.method), cancel_event
                )
            except ValueError as exc:  # only the injection check raises here (SEC-12)
                raise _TranslatedQuestionBlockedError(str(exc)) from exc
            if pivoted is CANCELLED:
                await stream.both({"type": "cancelled", "message": "Pipeline stopped by user"})
                await stream.cancelled(state, "stopped by user")
                return RunOutcome("cancelled", state, "stopped by user")
            await _enhance_prompt(req, pipeline, state, stream)
            if state.attachments:
                await pipeline._attach_files(state)  # this driver never calls run() (WS12-3)

            run_start = time.monotonic()
            if not await _run_phases(
                pipeline, state, req, run_id, stream, emitter, cancel_event, state.method
            ):
                await stream.cancelled(state, "stopped by user")
                return RunOutcome("cancelled", state, "stopped by user")

            if getattr(state, "_run_fatal", False):
                # The runner stopped on a critical or run-fatal phase failure.
                raise RuntimeError(
                    state.errors[-1] if state.errors else "run stopped on a fatal phase error"
                )

            await _finish_run(
                orchestrator, req, state, user_id, run_id, run_start, stream, preflight.router
            )
            return RunOutcome("completed", state)
        except _TranslatedQuestionBlockedError as exc:
            # A block, as the front door's 422, not a breakage.
            logger.info(
                "Run %s blocked: the translated question failed the injection check", run_id
            )
            await stream.blocked(str(exc), state)
            return RunOutcome("rejected", state, str(exc))
        except asyncio.CancelledError:
            # Disconnect is a normal exit, so its terminal write must survive
            # the cancellation that is unwinding this task.
            with anyio.CancelScope(shield=True), anyio.move_on_after(SETTLE_TIMEOUT_SECONDS):
                await stream.disconnected(state)
            raise
        except Exception as exc:
            logger.error("Pipeline error for run %s: %s", run_id, exc, exc_info=True)
            await stream.failed(exc, state)
            return RunOutcome(
                "failed", state, f"{type(exc).__name__}: {redact_capped(str(exc))[:120]}"
            )
        finally:
            # Here, not in postflight: leaving out failed and stopped runs would
            # flatter the models that broke them.
            save_run_calls(getattr(preflight, "router", None), state)
            for task in (keepalive, cancel_relay):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            await _teardown(conn_context, run_id)

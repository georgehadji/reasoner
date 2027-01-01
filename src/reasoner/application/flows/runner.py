"""Unified Workflow Runner for executing reasoning strategies with robustness."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

from reasoner.application.event_bus.bus import get_event_bus
from reasoner.application.flows.base import (
    PhaseObserver,
    PhaseStep,
    WorkflowServices,
    WorkflowStrategy,
)
from reasoner.application.flows.services import error_retry_phase
from reasoner.core import cache_scope
from reasoner.core.constants import get_phase_retry_budget, get_phase_timeout
from reasoner.core.events.domain_events import EventType, make_event
from reasoner.core.exceptions import ProviderError, classify_error, is_retryable, is_run_fatal
from reasoner.core.logging_utils import redact_capped
from reasoner.domain.pipeline_state import PipelineState, event_aggregate_id
from reasoner.quality import PhaseMonitor, reset_phase_state


class _PhaseTimeout(Exception):
    """The phase ran past its own deadline (not a TimeoutError raised inside it)."""

logger = logging.getLogger(__name__)

# Wraps one attempt at a phase body. PhaseSpan is the only implementation.
_SpanFactory = Callable[[PhaseStep, PipelineState], AbstractAsyncContextManager[Any]]


def resolve_phases(strategy: WorkflowStrategy, state: PipelineState) -> list[PhaseStep]:
    """The list of phases a run executes — for every driver, not one of them.

    Both drivers built this themselves and disagreed on the result. The SSE
    driver appended the Layer B egress rewrite and the CLI did not, so watermark
    egress rewriting has never applied to a CLI, headless or MCP run. Resolving
    the list in one place makes the phase loop shared. It does not make the
    drivers identical: ReasonerPipeline.run wraps the loop in billed run-level
    steps the SSE driver skips (see application/services/run_steps.py).
    """
    phases = list(strategy.get_phases(state))

    # Layer B (optional, off by default): appended once here rather than in
    # every flow's get_phases() (docs/plans/watermark-removal-integration.md §5.5).
    from reasoner.application.services.egress_policy import resolve_egress_policy
    if phases and resolve_egress_policy().layer_b_enabled:
        from reasoner.application.flows.egress_rewrite_phase import run_egress_rewrite_phase
        from reasoner.application.services.serializers import _ser_egress_rewrite

        rewrite_fn: Callable = run_egress_rewrite_phase
        rewrite_num = phases[-1].num + 0.5
        for i, step in enumerate(phases):
            if step.name == "Synthesis":
                # The web driver translates and streams the answer when
                # Synthesis completes, so a rewrite in a later step changed the
                # stored answer after the user had read it, and saw translated
                # text (audit 4, S5). Inside Synthesis it runs on the English
                # text, before anything is sent. The step below then only
                # reports, so the client's frames are unchanged.
                phases[i] = _with_egress_rewrite(
                    step, run_egress_rewrite_phase, f"Phase {rewrite_num}: Egress Rewrite"
                )
                rewrite_fn = _rewrite_ran_in_synthesis
                break
        phases.append(
            PhaseStep(
                rewrite_num,
                "Egress Rewrite",
                rewrite_fn,
                _ser_egress_rewrite,
            )
        )
    return phases


# Left for the Synthesis step's own deadline after the rewrite.
_REWRITE_MARGIN_S = 10.0


def _with_egress_rewrite(
    synthesis: PhaseStep, egress_rewrite: Callable, rewrite_phase_key: str
) -> PhaseStep:
    """The Synthesis step, then the rewrite in what is left of its deadline."""

    async def fn(state: PipelineState, services: WorkflowServices, **kwargs: Any) -> None:
        started = time.monotonic()
        await synthesis.fn(state, services, **kwargs)
        left = get_phase_timeout(synthesis.name) - (time.monotonic() - started)
        budget = min(left - _REWRITE_MARGIN_S, get_phase_timeout("Egress Rewrite"))
        # Under its own phase key: call_llm books the tokens there, and does not
        # add a Synthesis quality-retry hint to the rewrite prompt.
        synthesis_key = getattr(state, "_current_phase_key", "")
        state._current_phase_key = rewrite_phase_key
        try:
            await egress_rewrite(state, services, budget_s=budget)
        except Exception as exc:
            # A rewrite bug must not fail Synthesis and lose its answer.
            from reasoner.application.flows.egress_rewrite_phase import _record

            services.log("EGRESS_REWRITE", f"Rewrite failed, keeping original: {exc}", state)
            _record(state, {"rewritten": False, "rejected_reason": f"rewrite failed: {exc}"})
        finally:
            state._current_phase_key = synthesis_key

    return PhaseStep(synthesis.num, synthesis.name, fn, synthesis.serializer, synthesis.critical)


async def _rewrite_ran_in_synthesis(state: PipelineState, services: WorkflowServices) -> None:
    """The rewrite already ran inside Synthesis; this step only reports it."""


class WorkflowRunner:
    """
    Executes a WorkflowStrategy with full lifecycle management:
    - Retries on failure or low quality
    - Timeouts per phase
    - Quality monitoring
    - Event publishing to the EventBus
    """

    def __init__(
        self,
        services: WorkflowServices,
        monitor: PhaseMonitor | None = None,
        observer: PhaseObserver | None = None,
        span_factory: _SpanFactory | None = None,
    ):
        self.services = services
        self.monitor = monitor or PhaseMonitor(services.router)
        self.bus = get_event_bus()
        # A driver's own in-order side effects (SSE frames, WebSocket fan-out,
        # event-store writes). See PhaseObserver for why these are not bus
        # subscribers.
        self.observer = observer
        # Wraps one attempt at the phase body. The SSE driver passes PhaseSpan,
        # which needs a run_id the runner has no business knowing.
        self.span_factory = span_factory or (lambda step, state: nullcontext())

    async def run(
        self,
        strategy: WorkflowStrategy,
        state: PipelineState,
        config: Any = None
    ) -> PipelineState:
        """Template Method: the one phase loop every flow shares.

        This used to delegate to ``strategy.execute()``, and all 21 strategies
        implemented that as the same four lines -- except two, which is the
        whole problem. Work held in an ``execute()`` override ran on the CLI
        only, because the SSE driver builds its own list from ``get_phases()``
        and never called ``execute()``. ``ArticleFlow`` had already found that
        out and moved its work into phases (``article_phases.py:79-86``,
        ``:378-384``); ``writing.py`` (augmentation) and ``delphi.py`` (the
        converged dissent skip) still had it. Seven more strategies dropped the
        ``step.critical`` check entirely, so ``jury.py:63``'s critical Critic
        Pool was fatal on the web and non-fatal on the CLI.

        Strategies now supply steps and nothing else.
        """
        for step in resolve_phases(strategy, state):
            # Through services, not self.run_phase: PipelineWorkflowServices
            # takes its bare `await step.fn(...)` fallback when it was built
            # without a runner, which is what WORKFLOW_RUNNER_ENABLED switches.
            # Calling self.run_phase here would execute the runner's retry and
            # quality layer even with the flag off.
            success = await self.services.run_phase(step, state)
            if not success and (step.critical or getattr(state, "_run_fatal", False)):
                # The driver reads this: the run stopped early, it did not finish.
                state._run_fatal = True
                break
        return state

    async def run_phase(
        self,
        step: PhaseStep,
        state: PipelineState,
        **kwargs: Any
    ) -> bool:
        """
        Execute a single PhaseStep with retries, quality checks, and events.
        Returns True if successful, False if fatal error occurred.

        Driver-specific side effects — SSE frames, WebSocket fan-out,
        event-store writes, Langfuse spans — arrive through ``observer`` and
        ``span_factory`` rather than through a second copy of this loop.
        """
        num = step.num
        name = step.name
        fn = step.fn
        critical = step.critical
        obs = self.observer

        phase_key = f"Phase {num}: {name}"
        state._current_phase_key = phase_key

        # P1.9: Stop once a spend cap was crossed in an earlier phase. It is a
        # failure, not a skip: returning True here finished the run with no
        # synthesis and `errors: []`, so it was recorded as completed and its
        # empty answer was cached and replayed.
        if getattr(state, "_spend_cap_exceeded", False):
            logger.info("Spend cap exceeded — stopping before phase %s", phase_key)
            state.phase_tokens[phase_key] = {"input": 0, "output": 0}
            cap = getattr(state, "spend_cap_hit", "") or "spend"
            state.add_error(f"Run halted: {cap} spend cap reached before {phase_key}")
            state._run_fatal = True
            return False

        if obs is not None:
            await obs.on_phase_start(step, state)

        start_evt = make_event(
            EventType.PHASE_STARTED,
            aggregate_id=event_aggregate_id(state),
            version=1,
            phase_name=name,
            phase_number=num
        )
        await self.bus.publish(start_evt)

        max_retries = get_phase_retry_budget(name)
        phase_start_time = time.monotonic()

        errored = False
        quality_result = None
        # Set instead of returning from inside the loop, so the hint below is
        # always popped, whichever way the loop ends.
        stop_run = False
        error_retrying = False
        for attempt in range(max_retries + 1):
            # Scoped to this attempt: a retryable failure that a later attempt
            # recovers from must not still mark the phase failed
            # (docs/plans/audit-remediation-2-2026-10-20.md FLOW-1).
            errored = False
            try:
                timeout = get_phase_timeout(name)
                deadline = asyncio.timeout(timeout)
                # Read by services.call_llm: an error retry sends the same prompt,
                # and the token cache may hold the reply that just failed (an empty
                # thesis is cached like any other answer). Reset however fn exits.
                retry_mark = error_retry_phase.set(name) if error_retrying else None
                # A reply this attempt cached and then raised on would be replayed
                # by the next run with the same prompt; take it back.
                cache_writes = cache_scope.begin()
                try:
                    try:
                        async with self.span_factory(step, state), deadline:
                            await fn(state, self.services, **kwargs)
                    except Exception as exc:
                        # A provider fault, dropped connection or timeout says
                        # nothing about the replies already stored; keep them.
                        if not isinstance(exc, (ProviderError, ConnectionError, TimeoutError)):
                            await cache_scope.discard()
                        raise
                except TimeoutError as exc:
                    # Only our own deadline is a phase timeout. A TimeoutError
                    # raised inside the phase (an HTTP client, a lock) is an
                    # ordinary error and goes through the retry policy below.
                    if deadline.expired():
                        raise _PhaseTimeout from exc
                    raise
                finally:
                    cache_scope.end(cache_writes)
                    if retry_mark is not None:
                        error_retry_phase.reset(retry_mark)

                quality_result = await self.monitor.evaluate(name, state, attempt=attempt + 1)

                # Recorded here rather than by a driver: it was only ever written
                # by the SSE loop, so a CLI run's history (read into the Neuro
                # memory metadata) came out empty.
                state.quality_history.append({
                    "phase": name,
                    "attempt": attempt + 1,
                    "score": quality_result.score,
                    "passed": quality_result.passed,
                })
                if obs is not None:
                    await obs.on_phase_quality(step, state, quality_result, attempt + 1)

                quality_evt = make_event(
                    EventType.PHASE_QUALITY_CHECKED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    phase_name=name,
                    score=quality_result.score,
                    passed=quality_result.passed,
                    reason=quality_result.reason
                )
                await self.bus.publish(quality_evt)

                if quality_result.passed:
                    break

                # The cap is checked only at phase start. A retry of a phase that
                # tripped it (premium synthesis, "high" effort) kept spending
                # (docs/plans/audit-remediation-2026-10-20.md BIL-9).
                if attempt < max_retries and getattr(state, "_spend_cap_exceeded", False):
                    self.services.log(
                        name, "Spend cap reached; keeping this attempt, no retry.", state
                    )
                    break

                if attempt < max_retries:
                    # Set on every quality retry, not only when the judge had
                    # suggestions: services.call_llm reads its presence as "this
                    # is a retry", prepends it to the prompt, and skips the cache
                    # that still holds the answer that just failed.
                    state.quality_hints[name] = (
                        " ".join(quality_result.suggestions)
                        or quality_result.reason
                        or "The previous attempt failed the quality check."
                    )

                    self.services.log(name, f"Quality check failed (score: {quality_result.score}). Retrying...", state)
                    if obs is not None:
                        await obs.on_phase_retry(
                            step, state, quality_result, attempt + 1, max_retries + 1
                        )
                    reset_phase_state(name, state)

                    retry_evt = make_event(
                        EventType.PHASE_RETRIED,
                        aggregate_id=event_aggregate_id(state),
                        version=1,
                        phase_name=name,
                        attempt=attempt + 1,
                        reason=quality_result.reason
                    )
                    await self.bus.publish(retry_evt)
                else:
                    self.services.log(name, f"Quality check failed after {max_retries} retries.", state)

            except _PhaseTimeout as exc:
                errored = True
                err_msg = f"Phase timeout: {name} exceeded {timeout}s"
                await self._handle_phase_error(step, state, err_msg, is_fatal=critical, exc=exc)
                stop_run = critical
                break

            except Exception as exc:
                errored = True
                err_type = classify_error(exc)
                err_msg = f"{type(exc).__name__}: {str(exc)}"
                run_fatal = is_run_fatal(exc)
                # A retry re-runs, and re-bills, the whole phase: once this attempt
                # crossed the spend cap there is none, as on the quality-retry path (BIL-9).
                will_retry = (
                    not run_fatal and is_retryable(exc) and attempt < max_retries
                    and not getattr(state, "_spend_cap_exceeded", False)
                )
                # Fatal means the run ends here. An error about to be retried is
                # not, and neither is any error of a non-critical phase, whether
                # it was retryable or not: the run goes on to synthesis, and a
                # client that reads fatal=True hides that answer behind an error.
                is_fatal = run_fatal or (critical and not will_retry)

                await self._handle_phase_error(step, state, err_msg, is_fatal=is_fatal, exc=exc)

                # P5 step 5: a non-critical phase failing normally just breaks,
                # and the run synthesises over the missing phase. That is the
                # right call for a bad model or a malformed response. It is the
                # wrong call when the credit balance is empty or the key was
                # rejected: every remaining phase fails the same way, so the
                # run spends its whole budget of wall-clock to produce a
                # synthesis over nothing and still reports success.
                if run_fatal:
                    state._run_fatal = True  # read by run(): a non-critical phase must not carry on
                    stop_run = True
                    break

                if not will_retry:
                    stop_run = critical
                    break

                self.services.log(name, f"Error: {err_msg}. Retrying...", state)
                error_retrying = True
                # The failed attempt may have appended partial output; the
                # retry must not add to it (as the quality retry already does).
                reset_phase_state(name, state)
                await asyncio.sleep(1)

        # A hint is advice for the *next* attempt at this phase. Left in place it
        # is handed to whichever phase happens to share the name later in a
        # resumed or multi-pass run.
        state.quality_hints.pop(name, None)

        if stop_run:
            return False
        if errored:
            return not critical

        # Reached either because the gate passed, or because it failed after
        # spending the whole retry budget. Both are completions: the phase ran,
        # produced output and cost money, and the SSE driver emitted
        # phase_complete for both. `critical` governs execution failure, not a
        # score -- abandoning the run over a low score discards an answer the
        # caller has already paid most of the way for.
        duration = time.monotonic() - phase_start_time
        state.phase_durations[phase_key] = duration

        complete_evt = make_event(
            EventType.PHASE_COMPLETED,
            aggregate_id=event_aggregate_id(state),
            version=1,
            phase_name=name,
            duration_seconds=duration,
            tokens=state.phase_tokens.get(phase_key, {"input": 0, "output": 0})
        )
        await self.bus.publish(complete_evt)
        if obs is not None:
            await obs.on_phase_complete(step, state, duration, quality_result)
        return True

    async def _handle_phase_error(
        self,
        step: PhaseStep,
        state: PipelineState,
        message: str,
        is_fatal: bool,
        exc: BaseException | None = None,
    ) -> None:
        name = step.name
        # `message` is usually "{Type}: {str(exc)}", and an upstream error body
        # can echo a key or DSN. It fans out to state.errors (returned in the
        # `done` frame), the log, the SSE/WS observer and the event bus, so it
        # is redacted (and capped) once here.
        message = redact_capped(message)
        state.errors.append(message)
        self.services.log(name, f"ERROR: {message}", state)

        if self.observer is not None:
            await self.observer.on_phase_error(step, state, exc, message, is_fatal)

        fail_evt = make_event(
            EventType.PHASE_FAILED,
            aggregate_id=event_aggregate_id(state),
            version=1,
            phase_name=name,
            error=message,
            is_fatal=is_fatal
        )
        await self.bus.publish(fail_evt)

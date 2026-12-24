"""The per-phase quality gate has to actually execute.

In `api/execution/pipeline.py` the whole gate — `phase_monitor.evaluate`, the
`phase_quality` frame, `state.quality_history`, hint injection, the
`phase_retry` frame and `reset_phase_state` — sat *after* a `try` whose body
ended in `break` and whose two handlers ended in `break`. Every branch left the
retry loop before reaching it, so the gate had never run once in production.

Line coverage could not see that. The enclosing `for retry_attempt` loop is
exercised on every run, so it reads as covered while the statements inside it
are unreachable. That is why this file exists as a behavioural test and why
`tests/architecture/test_unreachable_after_try.py` exists as a structural one:
neither catches the other's failure.

The test drives `PipelineExecutionService.execute_run` with a single phase whose
quality evaluation fails on the first attempt and passes on the second, and
asserts the consequences a user would see.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from reasoner.application.commands import RunPipelineCommand
from reasoner.application.flows.base import PhaseStep
from reasoner.domain.pipeline_state import PipelineState

# Budget 1 in PHASE_RETRY_BUDGETS, i.e. two attempts: one retry is exactly the
# budget this test needs and the smallest that exercises the branch.
PHASE_NAME = "Perspectives"


@dataclass
class _Quality:
    score: float
    passed: bool
    reason: str
    suggestions: list[str]


class _FakeMonitor:
    """Fails the first attempt, passes the second."""

    def __init__(self, router, preset_name=None):
        self.attempts: list[int] = []

    async def evaluate(self, name, state, attempt: int = 1):
        self.attempts.append(attempt)
        if attempt == 1:
            return _Quality(3.0, False, "too thin", ["add a second perspective"])
        return _Quality(8.0, True, "ok", [])


@pytest.fixture
def harness(monkeypatch):
    """Stub everything around the retry loop, leaving the loop itself real."""
    import reasoner.api.execution.pipeline as mod

    router = MagicMock()
    router.describe.return_value = "test-router"

    calls = SimpleNamespace(
        router=router,
        phase_runs=0, reset=[], monitor=None, persisted=[], preflight_error=None, block_phase=None,
        phase_error=None, critical=False,
    )

    async def phase_fn(state, services):
        calls.phase_runs += 1
        if calls.block_phase is not None:
            await calls.block_phase.wait()
        if calls.phase_error is not None:
            raise calls.phase_error
        state.errors.append(f"attempt-{calls.phase_runs}") if False else None

    class _Strategy:
        def get_phases(self, state):
            return [
                PhaseStep(2.0, PHASE_NAME, phase_fn, lambda s: {"ok": True}, critical=calls.critical)
            ]

    class _Factory:
        def get_strategy(self, method):
            return _Strategy()

    class _Orchestrator:
        def __init__(self, *a, **kw):
            pass

        async def preflight(self, req, initial_state=None, user_id=None):
            if calls.preflight_error is not None:
                raise calls.preflight_error
            return SimpleNamespace(
                action="pipeline",
                gate_reasoning=None,
                router=router,
                effective_preset_name="multi-perspective-budget",
                auto_selected_method=None,
                recalled_chunks=None,
                conversation_history=None,
                previous_synthesis=None,
                turn_number=1,
            )

        async def postflight(self, *a, **kw):
            return None

    class _PipelineService:
        def create_pipeline(self, **kw):
            # PipelineWorkflowServices is no longer stubbed: execute_run hands
            # the real one to WorkflowRunner, so the fake pipeline has to carry
            # what that adapter reads off it.
            return SimpleNamespace(
                _get_method_from_preset=lambda: "multi-perspective",
                router=router,
                _log=lambda phase, message, state: None,
                # The pivot, and the steps after the phases (verify, probe,
                # translate out); the questions here are English.
                _phase_pivot_in=lambda *a, **k: asyncio.sleep(0),
                _finish_answer=lambda *a, **k: asyncio.sleep(0),
            )

    class _RunStore:
        async def add(self, run_id, user_id=None):
            return asyncio.Event()

        async def remove(self, run_id):
            return None

    def _fake_monitor(router_, preset_name=None):
        calls.monitor = _FakeMonitor(router_, preset_name)
        return calls.monitor

    monkeypatch.setattr(mod, "_run_store", _RunStore())
    monkeypatch.setattr(mod, "PipelineOrchestrator", _Orchestrator)
    monkeypatch.setattr(mod, "PipelineService", _PipelineService)
    monkeypatch.setattr(mod, "PhaseMonitor", _fake_monitor)
    monkeypatch.setattr(
        "reasoner.application.flows.runner.reset_phase_state",
        lambda name, state: calls.reset.append(name),
    )
    monkeypatch.setattr(mod, "check_run_allowed", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "apply_spend_limits", lambda *a, **kw: None)
    class _NoHistory:
        async def save(self, entry):
            return None

    monkeypatch.setattr(mod, "history_repo", lambda: _NoHistory())

    async def _tier(user_id, **kwargs):
        return SimpleNamespace(value="free")

    async def _persist(evt):
        calls.persisted.append(evt)
        return True

    monkeypatch.setattr(mod, "resolve_user_tier", _tier)
    # Event persistence lives in RunStream now, not in the execution module.
    monkeypatch.setattr("reasoner.api.execution.sse_observer._persist_event", _persist)
    monkeypatch.setattr(
        mod, "get_pipeline_ownership_repo",
        lambda: SimpleNamespace(set_owner=lambda *a, **kw: asyncio.sleep(0)),
    )

    monkeypatch.setattr("reasoner.application.flows.factory.WorkflowFactory", _Factory)
    # Layer B appends an "Egress Rewrite" step to every flow when enabled, which
    # would put a second phase through the gate and make these counts depend on a
    # deployment setting rather than on the loop.
    monkeypatch.setattr(
        "reasoner.application.services.egress_policy.resolve_egress_policy",
        lambda **kw: SimpleNamespace(layer_b_enabled=False),
    )

    return calls


async def _run(mod_calls) -> list[dict]:
    events, _state = await _run_returning_state(mod_calls)
    return events


async def _run_returning_state(mod_calls) -> tuple[list[dict], object]:
    events, outcome = await _execute(mod_calls)
    return events, outcome.state


async def _execute(mod_calls) -> tuple[list[dict], object]:
    from reasoner.api.execution.pipeline import PipelineExecutionService

    events: list[dict] = []

    async def sse_emit(payload):
        if isinstance(payload, dict):
            events.append(payload)

    command = RunPipelineCommand(
        command_id="quality-gate-test",
        timestamp=0.0,
        problem="Does the quality gate run?",
        preset="multi-perspective-budget",
    )
    outcome = await PipelineExecutionService().execute_run(
        command, MagicMock(), sse_emit, user_id=None, initial_state=PipelineState(
            problem="Does the quality gate run?", preset_name="multi-perspective-budget"
        ),
    )
    return events, outcome


@pytest.mark.asyncio
async def test_cancel_before_the_phases_still_tears_the_run_down(harness, monkeypatch):
    """add(), the history read, the first emit and both helper tasks sat before
    the try, so a disconnect there skipped _teardown: run_owner stayed set and
    the cancel relay polled Redis forever (defect audit D5)."""
    import reasoner.api.execution.pipeline as mod

    torn: list[str] = []
    real_teardown = mod._teardown

    async def _spy(ctx, run_id):
        torn.append(run_id)
        await real_teardown(ctx, run_id)

    async def _cancelled(self):
        raise asyncio.CancelledError

    removed: list[str] = []
    real_remove = mod._run_store.remove

    async def _remove(run_id):
        removed.append(run_id)
        await real_remove(run_id)

    monkeypatch.setattr(mod, "_teardown", _spy)
    monkeypatch.setattr(mod._run_store, "remove", _remove)
    monkeypatch.setattr(mod.RunStream, "continue_history", _cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _execute(None)
    assert len(torn) == 1
    assert removed == torn  # the run left the store
    relays = [
        t for t in asyncio.all_tasks()
        if "_relay_remote_cancel" in repr(t.get_coro()) and not t.done()
    ]
    assert relays == []  # no cancel relay left polling


@pytest.mark.asyncio
async def test_execute_run_returns_the_state_it_built(harness):
    """The streaming path's return value, which nothing asserted until now.

    `execute_run` is annotated `-> PipelineState` and every path returned None:
    four bare `return`s and a fall-through. RunPipelineCommandHandler assigns
    that to `state` and passes it straight to `_completion_payload`, which
    reads `state.phase_tokens`. So every finished web run raised
    AttributeError in the handler *after* the client already had its `done`
    frame -- recording PIPELINE_FAILED instead of PIPELINE_COMPLETED and
    emitting a spurious trailing `error` frame.

    tests/test_completion_event_contract.py drives handler.handle() without
    sse_emit, so it exercises the non-streaming branch and never saw this.
    This test rides the harness above because that is what drives execute_run
    end to end.
    """
    _events, state = await _run_returning_state(harness)

    assert state is not None, "execute_run returned None; the handler cannot complete the run"
    assert isinstance(state, PipelineState)
    assert state.problem == "Does the quality gate run?"


@pytest.mark.asyncio
async def test_failed_quality_check_retries_the_phase(harness):
    """A failing evaluation with budget left must produce a second attempt."""
    events = await _run(harness)

    assert harness.monitor is not None, "phase_monitor.evaluate was never reached"
    assert harness.monitor.attempts == [1, 2], (
        f"expected two evaluations, got {harness.monitor.attempts}"
    )
    assert harness.phase_runs == 2, f"phase ran {harness.phase_runs}x, expected a retry"
    assert harness.reset == [PHASE_NAME], "state was not reset between attempts"

    types = [e.get("type") for e in events]
    assert types.count("phase_quality") == 2, types
    assert "phase_retry" in types, types


@pytest.mark.asyncio
async def test_quality_result_reaches_the_client(harness):
    """The gate's verdict is part of phase_complete, not just an internal score."""
    events = await _run(harness)

    retry = next(e for e in events if e.get("type") == "phase_retry")
    assert retry["attempt"] == 1
    assert retry["max_attempts"] == 2
    assert retry["reason"] == "too thin"

    complete = next(e for e in events if e.get("type") == "phase_complete")
    assert complete["data"]["quality"] == {"score": 8.0, "passed": True}


@pytest.mark.asyncio
async def test_run_gate_resolves_tier_with_the_long_budget_and_no_fallback_memory(harness, monkeypatch):
    """The gate that decides a run the caller already reserved credits for must not
    inherit the request path's 1s cap or its remembered-FREE fallback."""
    import reasoner.api.execution.pipeline as mod
    from reasoner.application.services.spend_limit_service import RUN_TIER_LOOKUP_TIMEOUT_S

    seen = {}

    async def _tier(user_id, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(value="free")

    monkeypatch.setattr(mod, "resolve_user_tier", _tier)
    await _run(harness)

    assert seen == {"timeout": RUN_TIER_LOOKUP_TIMEOUT_S, "use_fallback_cache": False}


@pytest.mark.asyncio
async def test_spend_cap_stops_quality_retries(harness, monkeypatch):
    """BIL-9: the cap was checked only at phase start, so a phase that tripped
    it still ran its quality-gate retries and kept spending."""
    original = _FakeMonitor.evaluate

    async def evaluate(self, name, state, attempt: int = 1):
        state._spend_cap_exceeded = True  # this attempt's calls crossed the cap
        return await original(self, name, state, attempt)

    monkeypatch.setattr(_FakeMonitor, "evaluate", evaluate)
    await _run(harness)

    assert harness.monitor.attempts == [1]
    assert harness.phase_runs == 1, "no retry once the spend cap has tripped"


@pytest.mark.asyncio
async def test_finished_run_is_a_completed_outcome(harness):
    _events, outcome = await _execute(harness)

    assert outcome.status == "completed"
    assert isinstance(outcome.state, PipelineState)


@pytest.mark.asyncio
async def test_preflight_failure_is_a_failed_outcome_with_its_cause(harness):
    """RUN-8: the state is None here, and the handler used to dereference it."""
    harness.preflight_error = ValueError("API key OPENROUTER_API_KEY not set")

    events, outcome = await _execute(harness)

    assert outcome.status == "failed"
    assert outcome.state is None
    assert "ValueError" in (outcome.reason or "")
    assert any(e.get("type") == "error" for e in events)


@pytest.mark.asyncio
async def test_disconnect_leaves_a_terminal_event_in_the_store(harness):
    """RUN-7: CancelledError skipped every terminal write, so the stored run
    stayed `running` for ever and could be resumed as if it were live."""
    from reasoner.core.events.domain_events import EventType

    harness.block_phase = asyncio.Event()  # the phase never finishes by itself
    task = asyncio.ensure_future(_execute(harness))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if harness.phase_runs:
            break
    assert harness.phase_runs, "the phase never started"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    terminal = [
        e for e in harness.persisted
        if e.event_type in (
            EventType.PIPELINE_FAILED, EventType.PIPELINE_COMPLETED, EventType.PIPELINE_CANCELLED
        )
    ]
    assert terminal, "no terminal event was persisted on disconnect"
    assert terminal[-1].event_type == EventType.PIPELINE_CANCELLED
    assert "client_disconnected" in terminal[-1].reason


@pytest.mark.asyncio
async def test_critical_phase_failure_ends_the_run_as_failed(harness):
    """The runner stops on a critical failure, but execute_run used to finish it as completed."""
    from reasoner.core.events.domain_events import EventType

    harness.critical = True
    harness.phase_error = ValueError("boom")
    events, outcome = await _execute(harness)

    assert outcome.status == "failed"
    assert not any(e.get("type") == "done" and not e.get("errors") for e in events)
    assert any(e.event_type == EventType.PIPELINE_FAILED for e in harness.persisted)


@pytest.mark.asyncio
async def test_non_critical_phase_failure_still_completes(harness):
    harness.phase_error = ValueError("boom")
    _events, outcome = await _execute(harness)

    assert outcome.status == "completed"


@pytest.mark.asyncio
async def test_stop_from_another_worker_cancels_a_hung_preflight(harness, monkeypatch):
    """Only _run_phases watched Redis; a Stop during preflight was never seen."""
    import reasoner.api.execution.pipeline as mod

    async def hang(self, req, initial_state=None, user_id=None):
        await asyncio.Event().wait()

    async def remote_flag(run_id):
        return True

    monkeypatch.setattr(mod.PipelineOrchestrator, "preflight", hang)
    monkeypatch.setattr(mod._run_store, "is_cancelled", remote_flag, raising=False)
    monkeypatch.setattr(mod, "_CANCEL_POLL_SECONDS", 0.05)

    events, outcome = await asyncio.wait_for(_execute(harness), timeout=5)

    assert outcome.status == "cancelled"
    assert any(e.get("type") == "cancelled" for e in events)


@pytest.mark.asyncio
async def test_web_driver_attaches_uploads_before_the_phases_run(harness, monkeypatch):
    """Audit 8 WS12-3: this driver never calls ReasonerPipeline.run, where the
    attachment block used to be added, so an upload reached no phase prompt."""
    import reasoner.api.execution.pipeline as mod
    from reasoner.api.execution.pipeline import PipelineExecutionService
    from reasoner.api.schemas import RunRequest

    seen: list[tuple[int, list]] = []

    async def _attach_files(state):
        seen.append((harness.phase_runs, list(state.attachments)))

    class _PipelineService:
        def create_pipeline(self, **kw):
            return SimpleNamespace(
                _get_method_from_preset=lambda: "multi-perspective",
                router=MagicMock(),
                _log=lambda phase, message, state: None,
                _attach_files=_attach_files,
                _phase_pivot_in=lambda *a, **k: asyncio.sleep(0),
            )

    monkeypatch.setattr(mod, "PipelineService", _PipelineService)
    attachment = {
        "file_id": "0a1b2c3d", "filename": "notes.txt",
        "mime_type": "text/plain", "extracted_text": "The launch moved to March.",
    }
    req = RunRequest(problem="Summarise the attachment", attachments=[attachment])
    command = RunPipelineCommand(
        command_id="attach-test", timestamp=0.0, problem=req.problem,
        preset="multi-perspective-budget", metadata={"request": req},
    )

    async def sse_emit(payload):
        return None

    await PipelineExecutionService().execute_run(command, MagicMock(), sse_emit, user_id=None)

    assert len(seen) == 1
    phase_runs_at_call, attachments = seen[0]
    assert phase_runs_at_call == 0
    assert attachments[0]["extracted_text"] == "The launch moved to March."


@pytest.mark.asyncio
async def test_spend_cap_stops_error_retries(harness, monkeypatch):
    """Application audit F4: the error-retry branch re-ran (and re-billed) a phase
    whose attempt had crossed the spend cap; the quality branch already stopped."""
    from reasoner.core.exceptions import ProviderUnavailableError

    # Trips during the attempt, as a multi-call phase does: clear at the
    # phase-start check, set once the phase body has run.
    monkeypatch.setattr(PipelineState, "_spend_cap_exceeded",
                        property(lambda self: harness.phase_runs >= 1), raising=False)
    harness.phase_error = ProviderUnavailableError("503 upstream")

    await _run(harness)

    assert harness.phase_runs == 1, "no retry once the spend cap has tripped"


@pytest.mark.asyncio
async def test_phase_events_carry_the_run_id(harness, monkeypatch):
    """Application audit F7: a fresh run has no conversation_id, so every phase
    event went to aggregate "unknown" and Langfuse mixed concurrent runs."""
    import reasoner.application.flows.runner as runner

    seen: list[str] = []
    real = runner.make_event

    def spy(event_type, **kw):
        seen.append(kw.get("aggregate_id"))
        return real(event_type, **kw)

    monkeypatch.setattr(runner, "make_event", spy)
    await _run(harness)

    assert seen and set(seen) == {"quality-gate-test"}


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_runs_model_calls_reach_the_admin_leaderboard(
    harness, monkeypatch, tmp_path, fails,
):
    """Nothing wrote the store the leaderboard reads, so it was always empty.

    A failed run counts too: leaving it out would flatter the model that broke it.
    """
    from reasoner.api.routes import admin
    from reasoner.application.services import online_learning as ol
    from reasoner.bootstrap import init_call_telemetry
    from reasoner.core.ports.telemetry_port import set_call_telemetry_store
    from reasoner.core.settings import settings
    from reasoner.domain.telemetry import LLMCallTelemetry

    monkeypatch.setattr(settings, "ACR_TELEMETRY_DB_PATH", str(tmp_path / "new" / "calls.db"))
    monkeypatch.setattr(admin, "_require_admin", lambda request: None)
    harness.router.telemetry = ol.RunCallRecorder()
    harness.router.routing_ids = {"scoring": "claude-sonnet"}
    harness.router.fallback_routing_ids = {}
    harness.router.primary_id = "claude-sonnet"
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(5):  # the leaderboard skips models with fewer calls
        await harness.router.telemetry.record_call(LLMCallTelemetry(
            call_id=f"c{i}", run_id="r", timestamp=now, model_id="served/unknown",
            role="scoring", preset_id="p", method="m", phase=0, latency_ms=10.0,
            input_tokens=1, output_tokens=1, cost_usd=0.0, success=i > 0,
        ))
    if fails:
        harness.phase_error, harness.critical = RuntimeError("boom"), True

    init_call_telemetry()
    try:
        _events, outcome = await _execute(harness)
        await asyncio.gather(*ol._BACKGROUND)
    finally:
        set_call_telemetry_store(None)

    assert outcome.status == ("failed" if fails else "completed")
    board = (await admin.acr_leaderboard(None, "scoring"))["leaderboard"]
    assert [(r["model_id"], r["total_calls"], r["success_rate"]) for r in board] == [
        ("served/unknown", 5, 0.8)
    ]

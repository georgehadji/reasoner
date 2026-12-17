"""Audit A-01: unbilled run-level steps reach the web (SSE) path, not only the CLI."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from reasoner.api.execution import pipeline as web
from reasoner.application.flows import synthesis_phase
from reasoner.application.flows.base import PhaseStep
from reasoner.application.flows.runner import WorkflowRunner
from reasoner.application.services.run_steps import drain_fallback_events
from reasoner.domain.models import ClaimLabel
from reasoner.domain.pipeline_state import PipelineState

EVENT = {"role": "synthesis", "intended": "a", "actual": "b", "reason": "429", "ts": 1.0}


class _Services:
    """Stands in for PipelineWorkflowServices: runs the step body, nothing else."""

    router = None

    async def run_phase(self, step, state):
        await step.fn(state, self)
        return True


class _Strategy:
    def __init__(self, fn):
        self._fn = fn

    def get_phases(self, state):
        return [PhaseStep(5, "Synthesis", self._fn, lambda s: {})]


async def test_runner_path_records_reliability_without_pipeline_run(monkeypatch):
    """The SSE driver calls WorkflowRunner.run, never ReasonerPipeline.run."""

    async def fake_synthesize(state, services):
        state.final_solution = SimpleNamespace(
            scope={"as_of": "2026-11-14"},
            claim_labels={"a": ClaimLabel.VERIFIED},
            verification_audit={},
            reliability={},
        )

    monkeypatch.setattr(synthesis_phase, "_synthesize", fake_synthesize)
    state = PipelineState(problem="p")
    runner = WorkflowRunner(_Services(), monitor=object())

    await runner.run(_Strategy(synthesis_phase.run_synthesis_phase), state)

    assert state.final_solution.reliability["level"]


def test_drain_moves_events_once():
    state = PipelineState(problem="p")
    router = SimpleNamespace(_fallback_buffer=[dict(EVENT)])

    drain_fallback_events(state, router)
    drain_fallback_events(state, router)

    assert state.meta.fallback_events == [EVENT]
    assert router._fallback_buffer == []


def test_drain_tolerates_router_without_buffer():
    state = PipelineState(problem="p")
    drain_fallback_events(state, SimpleNamespace())
    assert state.meta.fallback_events == []


@pytest.mark.parametrize("early", [True, False])
async def test_finish_run_saves_fallback_events(monkeypatch, early):
    """What postflight persists is state.meta.fallback_events; it used to be empty."""
    state = PipelineState(problem="p")
    router = SimpleNamespace(_fallback_buffer=[dict(EVENT)])
    if early:
        drain_fallback_events(state, router)
    seen: dict = {}

    async def postflight(st, req, user_id=None, run_id=None, router=None):
        seen["events"] = list(st.meta.fallback_events)

    async def done(*_a, **_k):
        return None

    async def no_history(*_a, **_k):
        return None

    monkeypatch.setattr(web, "_record_history", no_history)
    await web._finish_run(
        SimpleNamespace(postflight=postflight),
        SimpleNamespace(),
        state,
        None,
        "run-1",
        0.0,
        SimpleNamespace(done=done),
        router,
    )

    assert seen["events"] == [EVENT]


async def test_a_disconnect_after_done_does_not_cut_the_postflight(monkeypatch):
    """The client may hang up once it has `done` (the UI does when the next
    question starts). That cancel used to land inside postflight and drop the
    Neuro write the follow-up needs."""
    import asyncio

    state = PipelineState(problem="p")
    released = asyncio.Event()
    sent_done = asyncio.Event()
    finished: list[str] = []

    async def postflight(st, req, user_id=None, run_id=None, router=None):
        await released.wait()
        finished.append(run_id)

    async def done(*_a, **_k):
        sent_done.set()

    async def no_history(*_a, **_k):
        return None

    monkeypatch.setattr(web, "_record_history", no_history)
    task = asyncio.create_task(web._finish_run(
        SimpleNamespace(postflight=postflight), SimpleNamespace(), state, None,
        "run-1", 0.0, SimpleNamespace(done=done), SimpleNamespace(),
    ))
    await sent_done.wait()
    await asyncio.sleep(0)
    task.cancel()  # what run_stream's finally does when the consumer is gone
    with pytest.raises(asyncio.CancelledError):
        await task
    released.set()
    for _ in range(5):
        await asyncio.sleep(0)

    assert finished == ["run-1"]


async def test_a_disconnect_after_done_stores_no_cancellation(monkeypatch):
    """PIPELINE_COMPLETED stands: no PIPELINE_CANCELLED is written after it."""
    from reasoner.api.execution.sse_observer import RunStream
    from reasoner.core.events.domain_events import EventType

    async def emit(_frame):
        return None

    stream = RunStream("run-1", emit, lambda _ev: None)
    stored: list = []

    async def persist(event_type, **_fields):
        stored.append(event_type)

    monkeypatch.setattr(stream, "persist", persist)
    state = PipelineState(problem="p")
    await stream.done(state, {"input": 1, "output": 1}, 1.0)
    await stream.disconnected(state)

    assert stored == [EventType.PIPELINE_COMPLETED]

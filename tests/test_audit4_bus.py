"""Audit 4 follow-up: the shared event bus and headless.ask().

ask() added every default subscriber again on each call and stopped the
shared bus under any call still running, and skipped the stop when the run
raised. A bus left running on a closed loop then swallowed every later event,
a full subscriber lane dead-lettered critical events, and the overflow
dead-letter write ran as an unreferenced task.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner import headless
from reasoner.application.event_bus.bus import EventBus, get_event_bus, reset_event_bus
from reasoner.application.orchestrator import PreflightDecision
from reasoner.bootstrap import init_default_subscribers
from reasoner.core.events.domain_events import PipelineEventType as T
from reasoner.core.events.domain_events import make_event
from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.unit

HANDLE = "reasoner.application.handlers.handlers.RunPipelineCommandHandler.handle"


@pytest.fixture(autouse=True)
def fresh_bus(monkeypatch):
    reset_event_bus()
    monkeypatch.setattr(headless, "_bus_users", 0, raising=False)
    yield
    reset_event_bus()


def _pipeline_decision() -> PreflightDecision:
    router = MagicMock()
    router.call = AsyncMock(return_value=("x", {}))
    return PreflightDecision(
        action="pipeline", router=router,
        effective_preset_name="research-budget", auto_selected_method="research",
    )


def _preflight():
    return patch.object(
        headless.PipelineOrchestrator, "preflight",
        new=AsyncMock(return_value=_pipeline_decision()),
    )


@pytest.mark.asyncio
async def test_default_subscribers_are_registered_once_per_bus():
    bus = get_event_bus()
    await init_default_subscribers(bus)
    first = bus.total_subscribers

    await init_default_subscribers(bus)

    assert bus.total_subscribers == first


@pytest.mark.asyncio
async def test_ask_stops_the_bus_when_the_run_raises():
    with _preflight(), patch(HANDLE, new=AsyncMock(side_effect=RuntimeError("boom"))):
        with pytest.raises(RuntimeError):
            await headless.ask("Is X better than Y?", preset="research-budget")

    assert get_event_bus().stats()["running"] is False


@pytest.mark.asyncio
async def test_a_finished_ask_does_not_stop_the_bus_under_a_running_one():
    gate = asyncio.Event()
    state = PipelineState(problem="p")

    async def _handle(self, command):
        if command.problem.startswith("slow"):
            await gate.wait()
        return MagicMock(pipeline_state=state)

    with _preflight(), patch(HANDLE, new=_handle):
        slow = asyncio.create_task(headless.ask("slow question", preset="research-budget"))
        await asyncio.sleep(0)
        await headless.ask("fast question", preset="research-budget")

        assert get_event_bus().stats()["running"] is True, "the slow run still publishes"
        gate.set()
        await slow

    assert get_event_bus().stats()["running"] is False


def test_start_on_a_new_loop_replaces_a_worker_left_on_a_closed_one():
    bus = EventBus()
    received: list = []

    async def _handler(event):
        received.append(event.version)

    bus.subscribe(T.PIPELINE_STARTED, _handler)

    async def _request(version, *, stop):
        await bus.start()
        await bus.publish(make_event(T.PIPELINE_STARTED, aggregate_id="r", version=version))
        await bus.drain(timeout=2.0)
        if stop:
            await bus.stop()

    # The first request never stops the bus; its loop closes with the
    # subscriber's lane still registered.
    asyncio.run(_request(1, stop=False))
    asyncio.run(_request(2, stop=True))

    assert received == [1, 2]
    assert bus.stats()["dropped_event_count"] == 0


@pytest.mark.asyncio
async def test_a_full_lane_waits_for_critical_events_instead_of_dropping_them():
    bus = EventBus(max_queue_size=1)
    gate = asyncio.Event()
    received: list = []

    async def _slow(event):
        await gate.wait()
        received.append(event.version)

    bus.subscribe(T.PHASE_COMPLETED, _slow)
    await bus.start()
    bus._dead_letter_enabled = False
    publishers = [
        asyncio.create_task(bus.publish(make_event(
            T.PHASE_COMPLETED, aggregate_id="r", version=v,
        )))
        for v in (1, 2, 3, 4)
    ]
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(*publishers)
    await bus.stop()

    assert sorted(received) == [1, 2, 3, 4]
    assert bus.stats()["dropped_event_count"] == 0

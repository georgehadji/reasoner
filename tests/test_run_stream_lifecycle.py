"""Run stream lifecycle: WS replay, Stop races, shutdown (defect audit 2026-12-16, PR B).

See docs/plans/defect-audit-2026-12-16-fix-plan.md, findings 3, 5, 7, 12 and 13.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocketState

from reasoner.api.execution import cancel as cancel_mod
from reasoner.api.execution import pipeline as execution
from reasoner.infrastructure.websocket.manager import WebSocketManager, WebSocketMessage

pytestmark = [pytest.mark.unit]


class _WS:
    """Records what it was sent; each send yields, so other tasks can interleave."""

    def __init__(self, delay: float = 0.0):
        self.client_state = WebSocketState.CONNECTED
        self.accept = AsyncMock()
        self.delay = delay
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        await asyncio.sleep(self.delay)
        self.sent.append(json.loads(text))


def _frame(kind: str, **extra) -> WebSocketMessage:
    return WebSocketMessage(type="event", data={"type": kind, **extra}, pipeline_id="p")


def _received(ws: _WS) -> list[str]:
    return [m["data"].get("type") or m["data"].get("n") for m in ws.sent if m["type"] == "event"]


# ── 3. a finished run's buffer does not swallow the next run on its id ──────


@pytest.mark.asyncio
async def test_a_rerun_on_the_same_id_reaches_its_subscriber():
    mgr = WebSocketManager()
    ws = _WS()
    await mgr.connect(ws, "c1")
    await mgr.subscribe("c1", "p")
    for kind in ("start", "done", "start", "phase"):
        await mgr.broadcast_to_pipeline("p", _frame(kind))
    assert _received(ws) == ["start", "done", "start", "phase"]
    assert mgr.dropped_after_complete == 0


@pytest.mark.asyncio
async def test_a_late_event_after_done_is_still_dropped():
    mgr = WebSocketManager()
    await mgr.connect(_WS(), "c1")
    await mgr.subscribe("c1", "p")
    for kind in ("start", "done", "phase"):
        await mgr.broadcast_to_pipeline("p", _frame(kind))
    assert mgr.dropped_after_complete == 1


@pytest.mark.asyncio
async def test_the_last_unsubscribe_leaves_no_subscription_entry():
    mgr = WebSocketManager()
    await mgr.connect(_WS(), "c1")
    await mgr.subscribe("c1", "p")
    await mgr.unsubscribe("c1", "p")
    assert "p" not in mgr.subscriptions


# ── 13. a live event cannot overtake the replay ─────────────────────────────


@pytest.mark.asyncio
async def test_a_live_event_sent_mid_replay_arrives_after_the_replay():
    mgr = WebSocketManager()
    for n in range(3):
        await mgr.broadcast_to_pipeline("p", WebSocketMessage("event", {"n": n}, "p"))
    late = _WS(delay=0.01)
    await mgr.connect(late, "c1")
    sub = asyncio.create_task(mgr.subscribe("c1", "p"))
    await asyncio.sleep(0.005)  # the first replayed frame is in flight
    live = asyncio.create_task(
        mgr.broadcast_to_pipeline("p", WebSocketMessage("event", {"n": 99}, "p"))
    )
    await asyncio.gather(sub, live)
    assert _received(late) == [0, 1, 2, 99]


# ── 5. Stop racing a run ────────────────────────────────────────────────────


def _patch_runner(monkeypatch, run):
    monkeypatch.setattr(
        execution, "_build_runner", lambda *a, **k: SimpleNamespace(run=run)
    )
    from reasoner.application.flows.factory import WorkflowFactory

    monkeypatch.setattr(WorkflowFactory, "get_strategy", lambda self, method: object())


def _drive(stream, cancel_event):
    return execution._run_phases(
        SimpleNamespace(_finish_answer=AsyncMock()),
        SimpleNamespace(decomposition="given", _run_fatal=False), None, "r1",
        stream, None, cancel_event, "orchestrated",
    )


@pytest.mark.asyncio
async def test_a_run_that_finished_with_the_stop_counts_as_finished(monkeypatch):
    _patch_runner(monkeypatch, AsyncMock())
    stopped = asyncio.Event()
    stopped.set()
    stream = SimpleNamespace(both=AsyncMock(), emit=AsyncMock())
    assert await _drive(stream, stopped) is True
    stream.both.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelling_the_driver_while_it_stops_the_run_propagates(monkeypatch):
    async def slow_to_die(strategy, state):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # cleanup that outlives the Stop
            raise

    _patch_runner(monkeypatch, slow_to_die)
    stop = asyncio.Event()
    stream = SimpleNamespace(both=AsyncMock(), emit=AsyncMock())
    driver = asyncio.create_task(_drive(stream, stop))
    await asyncio.sleep(0.01)
    stop.set()
    await asyncio.sleep(0.05)  # the driver is waiting for the run to die
    driver.cancel()  # a disconnect or the absolute timeout
    with pytest.raises(asyncio.CancelledError):
        await driver
    stream.both.assert_not_awaited()


# ── 7. the terminal frame survives teardown ─────────────────────────────────


@pytest.mark.asyncio
async def test_teardown_lets_the_last_broadcast_finish(monkeypatch):
    delivered: list[dict] = []

    async def broadcast(run_id, payload, _tasks=None):
        await asyncio.sleep(0)
        delivered.append(payload)

    monkeypatch.setattr(cancel_mod, "_broadcast_ws", broadcast)
    ctx = cancel_mod.StreamingConnectionContext("r1")
    ctx.tracked_broadcast({"type": "cancelled"})
    await ctx.cleanup()
    assert delivered == [{"type": "cancelled"}]


@pytest.mark.asyncio
async def test_teardown_still_cancels_a_stuck_broadcast(monkeypatch):
    monkeypatch.setattr(cancel_mod, "_DRAIN_TIMEOUT_S", 0.05)

    async def stuck(run_id, payload, _tasks=None):
        await asyncio.sleep(10)

    monkeypatch.setattr(cancel_mod, "_broadcast_ws", stuck)
    ctx = cancel_mod.StreamingConnectionContext("r1")
    ctx.tracked_broadcast({"type": "done"})
    await asyncio.wait_for(ctx.cleanup(), timeout=1)
    assert not ctx._run_tasks


@pytest.mark.asyncio
async def test_a_second_cancel_during_the_drain_still_tears_down(monkeypatch):
    async def stuck(run_id, payload, _tasks=None):
        await asyncio.sleep(10)

    monkeypatch.setattr(cancel_mod, "_broadcast_ws", stuck)
    removed: list[str] = []

    async def remove(run_id):
        removed.append(run_id)

    monkeypatch.setattr(execution._run_store, "remove", remove)
    ctx = cancel_mod.StreamingConnectionContext("r1")
    ctx.tracked_broadcast({"type": "done"})
    broadcast = next(iter(ctx._run_tasks))
    teardown = asyncio.create_task(execution._teardown(ctx, "r1"))
    await asyncio.sleep(0.05)  # inside the drain
    teardown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await teardown
    assert broadcast.cancelled()
    assert removed == ["r1"]


# ── review follow-ups ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_stop_during_preflight_on_a_reused_id_reaches_the_subscriber():
    mgr = WebSocketManager()
    ws = _WS()
    await mgr.connect(ws, "c1")
    await mgr.subscribe("c1", "p")
    for kind in ("start", "done", "connecting", "cancelled"):
        await mgr.broadcast_to_pipeline("p", _frame(kind))
    assert _received(ws) == ["start", "done", "connecting", "cancelled"]


@pytest.mark.asyncio
async def test_subscribing_a_closed_socket_disconnects_it():
    mgr = WebSocketManager()
    ws = _WS()
    await mgr.connect(ws, "c1")
    ws.client_state = WebSocketState.DISCONNECTED
    await mgr.subscribe("c1", "p")
    for _ in range(3):
        await asyncio.sleep(0)  # disconnect() runs as a task
    assert mgr.get_connection_count() == 0
    assert "p" not in mgr.subscriptions


@pytest.mark.asyncio
async def test_a_busy_subscriber_does_not_delay_the_others():
    mgr = WebSocketManager()
    busy, other = _WS(), _WS()
    await mgr.connect(busy, "busy")
    await mgr.connect(other, "other")
    await mgr.subscribe("busy", "p")
    await mgr.subscribe("other", "p")
    mgr.subscriptions["p"] = ["busy", "other"]  # pin the busy one first
    lock = mgr._connection_locks["busy"]
    await lock.acquire()  # a replay or slow send in progress
    send = asyncio.create_task(mgr.broadcast_to_pipeline("p", _frame("phase")))
    await asyncio.sleep(0.05)
    assert _received(other) == ["phase"]
    lock.release()
    await send
    assert _received(busy) == ["phase"]


# ── 12. shutdown ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_background_task_that_died_does_not_abort_shutdown():
    from reasoner.api.maintenance import stop_background_task

    async def died():
        raise RuntimeError("maintenance blew up")

    task = asyncio.create_task(died())
    await asyncio.sleep(0)
    await stop_background_task(task, "maintenance loop")  # must not raise


@pytest.mark.asyncio
async def test_stop_bridge_cancels_the_bridge_task():
    mgr = WebSocketManager()
    mgr._bridge_enabled = True
    mgr._bridge_task = asyncio.create_task(asyncio.sleep(10))
    task = mgr._bridge_task
    await mgr.stop_bridge()
    assert task.cancelled()
    assert mgr._bridge_task is None and not mgr._bridge_enabled

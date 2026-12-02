"""
Architecture Risk: a failing handler must not block the event bus.

The bus retries a failing handler 3 times with backoff, then writes the event
to the dead-letter log. These tests pin the exact attempt count: they used to
assert only "at least once per event", so max_retries=0 passed, and they spent
67s in real backoff sleeps (audit 8 WS7-11).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from reasoner.core.events.domain_events import DomainEvent, EventType, make_event
from reasoner.core.settings import settings

ATTEMPTS_PER_EVENT = 4  # the first call plus max_retries=3


@pytest.fixture
def bus(monkeypatch, tmp_path):
    """A fresh bus whose backoff sleeps are recorded, not waited, and whose
    dead-letter log goes to tmp_path instead of the configured directory."""
    from reasoner.application.event_bus.bus import EventBus

    real_sleep = asyncio.sleep
    waits: list[float] = []

    async def no_wait(delay, *args, **kwargs):
        waits.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr(settings, "DEAD_LETTER_DIR", str(tmp_path))
    instance = EventBus()
    instance.waits = waits
    return instance


def _dead_letters(tmp_path) -> list[dict]:
    return [
        json.loads(line)
        for f in tmp_path.glob("dead_letter_events*.jsonl")
        for line in f.read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.asyncio
async def test_dead_letter_does_not_block_event_bus(bus, tmp_path) -> None:
    """Each failing event is retried exactly 3 times, then dead-lettered, and
    the next event is still delivered."""
    handler_failures = 0

    async def always_fails(event: DomainEvent) -> None:
        nonlocal handler_failures
        handler_failures += 1
        raise RuntimeError("simulated handler failure")

    bus.subscribe(EventType.PHASE_COMPLETED, always_fails)

    for i in range(5):
        await bus.publish(
            make_event(
                EventType.PHASE_COMPLETED,
                aggregate_id=f"test-{i}",
                version=1,
                phase_name=f"phase-{i}",
            )
        )

    assert handler_failures == 5 * ATTEMPTS_PER_EVENT
    # Backoff 1s, 2s, 4s (+ up to 1s jitter) between the four attempts.
    assert len(bus.waits) == 5 * (ATTEMPTS_PER_EVENT - 1)
    assert [int(w) for w in bus.waits[:3]] == [1, 2, 4]
    assert sorted(e["aggregate_id"] for e in _dead_letters(tmp_path)) == [
        f"test-{i}" for i in range(5)
    ]


@pytest.mark.asyncio
async def test_event_bus_continues_after_handler_failure(bus) -> None:
    """A handler that raises an error should not block
    subsequent handlers from receiving events."""
    received = []

    async def fast_handler(event: DomainEvent) -> None:
        received.append(("fast", event.aggregate_id))

    async def error_handler(event: DomainEvent) -> None:
        raise RuntimeError("handler error")

    bus.subscribe(EventType.PIPELINE_STARTED, error_handler)
    bus.subscribe(EventType.PIPELINE_STARTED, fast_handler)

    for i in range(3):
        evt = make_event(
            EventType.PIPELINE_STARTED,
            aggregate_id=f"bus-test-{i}",
            version=1,
        )
        await bus.publish(evt)

    fast_events = [r for r in received if r[0] == "fast"]
    assert len(fast_events) == 3, (
        f"Expected 3 events for fast_handler, got {len(fast_events)}"
    )

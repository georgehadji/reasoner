"""RUN-9: a failed event-store write must not advance the aggregate version.

`_persist_event` swallows a failed save (an event-store outage must not break
the run), but `RunStream.persist` incremented `event_version` regardless. The
stored versions then skipped a number, and `PipelineAggregate.apply` raises on
the gap, so that run could never be loaded again.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from reasoner.api.execution.sse_observer import RunStream
from reasoner.core.events.domain_events import EventType

pytestmark = pytest.mark.unit

_GET_STORE = "reasoner.infrastructure.persistence.event_store.get_event_store"


class _FlakyStore:
    """Fails the save of one event type, once; records what it did store."""

    def __init__(self, fail_on: EventType | None) -> None:
        self.fail_on = fail_on
        self.saved: list[tuple[EventType, int]] = []

    async def save_events(self, events) -> None:
        for event in events:
            if event.event_type == self.fail_on:
                self.fail_on = None  # fail once
                raise ConnectionError("event store down")
            self.saved.append((event.event_type, event.version))


async def _noop(_payload) -> None:
    return None


def _stream() -> RunStream:
    return RunStream("run-1", _noop, lambda _p: None)


async def _started(stream: RunStream) -> None:
    await stream.persist(
        EventType.PIPELINE_STARTED, problem="p", preset="x", method="m", options={}
    )


async def _failed(stream: RunStream) -> None:
    await stream.persist(
        EventType.PIPELINE_FAILED, error="e", phase_at_failure=0, phases_completed=0
    )


async def test_failed_save_leaves_no_version_gap() -> None:
    store = _FlakyStore(fail_on=EventType.PIPELINE_STARTED)
    stream = _stream()
    with patch(_GET_STORE, return_value=store):
        await _started(stream)
        await _failed(stream)

    # The first event is lost, not the sequence: the next one reuses version 1.
    assert store.saved == [(EventType.PIPELINE_FAILED, 1)]
    assert stream.event_version == 2


async def test_successful_saves_stay_contiguous() -> None:
    store = _FlakyStore(fail_on=None)
    stream = _stream()
    with patch(_GET_STORE, return_value=store):
        await _started(stream)
        await _failed(stream)

    assert [v for _, v in store.saved] == [1, 2]


async def test_a_direct_answer_closes_a_resumed_pipeline_only() -> None:
    """A resume that HyperGate answered directly stored nothing, so a pipeline
    left `running` stayed resumable. A fresh run has no aggregate to close."""
    store = _FlakyStore(fail_on=None)
    with patch(_GET_STORE, return_value=store):
        await _stream().answered()
        assert store.saved == []

        resumed = _stream()
        resumed.event_version = 4  # what continue_history sets after 3 stored events
        await resumed.answered()
    assert store.saved == [(EventType.PIPELINE_COMPLETED, 4)]


async def test_a_failed_direct_answer_closes_a_resumed_pipeline_only() -> None:
    """Method audit 4, D6: a failed direct answer on a resume left it `running`."""
    store = _FlakyStore(fail_on=None)
    with patch(_GET_STORE, return_value=store):
        await _stream().direct_failed("the direct answer failed")
        assert store.saved == []

        resumed = _stream()
        resumed.event_version = 4
        await resumed.direct_failed("the direct answer failed")
    assert store.saved == [(EventType.PIPELINE_FAILED, 4)]


class _TakenVersionStore:
    """Holds versions 1..head already; a save at a taken version conflicts."""

    def __init__(self, head: int, always_conflict: bool = False) -> None:
        self.head = head
        self.always_conflict = always_conflict
        self.saved: list[int] = []

    async def save_events(self, events) -> None:
        from reasoner.core.exceptions import EventVersionConflictError

        for event in events:
            if self.always_conflict or event.version <= self.head:
                raise EventVersionConflictError("taken")
            self.saved.append(event.version)
            self.head = event.version

    async def get_aggregate_state(self, _aggregate_id):
        return {"version": self.head}


async def test_a_taken_version_is_renumbered_after_the_stored_head() -> None:
    # Version 1 committed although its save timed out, so the stream still holds 1.
    store = _TakenVersionStore(head=1)
    stream = _stream()
    with patch(_GET_STORE, return_value=store):
        await _started(stream)
        await _failed(stream)

    assert store.saved == [2, 3]
    assert stream.event_version == 4


async def test_a_second_conflict_drops_the_event_without_breaking_the_run() -> None:
    store = _TakenVersionStore(head=0, always_conflict=True)
    stream = _stream()
    with patch(_GET_STORE, return_value=store):
        await _started(stream)

    assert store.saved == []
    assert stream.event_version == 1

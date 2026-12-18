"""EventBusReplayService: list, replay, the .replayed sidecar (audit 8 WS7-10).

The admin replay route re-publishes events that exhausted their retries. A bug
that re-publishes already replayed lines, or marks a failed publish as done,
was invisible: the only test covered listing.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from reasoner.application.event_bus import bus as bus_module
from reasoner.application.services.deadletter_replay_service import EventBusReplayService
from reasoner.core.events.domain_events import ALL_EVENT_TYPES

KNOWN = next(iter(ALL_EVENT_TYPES))


class _Bus:
    def __init__(self, fail_on: set[str] = frozenset()):
        self.published: list[str] = []
        self.fail_on = fail_on

    async def publish(self, event):
        if event.event_id in self.fail_on:
            raise RuntimeError("handler down")
        self.published.append(event.event_id)


@pytest.fixture
def bus(monkeypatch):
    fake = _Bus()
    monkeypatch.setattr(bus_module, "get_event_bus", lambda: fake)
    return fake


def _write(directory, entries, name="dead_letter_events-1.jsonl"):
    lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
    (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def _entry(event_id, event_type=KNOWN):
    return {"event_id": event_id, "event_type": event_type, "aggregate_id": "agg"}


async def test_list_filters_paginates_and_skips_malformed_lines(tmp_path):
    _write(tmp_path, [_entry("a"), "{not json", _entry("b", "other"), _entry("c"), ""])
    service = EventBusReplayService(dead_letter_dir=tmp_path)

    page = await service.list_events(limit=1, offset=1, event_type_filter=KNOWN)

    assert page["total"] == 2
    assert [e["event_id"] for e in page["events"]] == ["c"]


async def test_replay_publishes_once_and_records_the_sidecar(tmp_path, bus):
    _write(tmp_path, [_entry("a"), _entry("b")])
    service = EventBusReplayService(dead_letter_dir=tmp_path)

    first = await service.replay_events()
    second = await service.replay_events()

    assert first == {"replayed": 2, "failed": 0, "errors": []}
    assert second == {"replayed": 0, "failed": 0, "errors": []}
    assert bus.published == ["a", "b"]
    sidecar = (tmp_path / "dead_letter_events.replayed").read_text(encoding="utf-8")
    assert sidecar.split() == ["a", "b"]
    listed = await service.list_events()
    assert all(e["replayed"] for e in listed["events"])
    assert listed["replayed_count"] == 2


async def test_failed_publish_is_not_marked_and_is_retried(tmp_path, bus):
    bus.fail_on = {"a"}
    _write(tmp_path, [_entry("a"), _entry("b")])
    service = EventBusReplayService(dead_letter_dir=tmp_path)

    result = await service.replay_events()
    assert (result["replayed"], result["failed"]) == (1, 1)
    assert result["errors"] == ["a: handler down"]

    bus.fail_on = set()
    retry = await service.replay_events()
    assert retry["replayed"] == 1
    assert bus.published == ["b", "a"]


async def test_unknown_event_type_fails_without_publishing(tmp_path, bus):
    _write(tmp_path, [_entry("a", "no_such_event")])

    result = await EventBusReplayService(dead_letter_dir=tmp_path).replay_events()

    assert result == {"replayed": 0, "failed": 1, "errors": ["Unknown event type: no_such_event"]}
    assert bus.published == []
    assert not (tmp_path / "dead_letter_events.replayed").exists()


async def test_replay_honours_ids_and_max_count(tmp_path, bus):
    _write(tmp_path, [_entry(i) for i in "abcd"])
    service = EventBusReplayService(dead_letter_dir=tmp_path)

    assert (await service.replay_events(event_ids=["c"]))["replayed"] == 1
    assert (await service.replay_events(max_count=2))["replayed"] == 2
    assert bus.published == ["c", "a", "b"]


async def test_concurrent_marks_keep_every_sidecar_line_whole(tmp_path):
    service = EventBusReplayService(dead_letter_dir=tmp_path)
    ids = [f"event-{n:03d}" for n in range(200)]

    await asyncio.gather(*(service._mark_replayed(i) for i in ids))

    lines = (tmp_path / "dead_letter_events.replayed").read_text(encoding="utf-8").splitlines()
    assert sorted(lines) == ids


async def test_unreplayable_entries_do_not_block_the_batch(tmp_path, bus):
    """Application audit F11: unknown-type entries counted toward max_count and
    were never marked, so a batch of them hid every event behind it for ever."""
    _write(tmp_path, [_entry(f"p{i}", "no_such_event") for i in range(3)] + [_entry("good")])

    result = await EventBusReplayService(dead_letter_dir=tmp_path).replay_events(max_count=3)

    assert bus.published == ["good"]
    assert result["replayed"] == 1 and result["failed"] == 3


async def test_overlapping_replays_publish_each_event_once(tmp_path, bus):
    """Application audit F11: each admin request builds its own service, so the
    instance lock did not serialise two replays."""
    import asyncio

    _write(tmp_path, [_entry(i) for i in "abc"])

    await asyncio.gather(
        EventBusReplayService(dead_letter_dir=tmp_path).replay_events(),
        EventBusReplayService(dead_letter_dir=tmp_path).replay_events(),
    )

    assert sorted(bus.published) == ["a", "b", "c"]


async def test_failed_publishes_still_use_up_the_batch(tmp_path, bus):
    """With the bus down, max_count still bounds the publish attempts (PR 379 review)."""
    bus.fail_on = {"a", "b", "c"}
    _write(tmp_path, [_entry(i) for i in "abc"])

    result = await EventBusReplayService(dead_letter_dir=tmp_path).replay_events(max_count=2)

    assert (result["replayed"], result["failed"]) == (0, 2)


async def test_a_cancelled_wait_does_not_keep_the_replay_lock(tmp_path, bus):
    """A request cancelled while waiting for the lock must not hold it for good."""
    import asyncio

    from reasoner.utils.atomic_file import locked

    _write(tmp_path, [_entry("a")])
    service = EventBusReplayService(dead_letter_dir=tmp_path)
    holder = locked(service._replayed_sidecar)
    holder.__enter__()
    waiting = asyncio.create_task(service.replay_events())
    await asyncio.sleep(0.2)
    waiting.cancel()
    holder.__exit__(None, None, None)
    with pytest.raises(asyncio.CancelledError):
        await waiting

    result = await asyncio.wait_for(service.replay_events(), 15)

    assert result["replayed"] == 1

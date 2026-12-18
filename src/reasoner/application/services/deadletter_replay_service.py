"""
EventBusReplayService — Replay dead-letter events through the EventBus.

Admin-scoped operations: inspect and replay events that exhausted all retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from reasoner.utils.atomic_file import locked

logger = logging.getLogger(__name__)


class EventBusReplayService:
    """Inspect and replay dead-letter events.

    Reads every worker's dead-letter JSONL file and its rotated archives,
    re-publishes events through the bus, and records successfully replayed ids
    in a .replayed sidecar for at-least-once idempotency.
    """

    def __init__(self, dead_letter_dir: Path | None = None):
        if dead_letter_dir is None:
            from reasoner.application.event_bus.bus import dead_letter_dir as _configured

            dead_letter_dir = _configured()
        self._dir = dead_letter_dir
        self._replayed_sidecar = dead_letter_dir / "dead_letter_events.replayed"
        self._write_lock = asyncio.Lock()

    def _read_lines(self) -> list[str]:
        # One file per worker, plus rotated archives (audit 8 WS5-10). Blocking.
        files = sorted(self._dir.glob("dead_letter_events*.jsonl"))
        return [line for f in files for line in f.read_text(encoding="utf-8").splitlines()]

    async def list_events(
        self,
        limit: int = 100,
        offset: int = 0,
        event_type_filter: str | None = None,
    ) -> dict:
        """List dead-letter events with pagination.

        Returns:
            dict with "events" (list of dicts), "total" (int), and "replayed_count" (int).
        """
        events = []
        replayed_ids = await self._load_replayed_ids()

        try:
            lines = await asyncio.to_thread(self._read_lines)
        except Exception as exc:
            logger.error("Failed to read dead-letter file: %s", exc)
            return {"events": [], "total": 0, "replayed_count": len(replayed_ids)}

        total = 0
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Apply optional filter
            if event_type_filter and entry.get("event_type") != event_type_filter:
                continue

            # Track replayed status
            entry["replayed"] = entry.get("event_id") in replayed_ids

            total += 1
            if total > offset and len(events) < limit:
                events.append(entry)

        return {
            "events": events,
            "total": total,
            "replayed_count": len(replayed_ids),
        }

    async def replay_events(
        self,
        event_ids: list[str] | None = None,
        max_count: int = 50,
    ) -> dict:
        """Replay dead-letter events, one replay at a time across every worker.

        Each admin request builds its own service and gunicorn runs several
        workers, so only a file lock beside the sidecar stops two overlapping
        replays from both publishing every event.
        """
        lock = locked(self._replayed_sidecar)
        acquire = asyncio.ensure_future(asyncio.to_thread(lock.__enter__))
        try:
            await asyncio.shield(acquire)
        except asyncio.CancelledError:
            # The thread still takes the lock; release it then, or it is held for good.
            acquire.add_done_callback(
                lambda f: f.exception() is None and lock.__exit__(None, None, None)
            )
            raise
        try:
            return await self._replay(event_ids, max_count)
        finally:
            lock.__exit__(None, None, None)

    async def _replay(
        self,
        event_ids: list[str] | None,
        max_count: int,
    ) -> dict:
        """Replay dead-letter events through the EventBus.

        Args:
            event_ids: Specific event IDs to replay (None = replay all unreplayed).
            max_count: Maximum events to replay in one batch.

        Returns:
            dict with "replayed" (int), "failed" (int), "errors" (list).
        """
        from reasoner.application.event_bus.bus import get_event_bus
        from reasoner.core.events.domain_events import ALL_EVENT_TYPES, DomainEvent

        bus = get_event_bus()
        replayed_ids = await self._load_replayed_ids()

        try:
            lines = await asyncio.to_thread(self._read_lines)
        except Exception as exc:
            return {"replayed": 0, "failed": 0, "errors": [str(exc)]}

        results = {"replayed": 0, "failed": 0, "errors": []}
        # Publish attempts, made or failed: an unknown type is never marked, so
        # counting it let a batch-sized run of them block every event behind it,
        # while a failed publish must count or a down bus makes the batch unbounded.
        attempts = 0

        for line in lines:
            if not line.strip():
                continue
            if max_count is not None and attempts >= max_count:
                break

            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            event_id = entry.get("event_id")
            # Skip already replayed
            if event_id in replayed_ids:
                continue
            # Skip if not in the requested list
            if event_ids is not None and event_id not in event_ids:
                continue

            try:
                # Reconstruct a DomainEvent from the dead-letter entry
                event_type_str = entry.get("event_type", "")
                event_type = ALL_EVENT_TYPES.get(event_type_str)
                if event_type is None:
                    results["failed"] += 1
                    results["errors"].append(f"Unknown event type: {event_type_str}")
                    continue

                event = DomainEvent(
                    event_id=event_id or "",
                    event_type=event_type,
                    timestamp=entry.get("timestamp", 0.0),
                    aggregate_id=entry.get("aggregate_id", ""),
                    version=0,
                    metadata={},
                )
                attempts += 1
                await bus.publish(event)
                results["replayed"] += 1

                # Mark as replayed in sidecar
                await self._mark_replayed(event_id)
                if event_id:
                    replayed_ids.add(event_id)  # keep in-memory set current for batch

            except Exception as exc:
                results["failed"] += 1
                results["errors"].append(f"{event_id}: {exc}")

        return results

    async def _load_replayed_ids(self) -> set[str]:
        """Load the set of already-replayed event IDs from the sidecar."""
        if not self._replayed_sidecar.exists():
            return set()
        try:
            content = self._replayed_sidecar.read_text(encoding="utf-8").strip()
            return set(line.strip() for line in content.split("\n") if line.strip())
        except Exception:
            return set()

    async def _mark_replayed(self, event_id: str | None) -> None:
        """Append an event ID to the replayed sidecar."""
        if not event_id:
            return
        try:
            async with self._write_lock:
                await asyncio.to_thread(
                    self._append_to_sidecar, self._replayed_sidecar, event_id
                )
        except Exception as exc:
            logger.warning("Failed to mark event %s as replayed: %s", event_id, exc)

    @staticmethod
    def _append_to_sidecar(path: Path, event_id: str) -> None:
        """Append an event ID to the sidecar file (runs in a thread)."""
        with open(path, "a", encoding="utf-8") as f:
            f.write(event_id + "\n")
            f.flush()

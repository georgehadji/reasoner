"""
Per-run cancellation state management for the Reasoner API.

Encapsulates the _run_cancel_events dict and _active_runs set,
using an asyncio.Lock for async-context safety.

.. note::
    RunStateStore is an in-process singleton. For horizontal scaling
    (multi-worker/multi-process), replace with a Redis-backed store
    or external pub/sub system.
"""

from __future__ import annotations

import asyncio
import time as _time

from reasoner.core.constants_limits import PIPELINE_ABSOLUTE_TIMEOUT_SECONDS

CLAIM_DONE = "done"
# Holder token for callers that do not pass one (tests, single-holder use). Not a secret.
_ANONYMOUS_HOLDER = "1"


class RunStateStore:
    """
    Thread-safe / asyncio-safe store for per-run cancellation state.

    Encapsulates the cancel-event dict and active-run set,
    using an asyncio.Lock for async-context safety.
    """

    # Above the run cap + settle so a run in postflight keeps its cancel event.
    _MAX_STALE_SECONDS: float = PIPELINE_ABSOLUTE_TIMEOUT_SECONDS + 300.0
    _MAX_ENTRIES: int = 1000

    def __init__(self) -> None:
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._active_runs: set[str] = set()
        self._run_owners: dict[str, str | None] = {}
        self._claim_tokens: dict[str, str] = {}
        self._created_at: dict[str, float] = {}
        # In-flight run slots: member -> monotonic expiry, process-wide and per owner.
        self._worker_slots: dict[str, float] = {}
        self._owner_slots: dict[str, dict[str, float]] = {}
        self._lock = asyncio.Lock()

    def try_register(
        self,
        client_run_id: str,
        ttl: int = int(PIPELINE_ABSOLUTE_TIMEOUT_SECONDS) + 300,
        token: str = _ANONYMOUS_HOLDER,
    ) -> bool:
        """Check-and-register for idempotency (C2). Non-atomic under concurrency."""
        if client_run_id in self._active_runs:
            return False  # already registered
        self._active_runs.add(client_run_id)
        self._claim_tokens[client_run_id] = token
        self._created_at[client_run_id] = _time.monotonic()
        return True  # newly created

    def release(self, client_run_id: str, token: str) -> None:
        """Drop an idempotency claim so the same id can be retried; only its holder's token does."""
        if self._claim_tokens.get(client_run_id) != token:
            return
        self._claim_tokens.pop(client_run_id, None)
        self._active_runs.discard(client_run_id)
        self._created_at.pop(client_run_id, None)

    def reserve_worker_slot(self, member: str, limit: int, ttl: float) -> bool:
        """Count one in-flight run in this process, or refuse at ``limit``.

        Process-local by design: it bounds this worker's memory, whoever owns the run.
        """
        now = _time.monotonic()
        self._worker_slots = {m: exp for m, exp in self._worker_slots.items() if exp > now}
        if member in self._worker_slots:
            return True
        if limit > 0 and len(self._worker_slots) >= limit:
            return False
        self._worker_slots[member] = now + ttl
        return True

    def acquire_owner_slot(self, owner: str, member: str, limit: int, ttl: float) -> bool:
        """The in-memory twin of the Redis per-owner slot set, for when Redis is down."""
        now = _time.monotonic()
        held = {m: exp for m, exp in self._owner_slots.get(owner, {}).items() if exp > now}
        if member not in held and len(held) >= limit:
            self._owner_slots[owner] = held
            return False
        held[member] = now + ttl
        self._owner_slots[owner] = held
        return True

    def count_owner_slots(self, owner: str) -> int:
        """Unexpired in-flight runs ``owner`` holds in this process."""
        now = _time.monotonic()
        return sum(1 for exp in self._owner_slots.get(owner, {}).values() if exp > now)

    def release_slot(self, owner: str, member: str) -> None:
        """Give back both counts of one run. Safe to call twice."""
        self._worker_slots.pop(member, None)
        held = self._owner_slots.get(owner)
        if held is not None:
            held.pop(member, None)
            if not held:
                del self._owner_slots[owner]

    def complete(self, client_run_id: str, token: str) -> None:
        """Mark the holder's claim finished (the Redis twin is SET KEEPTTL)."""
        if self._claim_tokens.get(client_run_id) == token:
            self._claim_tokens[client_run_id] = CLAIM_DONE

    def claim_finished(self, client_run_id: str) -> bool:
        return self._claim_tokens.get(client_run_id) == CLAIM_DONE

    async def add(self, run_id: str, user_id: str | None = None) -> asyncio.Event:
        """Register a new run and return its cancel event."""
        async with self._lock:
            self._evict_stale_locked()
            event = asyncio.Event()
            self._cancel_events[run_id] = event
            self._active_runs.add(run_id)
            self._run_owners[run_id] = user_id
            self._created_at[run_id] = _time.monotonic()
            return event

    def _evict_stale_locked(self) -> None:
        """Evict entries older than MAX_STALE_SECONDS or beyond MAX_ENTRIES."""
        now = _time.monotonic()
        stale = [rid for rid, t in self._created_at.items() if now - t > self._MAX_STALE_SECONDS]
        for rid in stale:
            self._cancel_events.pop(rid, None)
            self._active_runs.discard(rid)
            self._run_owners.pop(rid, None)
            self._claim_tokens.pop(rid, None)
            self._created_at.pop(rid, None)
        if len(self._cancel_events) > self._MAX_ENTRIES:
            over = len(self._cancel_events) - self._MAX_ENTRIES
            for rid in sorted(self._created_at, key=self._created_at.get)[:over]:
                self._cancel_events.pop(rid, None)
                self._active_runs.discard(rid)
                self._run_owners.pop(rid, None)
                self._created_at.pop(rid, None)

    async def remove(self, run_id: str) -> None:
        """Clean up a run's state. Safe to call multiple times."""
        async with self._lock:
            self._active_runs.discard(run_id)
            self._cancel_events.pop(run_id, None)
            self._run_owners.pop(run_id, None)

    async def get_cancel_event(self, run_id: str) -> asyncio.Event | None:
        """Get the cancel event for a run, or None if not found."""
        async with self._lock:
            return self._cancel_events.get(run_id)

    async def request_cancel(self, run_id: str) -> bool:
        """
        Signal cancellation for a run.
        Returns True if the run was found and cancelled, False otherwise.
        """
        async with self._lock:
            event = self._cancel_events.get(run_id)
            if event is not None:
                event.set()
                return True
            return False

    async def request_cancel_all(self) -> list[str]:
        """
        Signal cancellation for all active runs.
        Returns the list of run_ids that were cancelled.
        """
        async with self._lock:
            targets = list(self._active_runs)
            for rid in targets:
                event = self._cancel_events.get(rid)
                if event is not None:
                    event.set()
            return targets

    def is_active(self, run_id: str) -> bool:
        """Check if a run is currently active (non-locking, best-effort)."""
        return run_id in self._active_runs

    def get_owner(self, run_id: str) -> str | None:
        """Return the user_id that owns a run, or None if anonymous/not found."""
        return self._run_owners.get(run_id)

    @property
    def active_runs(self) -> set[str]:
        """Return a snapshot of active run IDs."""
        return set(self._active_runs)

    async def reset(self) -> None:
        """Clear all state (for test isolation)."""
        async with self._lock:
            for event in self._cancel_events.values():
                event.set()
            self._cancel_events.clear()
            self._active_runs.clear()
            self._run_owners.clear()
            self._claim_tokens.clear()
            self._worker_slots.clear()
            self._owner_slots.clear()


# Module-level singleton — shared across the API layer.
# For horizontal scaling, replace this with a Redis-backed store.
_run_store = RunStateStore()

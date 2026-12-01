"""
Application Layer - Event Bus

The event bus distributes domain events to subscribers.
This enables:
- Decoupled communication between components
- Async processing
- Multiple side effects from single events
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path

from reasoner.core.events.domain_events import (
    DomainEvent,
    PipelineEventType,
    _AllEventType,
)
from reasoner.core.settings import settings
from reasoner.infrastructure.observability.langfuse_subscriber import (
    get_langfuse_subscriber,  # New import
)

logger = logging.getLogger(__name__)

_DEAD_LETTER_MAX_BYTES = 100 * 1024 * 1024  # 100 MB cap before rotation
# The directory is created in EventBus.start(), not at import, so a read-only
# filesystem does not fail the import.


def dead_letter_dir() -> Path:
    """Where the logs of events that exhausted their retries live: ``DEAD_LETTER_DIR``
    (compose puts it on the history volume; the package directory is replaced on every
    redeploy, audit 8 WS5-10), else the package's ``logs/`` for local development."""
    if settings.DEAD_LETTER_DIR:
        return Path(settings.DEAD_LETTER_DIR)
    return Path(__file__).parent.parent.parent / "logs"


def _dead_letter_path() -> Path:
    # One file per worker: a rename by one worker must not move the file another appends to.
    return dead_letter_dir() / f"dead_letter_events-{os.getpid()}.jsonl"


async def _rotate_dead_letter_if_needed() -> None:
    """Rotate the dead-letter JSONL if it exceeds the size cap."""
    path = _dead_letter_path()
    try:
        if path.exists() and path.stat().st_size > _DEAD_LETTER_MAX_BYTES:
            archive_path = path.with_name(f"{path.stem}-{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
            path.rename(archive_path)
            logger.info(
                "Rotated dead-letter log: %s -> %s (size exceeded %dMB)",
                path.name, archive_path.name, _DEAD_LETTER_MAX_BYTES // (1024 * 1024),
            )
    except Exception as exc:
        logger.warning("Dead-letter rotation failed: %s", exc)


# Type alias for event handlers
EventHandler = Callable[[DomainEvent], Awaitable[None]]


def _take_all(queue: asyncio.Queue) -> list:
    """Empty a queue without waiting, marking each item done."""
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
        queue.task_done()
    return items


class EventBus:
    """
    In-memory event bus for domain events.
    
    Supports:
    - Synchronous and async handlers
    - Event type filtering
    - Wildcard subscriptions
    - Error isolation (one handler failure doesn't affect others)
    """

    def __init__(self, max_queue_size: int = 1000):
        self._handlers: dict[_AllEventType, list[EventHandler]] = defaultdict(list)
        self._global_handlers: list[EventHandler] = []
        self._error_handlers: list[Callable[[DomainEvent, Exception], Awaitable[None]]] = []
        self._running = False
        self._max_queue_size: int = max_queue_size
        self._task_queue: asyncio.Queue[tuple[DomainEvent, EventHandler]] | None = None
        self._semaphore = asyncio.Semaphore(200)  # Max 200 concurrent handler executions
        self._dropped_event_count: int = 0
        self._dead_letter_enabled: bool = True
        # One lane (queue + task) per subscriber. The single consumer used to
        # run each handler, retries and backoff included, before taking the
        # next event, so one failing subscriber stalled every other one for
        # up to ~15s per event. A lane keeps each handler's events in order
        # while isolating its failures.
        self._lanes: dict[EventHandler, tuple[asyncio.Queue[DomainEvent], asyncio.Task]] = {}

    def subscribe(
        self,
        event_type: _AllEventType,
        handler: EventHandler,
    ) -> None:
        """
        Subscribe to a specific event type.
        
        Args:
            event_type: Type of event to subscribe to
            handler: Async function to call when event occurs
        """
        self._handlers[event_type].append(handler)
        logger.debug(f"Subscribed handler to {event_type.value}")

    def subscribe_all(
        self,
        handler: EventHandler,
    ) -> None:
        """
        Subscribe to all events.
        
        Args:
            handler: Async function to call for every event
        """
        self._global_handlers.append(handler)
        logger.debug("Subscribed global handler")

    def on_error(
        self,
        handler: Callable[[DomainEvent, Exception], Awaitable[None]],
    ) -> None:
        """
        Register error handler for handler failures.
        
        Args:
            handler: Async function called when a handler fails
        """
        self._error_handlers.append(handler)

    async def start(self) -> None:
        """Start the background queue consumer."""
        if self._running:
            return
        try:
            dead_letter_dir().mkdir(parents=True, exist_ok=True)
            self._dead_letter_enabled = True
        except PermissionError:
            logger.warning(
                "Cannot create dead-letter log directory %s — dead-letter logging disabled.",
                dead_letter_dir(),
            )
            self._dead_letter_enabled = False
        self._task_queue = asyncio.Queue(maxsize=self._max_queue_size)
        self._running = True
        self._worker_task = asyncio.create_task(self._queue_worker())
        self._worker_task.add_done_callback(self._on_worker_exit)

    def _on_worker_exit(self, task: asyncio.Task) -> None:
        """Handle unexpected worker exit."""
        self._running = False
        try:
            task.result()
        except asyncio.CancelledError:
            logger.info("Event bus worker task cancelled.")
        except Exception as exc:
            logger.critical("Event bus worker task crashed: %s", exc, exc_info=True)

    async def stop(self) -> None:
        """Drain, then stop the consumer and every subscriber lane.

        Drains while still running: clearing ``_running`` first made the
        consumer exit its loop, so ``drain()`` waited on a queue nobody read
        and every queued event was dropped.
        """
        if not self._running:
            return
        await self.drain(timeout=5.0)
        self._running = False
        tasks = [t for _, t in self._lanes.values()]
        if hasattr(self, "_worker_task"):
            tasks.append(self._worker_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._lanes.clear()

    async def drain(self, timeout: float = 5.0) -> None:
        """Process all queued events before shutdown.

        Waits up to ``timeout`` seconds for the queue and every lane to empty.
        Events still queued then are written to the dead-letter log.
        """
        if self._task_queue is None:
            return

        async def _all_done() -> None:
            await self._task_queue.join()
            for queue, _ in list(self._lanes.values()):
                await queue.join()

        try:
            await asyncio.wait_for(_all_done(), timeout=timeout)
        except TimeoutError:
            left = [item[0] for item in _take_all(self._task_queue)]
            for queue, _ in self._lanes.values():
                left += _take_all(queue)
            logger.warning(
                "EventBus drain timed out after %.1fs with %d events remaining; "
                "dead-lettered.", timeout, len(left),
            )
            self._dropped_event_count += len(left)
            for event in left:
                await self._log_to_dead_letter(event, "Not processed before shutdown")

    def _lane(self, handler: EventHandler) -> asyncio.Queue[DomainEvent]:
        if handler not in self._lanes:
            queue: asyncio.Queue[DomainEvent] = asyncio.Queue(maxsize=self._max_queue_size)
            self._lanes[handler] = (queue, asyncio.create_task(self._lane_worker(handler, queue)))
        return self._lanes[handler][0]

    async def _lane_worker(self, handler: EventHandler, queue: asyncio.Queue[DomainEvent]) -> None:
        while True:
            event = await queue.get()
            try:
                await self._safe_execute(handler, event)
            finally:
                queue.task_done()

    async def _queue_worker(self) -> None:
        """Hand each queued (event, handler) to that handler's lane, without waiting."""
        while self._running:
            try:
                event, handler = await self._task_queue.get()
                try:
                    self._lane(handler).put_nowait(event)
                except asyncio.QueueFull:
                    # This subscriber is the slow one; the others keep flowing.
                    self._dropped_event_count += 1
                    await self._log_to_dead_letter(event, "Subscriber lane full")
                finally:
                    self._task_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Queue worker error: %s", exc)

    async def publish(self, event: DomainEvent) -> None:
        """
        Publish an event to all subscribers.

        Handlers are called concurrently with bounded concurrency.
        Errors in one handler don't affect others.

        Args:
            event: Domain event to publish
        """
        # Snapshot handler lists to avoid racing with concurrent subscribe() calls
        handlers = list(self._handlers.get(event.event_type, [])) + list(self._global_handlers)

        if not handlers:
            logger.debug("No handlers for %s", event.event_type.value)
            return

        # If queue mode is active, enqueue events with backpressure
        if self._running and self._task_queue is not None:
            for handler in handlers:
                try:
                    if event.is_critical:
                        await self._task_queue.put((event, handler)) # Apply backpressure for critical events
                    else:
                        self._task_queue.put_nowait((event, handler)) # Drop non-critical if queue is full
                except asyncio.QueueFull:
                    self._dropped_event_count += 1
                    logger.warning(
                        "Event bus queue full; %s event %s dropped (total_dropped=%d).",
                        "Critical" if event.is_critical else "Non-critical",
                        event.event_id,
                        self._dropped_event_count,
                    )
                    asyncio.create_task(self._log_to_dead_letter(event, "Queue full"))
            return

        # Execute all handlers concurrently with bounded concurrency
        async def _bounded(handler: EventHandler) -> None:
            async with self._semaphore:
                await self._safe_execute(handler, event)

        tasks = [asyncio.create_task(_bounded(h)) for h in handlers]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _safe_execute(
        self,
        handler: EventHandler,
        event: DomainEvent,
    ) -> None:
        """Execute handler with error isolation and retry."""
        max_retries = 3
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                await handler(event)
                return
            except Exception as exc:
                last_exc = exc
                if attempt < max_retries:
                    wait = min(2 ** attempt, 8) + random.uniform(0, 1.0)  # cap at 8s + jitter
                    logger.warning(
                        "Handler error for %s (attempt %d/%d), retrying in %.1fs: %s",
                        event.event_type.value, attempt + 1, max_retries + 1, wait, exc,
                    )
                    await asyncio.sleep(wait)
                else:
                    logger.error(
                        "Handler error for %s exhausted all retries: %s",
                        event.event_type.value, exc,
                        exc_info=True,
                    )

        # Notify error handlers
        # Notify error handlers
        for error_handler in self._error_handlers:
            try:
                await error_handler(event, last_exc)
            except Exception as inner_exc:
                logger.error("Error handler failed: %s", inner_exc)

        # Dead-letter log
        await self._log_to_dead_letter(event, str(last_exc))

    async def _log_to_dead_letter(self, event: DomainEvent, error_message: str, handler_name: str = "") -> None:
        """Log event to dead-letter file."""
        if not getattr(self, '_dead_letter_enabled', True):
            return
        try:
            entry = {
                "event_type": event.event_type.value,
                "aggregate_id": event.aggregate_id,
                "event_id": event.event_id,
                "error": error_message,
                "handler": handler_name,
                "timestamp": time.time(),
                "is_critical": event.is_critical,
            }
            # Increment dead-letter counter
            try:
                from reasoner.metrics import DEAD_LETTER_EVENTS
                DEAD_LETTER_EVENTS.labels(event_type=event.event_type.value).inc()
            except Exception:
                pass
            # Rotate if needed (async check before blocking write)
            await _rotate_dead_letter_if_needed()
            # Use asyncio.to_thread for blocking file I/O
            def _write_dead_letter():
                with _dead_letter_path().open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, default=str) + "\n")
            await asyncio.to_thread(_write_dead_letter)
        except Exception as dl_exc:
            logger.error("Failed to write dead-letter entry: %s", dl_exc)

    def stats(self) -> dict[str, int | bool]:
        """Return observable metrics for the event bus."""
        return {
            "dropped_event_count": self._dropped_event_count,
            "queue_size": self._task_queue.qsize() if self._task_queue else 0,
            "total_subscribers": self.total_subscribers,
            "running": self._running,
        }

    def clear(self) -> None:
        """Clear all subscriptions."""
        self._handlers.clear()
        self._global_handlers.clear()
        self._error_handlers.clear()

    @property
    def dropped_event_count(self) -> int:
        """Total events dropped since startup due to full queue."""
        return self._dropped_event_count

    def get_subscriber_count(self, event_type: _AllEventType) -> int:
        """Get number of subscribers for an event type."""
        return len(self._handlers.get(event_type, []))

    @property
    def total_subscribers(self) -> int:
        """Get total number of subscribers."""
        return (
            sum(len(handlers) for handlers in self._handlers.values()) +
            len(self._global_handlers)
        )


# ─────────────────────────────────────────────────────────────────────
# GLOBAL EVENT BUS INSTANCE
# ─────────────────────────────────────────────────────────────────────

_event_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    """Get or create the global event bus instance."""
    global _event_bus
    if _event_bus is None:
        _event_bus = EventBus()
    return _event_bus


def reset_event_bus() -> None:
    """Reset the global event bus (for testing)."""
    global _event_bus
    _event_bus = None


# ─────────────────────────────────────────────────────────────────────
# EVENT HANDLER DECORATORS
# ─────────────────────────────────────────────────────────────────────

def handle_event(event_type: _AllEventType) -> Callable[[EventHandler], EventHandler]:
    """
    Decorator to register an event handler.
    
    Usage:
        @handle_event(EventType.PHASE_COMPLETED)
        async def on_phase_completed(event: DomainEvent):
            ...
    """
    def decorator(handler: EventHandler) -> EventHandler:
        bus = get_event_bus()
        bus.subscribe(event_type, handler)
        return handler

    return decorator


def handle_all_events() -> Callable[[EventHandler], EventHandler]:
    """
    Decorator to subscribe to all events.
    
    Usage:
        @handle_all_events()
        async def on_any_event(event: DomainEvent):
            ...
    """
    def decorator(handler: EventHandler) -> EventHandler:
        bus = get_event_bus()
        bus.subscribe_all(handler)
        return handler

    return decorator


# ─────────────────────────────────────────────────────────────────────
# EXAMPLE SUBSCRIBERS
# ─────────────────────────────────────────────────────────────────────

async def log_all_events(event: DomainEvent) -> None:
    """Log all events for debugging."""
    logger.debug(
        f"Event: {event.event_type.value} "
        f"(aggregate: {event.aggregate_id}, version: {event.version})"
    )


async def track_pipeline_metrics(event: DomainEvent) -> None:
    """Track metrics for pipeline events."""
    from reasoner.core.events.domain_events import (
        PhaseCompleted,
        PipelineCompleted,
        PipelineFailed,
    )

    if isinstance(event, PipelineCompleted):
        token_info = event.total_tokens
        if isinstance(token_info, dict):
            token_str = f"{token_info.get('total', 0)} tokens"
        else:
            token_str = f"{token_info} tokens"
        logger.info(
            f"Pipeline completed: {event.total_duration_seconds:.2f}s, "
            f"{token_str}"
        )
    elif isinstance(event, PipelineFailed):
        logger.warning(f"Pipeline failed: {event.error}")
    elif isinstance(event, PhaseCompleted):
        logger.debug(
            f"Phase {event.phase_name} completed: "
            f"{event.duration_seconds:.2f}s"
        )


_UNPERSISTED_TEXT_FIELDS = ("system_prompt", "user_prompt", "raw_response")


async def persist_all_events(event: DomainEvent) -> None:
    """Persist all events to the EventStore for audit trail and replay.

    The EventBus already runs handlers in a dedicated worker task with
    queue-based backpressure, so we call EventStore.save_events directly.
    """
    try:
        import dataclasses

        from reasoner.infrastructure.persistence.event_store import get_event_store
        store = get_event_store()
        # Stored at version 0: kept for audit, outside replay (get_events reads
        # version > 0). Publishers stamp version=1 on everything, and these
        # landed in the run's stream beside RunStream's own 1..n, so
        # PipelineAggregate raised "version 1 doesn't match expected version 2"
        # and status and resume broke for every streamed run. The aggregate's
        # stream has one writer (docs/plans/audit-remediation-2026-10-20.md PER-2).
        # Prompt and response bodies are not persisted. Every LLM call of every
        # tenant appended them, often under aggregate "unknown", which erasure
        # never reaches. Model, tokens and cost stay; live subscribers (tracing)
        # still get the full event (PER-3).
        stripped = {f: "" for f in _UNPERSISTED_TEXT_FIELDS if hasattr(event, f)}
        await store.save_events([dataclasses.replace(event, version=0, **stripped)])
    except Exception as exc:
        logger.warning("EventStore persistence failed for %s: %s", event.event_type.value, exc)


async def init_default_subscribers(bus: EventBus | None = None) -> None:
    """
    Register default subscribers.

    Call this once on application startup, not at module import.
    Tests should call reset_event_bus() in teardown to clean up.
    """
    if bus is None:
        bus = get_event_bus()
    bus.subscribe_all(log_all_events)
    bus.subscribe_all(track_pipeline_metrics)
    bus.subscribe_all(persist_all_events)

    # Initialize and register Langfuse subscriber if enabled
    # Check if Langfuse keys are set in environment variables
    # Optional: a subscriber that cannot start is logged and skipped, never fatal to the lifespan.
    if settings.LANGFUSE_PUBLIC_KEY and settings.LANGFUSE_SECRET_KEY:
        try:
            langfuse_subscriber = await get_langfuse_subscriber()
            if langfuse_subscriber.is_enabled:
                bus.subscribe(PipelineEventType.LLM_GENERATION_COMPLETED, langfuse_subscriber.handle_llm_generation_completed)
                bus.subscribe(PipelineEventType.PIPELINE_STARTED, langfuse_subscriber.handle_pipeline_started)
                bus.subscribe(PipelineEventType.PIPELINE_COMPLETED, langfuse_subscriber.handle_pipeline_completed)
                bus.subscribe(PipelineEventType.PIPELINE_FAILED, langfuse_subscriber.handle_pipeline_failed)
                logger.info("Langfuse subscriber registered with EventBus.")
        except Exception as exc:
            logger.warning("Langfuse subscriber skipped: %s", exc)

    # ── Transactional Email Notifications (P2.14) ──
    _register_notification_subscriber(bus)


def _register_notification_subscriber(bus: EventBus) -> None:
    """Register the email notification subscriber for critical events."""
    from reasoner.core.settings import settings as _s
    if not _s.NOTIFICATION_EMAIL:
        logger.info("NOTIFICATION_EMAIL not configured — skipping email notification subscriber")
        return

    adapter = None
    if _s.RESEND_API_KEY:
        try:
            from reasoner.infrastructure.email.resend_adapter import ResendEmailAdapter
            adapter = ResendEmailAdapter()
        except Exception as exc:
            logger.warning("Failed to initialize Resend adapter: %s", exc)

    try:
        from reasoner.application.services.notification_subscriber import NotificationSubscriber
        subscriber = NotificationSubscriber(email_adapter=adapter)
        from reasoner.core.events.domain_events import PipelineEventType, SaaSEventType
        # Subscribe to critical SaaS events
        bus.subscribe(SaaSEventType.WEBHOOK_PROCESSING_FAILED, subscriber.handle_critical_event)
        bus.subscribe(SaaSEventType.SPEND_CAP_EXCEEDED, subscriber.handle_critical_event)
        bus.subscribe(SaaSEventType.PAYMENT_FAILED, subscriber.handle_critical_event)
        bus.subscribe(SaaSEventType.PAYMENT_SUCCEEDED, subscriber.handle_critical_event)
        bus.subscribe(SaaSEventType.SUBSCRIPTION_CANCELLED, subscriber.handle_critical_event)
        bus.subscribe(PipelineEventType.PIPELINE_FAILED, subscriber.handle_critical_event)
        logger.info(
            "Notification subscriber registered%s.",
            "" if adapter else " (no email adapter — events will be logged only)",
        )
    except Exception as exc:
        logger.warning("Failed to register notification subscriber: %s", exc)

"""Composition root for event-bus subscribers (audit 8 WS1-10).

The event bus imported the event store, the Langfuse subscriber and the Resend
adapter so it could register them: three ``application -> infrastructure``
edges. The bus now only distributes events; this module, which every entry
point calls (API lifespan, ``main.py``, ``headless.py``), wires the adapters
to it. It sits outside the layers, like ``main`` and ``headless``, because it
needs both the application services and the infrastructure adapters.
"""

from __future__ import annotations

import logging

from reasoner.application.event_bus.bus import (
    EventBus,
    get_event_bus,
    log_all_events,
    track_pipeline_metrics,
)
from reasoner.core.degrade import degraded
from reasoner.core.events.domain_events import PipelineEventType, SaaSEventType
from reasoner.core.settings import settings
from reasoner.infrastructure.persistence.event_store import persist_all_events

logger = logging.getLogger(__name__)

# One per process, so subscribing it again (headless.ask() wires the defaults
# on every run) finds the same bound method and adds nothing.
_notification_subscriber = None


async def init_default_subscribers(bus: EventBus | None = None) -> None:
    """Register the default subscribers. Call once at startup, never at import.

    Tests should call reset_event_bus() in teardown to clean up.
    """
    if bus is None:
        bus = get_event_bus()
    bus.subscribe_all(log_all_events)
    bus.subscribe_all(track_pipeline_metrics)
    bus.subscribe_all(persist_all_events)

    # Optional: a subscriber that cannot start is logged and skipped, never fatal.
    if settings.LANGFUSE_PUBLIC_KEY and settings.LANGFUSE_SECRET_KEY:
        try:
            from reasoner.infrastructure.observability import langfuse_subscriber as lf

            subscriber = await lf.get_langfuse_subscriber()
            if subscriber.is_enabled:
                bus.subscribe(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    subscriber.handle_llm_generation_completed,
                )
                bus.subscribe(
                    PipelineEventType.PIPELINE_STARTED, subscriber.handle_pipeline_started
                )
                bus.subscribe(
                    PipelineEventType.PIPELINE_COMPLETED, subscriber.handle_pipeline_completed
                )
                bus.subscribe(PipelineEventType.PIPELINE_FAILED, subscriber.handle_pipeline_failed)
                logger.info("Langfuse subscriber registered with EventBus.")
        except Exception as exc:
            logger.warning("Langfuse subscriber skipped: %s", exc)

    _register_notification_subscriber(bus)
    init_online_learning()
    init_call_telemetry()


def init_call_telemetry() -> None:
    """Bind the store that keeps each run's model calls for the admin leaderboard."""
    from reasoner.core.ports.telemetry_port import set_call_telemetry_store
    from reasoner.infrastructure.telemetry.call_telemetry_store import SQLiteCallTelemetryStore

    try:
        set_call_telemetry_store(SQLiteCallTelemetryStore())
    except Exception as exc:
        # An unwritable path costs the leaderboard, never startup.
        set_call_telemetry_store(degraded("call_telemetry.store", None, exc=exc, detail="init"))


def init_online_learning() -> None:
    """Build and inject the ACR Phase 6 learner, or leave learning off.

    Constructed only when ACR_ENABLED and ACR_LEARNING_ENABLED are both true;
    otherwise nothing is built and the port is cleared. The learner's
    constructor runs the reward-purity guard (core/learning_guard), and a
    refusal there is raised, not logged: a reward schema that carries a user
    rating must stop startup, not quietly switch learning off.
    """
    from reasoner.core.ports.online_learning_port import set_online_learning_port

    if not (settings.ACR_ENABLED and settings.ACR_LEARNING_ENABLED):
        set_online_learning_port(None)
        return
    from reasoner.infrastructure.learning.exploration import ExplorationPolicy
    from reasoner.infrastructure.learning.online_learner import OnlineLearner
    from reasoner.infrastructure.learning.posterior_store import SQLitePosteriorStore

    store: SQLitePosteriorStore | None
    try:
        store = SQLitePosteriorStore(settings.ACR_POSTERIOR_DB_PATH or None)
    except Exception as exc:
        # Per-worker posteriors still learn; the degradation is counted, not hidden.
        store = degraded("acr_learning.posterior_store", None, exc=exc, detail="init")
    learner = OnlineLearner(
        store=store,
        exploration_policy=ExplorationPolicy(warmup_calls=settings.ACR_BENCHMARK_WARMUP_CALLS),
    )
    set_online_learning_port(learner)
    logger.info(
        "ACR online learning on (mode=%s, store=%s).", settings.ACR_MODE, type(store).__name__,
    )


def _register_notification_subscriber(bus: EventBus) -> None:
    """Email the operator about critical events (P2.14)."""
    if not settings.NOTIFICATION_EMAIL:
        logger.info("NOTIFICATION_EMAIL not configured — skipping email notification subscriber")
        return

    adapter = None
    if settings.RESEND_API_KEY:
        try:
            from reasoner.infrastructure.email.resend_adapter import ResendEmailAdapter

            adapter = ResendEmailAdapter()
        except Exception as exc:
            logger.warning("Failed to initialize Resend adapter: %s", exc)

    try:
        from reasoner.application.services.notification_subscriber import NotificationSubscriber

        global _notification_subscriber
        if _notification_subscriber is None:
            _notification_subscriber = NotificationSubscriber(email_adapter=adapter)
        subscriber = _notification_subscriber
        for event_type in (
            SaaSEventType.WEBHOOK_PROCESSING_FAILED,
            SaaSEventType.SPEND_CAP_EXCEEDED,
            SaaSEventType.PAYMENT_FAILED,
            SaaSEventType.PAYMENT_SUCCEEDED,
            SaaSEventType.SUBSCRIPTION_CANCELLED,
            PipelineEventType.PIPELINE_FAILED,
        ):
            bus.subscribe(event_type, subscriber.handle_critical_event)
        logger.info(
            "Notification subscriber registered%s.",
            "" if adapter else " (no email adapter — events will be logged only)",
        )
    except Exception as exc:
        logger.warning("Failed to register notification subscriber: %s", exc)

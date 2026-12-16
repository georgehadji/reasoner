"""Stripe and PayPal webhook receivers with signature verification and idempotency."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextvars import ContextVar
from datetime import datetime

import stripe
from fastapi import HTTPException, Request

from reasoner.core.constants_limits import WEBHOOK_LEASE_SECONDS
from reasoner.domain.saas import UnresolvedBillingOwnerError
from reasoner.infrastructure.billing.paypal_adapter import PayPalBillingAdapter
from reasoner.infrastructure.billing.stripe_adapter import StripeBillingAdapter, to_plain
from reasoner.infrastructure.valkey.client import get_valkey_pool

logger = logging.getLogger(__name__)

# Strong references to in-flight fire-and-forget publishes (see below).
_PUBLISH_TASKS: set[asyncio.Task] = set()

# TTL for webhook deduplication (24 hours to cover retry window)
WEBHOOK_DEDUP_TTL_SECONDS = 86400

# Lazy-initialized dead-letter repo
_dead_letter_repo = None


async def _get_dead_letter_repo():
    """Lazy-initialize the billing dead-letter repository."""
    global _dead_letter_repo
    if _dead_letter_repo is not None:
        return _dead_letter_repo
    try:
        pool = await _get_webhook_pool()
        if pool is not None:
            from reasoner.infrastructure.persistence.billing_deadletter_repo import (
                PostgresBillingDeadLetterRepo,
            )
            _dead_letter_repo = PostgresBillingDeadLetterRepo(pool)
    except Exception as exc:
        logger.warning("Dead-letter repo init failed: %s", exc)
    return _dead_letter_repo


async def _record_webhook_failure(
    provider: str,
    event_type: str,
    payload: dict,
    error: str,
) -> None:
    """Record a webhook failure: metric + dead-letter + domain event.

    This is called from the except block of both webhook handlers.
    It is deliberately fire-and-forget: failures here must never propagate
    (the webhook handler always returns HTTP 200).
    """
    # 1. Prometheus counter
    try:
        from reasoner.metrics import WEBHOOK_PROCESSING_FAILURES
        WEBHOOK_PROCESSING_FAILURES.labels(provider=provider, event_type=event_type).inc()
    except Exception as exc:
        logger.warning("Failed to increment webhook failure metric: %s", exc)

    # 2. Durable dead-letter storage
    try:
        repo = await _get_dead_letter_repo()
        if repo is not None:
            await repo.record_failure(provider, event_type, payload, error)
    except Exception as exc:
        logger.warning("Failed to record webhook failure to dead-letter: %s", exc)

    # 3. Domain event on the bus
    try:
        from reasoner.application.event_bus.bus import get_event_bus
        from reasoner.core.events.domain_events import (
            SaaSEventType,
            make_event,
        )
        bus = get_event_bus()
        event = make_event(
            SaaSEventType.WEBHOOK_PROCESSING_FAILED,
            aggregate_id=f"{provider}:{event_type}",
            version=1,
            metadata={
                "provider": provider,
                "event_type": event_type,
                "error": error,
            },
        )
        # Fire-and-forget: don't block the webhook response on the bus. Held
        # in a set: the loop keeps only a weak reference to the task.
        task = asyncio.ensure_future(bus.publish(event))
        _PUBLISH_TASKS.add(task)
        task.add_done_callback(_PUBLISH_TASKS.discard)
    except Exception as exc:
        logger.warning("Failed to emit webhook failure event: %s", exc)

# ─── DB-backed idempotency (primary guard; survives Redis failure) ────────────

_webhook_pool = None


async def _get_webhook_pool():
    """The shared per-worker pool, after ensuring the idempotency table exists."""
    global _webhook_pool
    if _webhook_pool is not None:
        return _webhook_pool
    try:
        from reasoner.core.settings import settings
        from reasoner.infrastructure.persistence.pg_pool import get_shared_pool
        if not settings.DATABASE_URL:
            return None
        _webhook_pool = await get_shared_pool(settings.DATABASE_URL)
        async with _webhook_pool.acquire() as conn:
            # Same DDL as migration 20261021_000200: a database the app booted
            # on before migrations ran must still have the lease columns.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS processed_webhooks (
                    event_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    status TEXT NOT NULL DEFAULT 'done',
                    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (event_id, provider)
                );
                ALTER TABLE processed_webhooks
                    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'done',
                    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
            """)
    except Exception as exc:
        logger.warning("Webhook DB pool init failed (will rely on Redis dedup): %s", exc)
        _webhook_pool = None
    return _webhook_pool


# The lease this task holds, by (provider, event_id): the ``claimed_at`` its claim
# wrote. complete/release act only on that exact lease, so a worker whose lease
# expired and was taken over cannot finish or delete the new owner's row (SM-M2).
# Per-task by design: a ContextVar, never a module dict shared between requests.
_lease_owner: ContextVar[dict[tuple[str, str], datetime]] = ContextVar("webhook_lease_owner")


def _own_lease(event_id: str, provider: str) -> datetime | None:
    return _lease_owner.get({}).get((provider, event_id))


async def _db_claim_webhook(event_id: str, provider: str) -> bool:
    """Take a lease on a webhook event. True if this worker should process it.

    The first delivery inserts a 'processing' row. A retry inside the lease is
    a duplicate. A 'processing' row older than ``WEBHOOK_LEASE_SECONDS`` belongs
    to a worker that died, so the retry takes it over; a 'done' row is never
    taken (BIL-21: the claim used to be permanent, so a crash lost the event).
    """
    pool = await _get_webhook_pool()
    if pool is None:
        return True  # DB unavailable — fall through to Redis guard
    try:
        async with pool.acquire() as conn:
            claimed = await conn.fetchval(
                "INSERT INTO processed_webhooks (event_id, provider, status, claimed_at) "
                "VALUES ($1, $2, 'processing', now()) "
                "ON CONFLICT (event_id, provider) DO UPDATE SET claimed_at = now() "
                "WHERE processed_webhooks.status = 'processing' "
                "AND processed_webhooks.claimed_at < now() - make_interval(secs => $3) "
                "RETURNING claimed_at",
                event_id, provider, float(WEBHOOK_LEASE_SECONDS),
            )
            if claimed is not None:
                _lease_owner.set({**_lease_owner.get({}), (provider, event_id): claimed})
            return claimed is not None
    except Exception as exc:
        logger.warning("Webhook DB claim failed for %s/%s (falling through to Redis): %s",
                       provider, event_id, exc)
        return True  # DB failed — fall through to Redis guard


async def _db_complete_webhook(event_id: str, provider: str) -> None:
    """Mark a processed event done, so no retry can ever take its lease."""
    pool = await _get_webhook_pool()
    if pool is None:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE processed_webhooks SET status = 'done', processed_at = now() "
                "WHERE event_id = $1 AND provider = $2 AND status = 'processing' "
                "AND ($3::timestamptz IS NULL OR claimed_at = $3)",
                event_id, provider, _own_lease(event_id, provider),
            )
    except Exception as exc:
        # Not fatal: the lease expires and the retry finds Valkey's completed key.
        logger.warning("Webhook completion mark failed for %s/%s: %s", provider, event_id, exc)


async def prune_processed_webhooks(days: int) -> int | None:
    """Delete idempotency rows older than ``days`` (audit 8 D10); None without a database.

    Providers stop redelivering within days, so a row this old guards nothing.
    ``processed_at`` is the completion time of a done row and the insert time of
    an abandoned 'processing' one, whose lease expired long ago.
    """
    pool = await _get_webhook_pool()
    if pool is None:
        return None
    result = await pool.execute(
        "DELETE FROM processed_webhooks WHERE processed_at < NOW() - make_interval(days => $1)",
        days,
    )
    return int(result.rsplit(" ", 1)[-1])


async def _db_release_webhook(event_id: str, provider: str) -> None:
    """Undo the claim of an event whose processing failed, so a retry can claim it.

    The claim was written before processing and kept on failure. The handler
    then returned 200, so the provider stopped retrying, and a manual resend
    hit the claim and was dropped as a duplicate. A paid customer could stay
    on FREE with no way to recover it
    (docs/plans/audit-remediation-2026-10-20.md BIL-4).
    """
    pool = await _get_webhook_pool()
    if pool is None:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM processed_webhooks WHERE event_id = $1 AND provider = $2 "
                "AND status = 'processing' AND ($3::timestamptz IS NULL OR claimed_at = $3)",
                event_id, provider, _own_lease(event_id, provider),
            )
    except Exception as exc:
        logger.warning("Webhook claim release failed for %s/%s: %s", provider, event_id, exc)


async def _db_webhook_is_done(event_id: str, provider: str) -> bool:
    """True only when the event's row is 'done'. A failed claim also means a live lease."""
    pool = await _get_webhook_pool()
    if pool is None:
        return False
    try:
        async with pool.acquire() as conn:
            status = await conn.fetchval(
                "SELECT status FROM processed_webhooks WHERE event_id = $1 AND provider = $2",
                event_id, provider,
            )
        return status == "done"
    except Exception as exc:
        logger.warning("Webhook status read failed for %s/%s: %s", provider, event_id, exc)
        return False


def _retry_later(status_code: int = 500) -> HTTPException:
    # A 5xx makes the provider retry; Stripe and PayPal both stop after about
    # three days, so this is bounded. The failure is already in the dead letter.
    return HTTPException(status_code=status_code, detail="Webhook processing failed; retry")


async def handle_stripe_webhook(request: Request) -> dict:
    """
    Receive and process Stripe webhook events.

    Returns:
        {"status": "ok"} with HTTP 200 when processed or deliberately ignored.
        A processing failure releases the event's claim and raises 500, so
        Stripe retries. It used to return 200 to prevent infinite retries
        (Critical Enhancement 4.3), but Stripe's retries are bounded, and the
        kept claim made the event unrecoverable (BIL-4).
    """
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")

    # Verify signature if secret is configured
    if webhook_secret:
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
        except ValueError:
            logger.warning("Stripe webhook: invalid payload")
            return {"status": "ok"}
        except stripe.error.SignatureVerificationError:
            from reasoner.metrics import STRIPE_WEBHOOK_SIG_FAILURES
            STRIPE_WEBHOOK_SIG_FAILURES.inc()
            logger.warning("Stripe webhook: invalid signature")
            return {"status": "ok"}
    else:
        logger.error("Stripe webhook: STRIPE_WEBHOOK_SECRET not configured. Event rejected.")
        # 503, not 200: a 200 makes Stripe stop retrying and the paid event is lost.
        raise HTTPException(status_code=503, detail="Webhook secret not configured")

    # construct_event returns a StripeObject, which has no .get() since
    # stripe-python 15; everything below, and BillingService, expects a dict.
    event = to_plain(event)
    event_id = event.get("id", "unknown")
    event_type = event.get("type", "unknown")
    logger.info("Stripe webhook received: %s (id=%s)", event_type, event_id)

    # DB-backed idempotency (primary guard — survives Redis failure)
    if not await _db_claim_webhook(event_id, "stripe"):
        logger.info("Stripe webhook deduplicated (DB guard): %s", event_id)
        return {"status": "ok"}

    # Two-phase deduplication (Critical Enhancement 4.9 + Audit Fix B.4)
    # Uses atomic SET NX to eliminate the TOCTOU race between GET and SETEX.
    valkey = get_valkey_pool()
    completed_key = f"stripe_webhook:{event_id}:completed"
    processing_key = f"stripe_webhook:{event_id}:processing"
    busy = False
    try:
        if await valkey.get(completed_key):
            logger.info("Stripe webhook deduplicated (already completed): %s", event_id)
            await _db_complete_webhook(event_id, "stripe")
            return {"status": "ok"}
        # Atomic claim: only one worker succeeds; others see None and bail.
        claimed = await valkey.set(processing_key, "1", nx=True, ex=300)
        if not claimed:
            logger.info("Stripe webhook already in progress: %s", event_id)
            # We hold the DB lease; release it so the provider's retry is not
            # deduplicated against a lease nobody is working.
            busy = True
    except Exception as exc:
        logger.warning("Valkey dedup check failed (proceeding anyway): %s", exc)
    if busy:
        await _db_release_webhook(event_id, "stripe")
        raise _retry_later(503)

    # Process the event
    success = False
    unresolved = False
    try:
        from reasoner.application.services.billing_service import BillingService
        adapter = StripeBillingAdapter()
        service = BillingService(adapter)
        await service.handle_webhook(event)
        success = True
    except UnresolvedBillingOwnerError as exc:
        # No retry can find this owner, so dead-letter it once and acknowledge,
        # instead of a 500 retry loop that ends in the same place (BIL-13).
        logger.warning("Stripe webhook %s names no known user: %s", event_id, exc)
        await _record_webhook_failure("stripe", event_type, dict(event), str(exc))
        unresolved = True
    except Exception as exc:
        logger.exception("Stripe webhook processing failed for event %s: %s", event_id, exc)
        # Record the failure durably (metric + dead-letter + event)
        await _record_webhook_failure("stripe", event_type, dict(event), str(exc))

    # Mark completed ONLY after successful DB commit
    if unresolved:
        # Acknowledge (200) but leave the event unfinished: replay_failed_webhooks
        # treats a 'done' row as already applied and would never apply the fix.
        try:
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey processing-key delete failed: %s", exc)
        await _db_release_webhook(event_id, "stripe")
    elif success:
        try:
            await valkey.setex(completed_key, WEBHOOK_DEDUP_TTL_SECONDS, "1")
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey completed-key set failed: %s", exc)
        await _db_complete_webhook(event_id, "stripe")
    else:
        try:
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey processing-key delete failed: %s", exc)
        await _db_release_webhook(event_id, "stripe")
        raise _retry_later()

    return {"status": "ok"}


async def handle_paypal_webhook(request: Request) -> dict:
    """Receive and process PayPal webhook events.

    Returns {"status": "ok"} with HTTP 200 when processed or deliberately
    ignored. A processing failure releases the claim and raises 500 so PayPal
    retries (BIL-4).
    """
    body_bytes = await request.body()
    try:
        event = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        logger.warning("PayPal webhook: invalid JSON payload")
        return {"status": "ok"}

    event_id = event.get("id", "unknown")
    event_type = event.get("event_type", "unknown")
    logger.info("PayPal webhook received: %s (id=%s)", event_type, event_id)

    if not os.environ.get("PAYPAL_WEBHOOK_ID"):
        logger.error("PayPal webhook: PAYPAL_WEBHOOK_ID not configured. Event rejected.")
        raise HTTPException(status_code=503, detail="Webhook id not configured")

    # Fail closed: only a SUCCESS answer from PayPal lets the event through.
    adapter = PayPalBillingAdapter()
    try:
        verified = await adapter.verify_webhook_signature(
            dict(request.headers), body_bytes.decode("utf-8")
        )
    except Exception as exc:
        # The event may be genuine and PayPal unreachable: a 5xx makes PayPal
        # retry, where a 200 would drop it for good.
        logger.warning("PayPal webhook verification error: %s", exc)
        raise HTTPException(status_code=503, detail="Webhook verification unavailable") from exc
    if not verified:
        logger.warning("PayPal webhook: signature verification failed")
        return {"status": "ok"}

    # DB-backed idempotency (primary guard — survives Redis failure)
    if not await _db_claim_webhook(event_id, "paypal"):
        logger.info("PayPal webhook deduplicated (DB guard): %s", event_id)
        return {"status": "ok"}

    # Deduplication
    valkey = get_valkey_pool()
    completed_key = f"paypal_webhook:{event_id}:completed"
    processing_key = f"paypal_webhook:{event_id}:processing"
    busy = False
    try:
        if await valkey.get(completed_key):
            logger.info("PayPal webhook deduplicated (already completed): %s", event_id)
            await _db_complete_webhook(event_id, "paypal")
            return {"status": "ok"}
        # Atomic claim: only one worker succeeds; others see None and bail.
        claimed = await valkey.set(processing_key, "1", nx=True, ex=300)
        if not claimed:
            logger.info("PayPal webhook already in progress: %s", event_id)
            # We hold the DB lease; release it so the provider's retry is not
            # deduplicated against a lease nobody is working.
            busy = True
    except Exception as exc:
        logger.warning("Valkey dedup check failed (proceeding anyway): %s", exc)
    if busy:
        await _db_release_webhook(event_id, "paypal")
        raise _retry_later(503)

    # Process the event
    success = False
    unresolved = False
    try:
        from reasoner.application.services.billing_service import BillingService
        service = BillingService(adapter)
        await service.handle_webhook(event)
        success = True
    except UnresolvedBillingOwnerError as exc:
        # No retry can find this owner, so dead-letter it once and acknowledge,
        # instead of a 500 retry loop that ends in the same place (BIL-13).
        logger.warning("PayPal webhook %s names no known user: %s", event_id, exc)
        await _record_webhook_failure("paypal", event_type, dict(event), str(exc))
        unresolved = True
    except Exception as exc:
        logger.exception("PayPal webhook processing failed for event %s: %s", event_id, exc)
        # Record the failure durably (metric + dead-letter + event)
        await _record_webhook_failure("paypal", event_type, dict(event), str(exc))

    if unresolved:
        # Acknowledge (200) but leave the event unfinished: replay_failed_webhooks
        # treats a 'done' row as already applied and would never apply the fix.
        try:
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey processing-key delete failed: %s", exc)
        await _db_release_webhook(event_id, "paypal")
    elif success:
        try:
            await valkey.setex(completed_key, WEBHOOK_DEDUP_TTL_SECONDS, "1")
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey completed-key set failed: %s", exc)
        await _db_complete_webhook(event_id, "paypal")
    else:
        try:
            await valkey.delete(processing_key)
        except Exception as exc:
            logger.warning("Valkey processing-key delete failed: %s", exc)
        await _db_release_webhook(event_id, "paypal")
        raise _retry_later()

    return {"status": "ok"}


async def replay_failed_webhooks(limit: int = 50) -> dict:
    """Re-run dead-lettered billing webhooks, marking the ones that now succeed.

    Each event is claimed first, like a live delivery, so an event that a
    provider retry already applied is only marked as replayed, not applied
    twice. Before this, ``failed_webhook_events`` was written and never read
    (BIL-4).
    """
    repo = await _get_dead_letter_repo()
    if repo is None:
        return {"available": False, "replayed": 0, "skipped": 0, "failed": 0}

    from reasoner.application.services.billing_service import BillingService

    adapters = {"stripe": StripeBillingAdapter, "paypal": PayPalBillingAdapter}
    counts = {"replayed": 0, "skipped": 0, "failed": 0}
    for failure in await repo.list_failures(unreplayed_only=True, limit=limit):
        adapter_cls = adapters.get(failure.provider)
        event_id = (failure.payload or {}).get("id")
        if adapter_cls is None or not failure.id or not event_id:
            counts["failed"] += 1
            continue
        if not await _db_claim_webhook(event_id, failure.provider):
            # Replayed only if a provider retry finished it; a live lease means
            # nothing has been applied yet, so the dead letter must stay open.
            if await _db_webhook_is_done(event_id, failure.provider):
                await repo.mark_replayed(failure.id)
            counts["skipped"] += 1
            continue
        try:
            await BillingService(adapter_cls()).handle_webhook(failure.payload)
        except Exception as exc:
            logger.warning("Replay of %s webhook %s failed: %s", failure.provider, event_id, exc)
            await _db_release_webhook(event_id, failure.provider)
            counts["failed"] += 1
            continue
        await _db_complete_webhook(event_id, failure.provider)
        await repo.mark_replayed(failure.id)
        counts["replayed"] += 1
    return {"available": True, **counts}

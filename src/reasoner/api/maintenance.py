"""In-process maintenance loop (audit 7, findings 10, 14 and 20; audit 8 WS6-3, WS6-10).

The job bodies already exist behind admin endpoints, but nothing called them, so
orphaned credit holds, unsettled runs, old events, archived Neuro sessions and rows
past their retention only cleared when an operator remembered. One worker per
interval takes a Valkey lock and runs the jobs in turn; the others skip that interval.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable

from reasoner.core.constants_limits import (
    AUTH_AUDIT_RETENTION_DAYS,
    CALL_TELEMETRY_RETENTION_DAYS,
    DEAD_LETTER_RETENTION_DAYS,
    FEEDBACK_RETENTION_DAYS,
    MAINTENANCE_INTERVAL_SECONDS,
    MAINTENANCE_START_JITTER_SECONDS,
    PROCESSED_WEBHOOK_RETENTION_DAYS,
    QUERY_LOG_RETENTION_MONTHS,
)
from reasoner.core.degrade import degraded
from reasoner.core.settings import settings

logger = logging.getLogger(__name__)

LOCK_KEY = "maintenance:lock"
# Shorter than the interval, so a lock from a worker that died is gone by the next pass.
_LOCK_TTL_SECONDS = MAINTENANCE_INTERVAL_SECONDS - 30


async def stop_background_task(task: asyncio.Task, name: str) -> None:
    """Cancel and await a background task at shutdown; its own failure is logged, not raised.

    Awaiting a task that had died with an error re-raised it in the lifespan and
    skipped every close after it.
    """
    task.cancel()
    result = (await asyncio.gather(task, return_exceptions=True))[0]
    if isinstance(result, Exception):
        logger.warning("%s ended with an error: %s", name, result)


async def _prune_dead_letters() -> dict:
    from reasoner.infrastructure.billing.webhooks import _get_dead_letter_repo

    repo = await _get_dead_letter_repo()
    if repo is None:
        return {"available": False}
    return {"pruned": await repo.prune_older_than(DEAD_LETTER_RETENTION_DAYS)}


async def _prune_feedback() -> dict:
    from reasoner.api.routes.feedback import _feedback_store

    return {"pruned": await _feedback_store.prune_older_than(FEEDBACK_RETENTION_DAYS)}


async def _prune_call_telemetry() -> dict:
    from reasoner.infrastructure.telemetry.call_telemetry_store import SQLiteCallTelemetryStore

    return {
        "pruned": await SQLiteCallTelemetryStore().prune_older_than(CALL_TELEMETRY_RETENTION_DAYS)
    }


def _quota_repo():
    from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository

    return PostgresQuotaRepository(settings.DATABASE_URL.replace("+asyncpg", ""))


async def _prune_query_log() -> dict:
    if not settings.DATABASE_URL:
        return {"available": False}
    return {"pruned": await _quota_repo().prune_query_log(QUERY_LOG_RETENTION_MONTHS)}


async def _prune_auth_audit() -> dict:
    if not settings.DATABASE_URL:
        return {"available": False}
    from reasoner.infrastructure.persistence.auth_audit_repo import prune_auth_events

    pool = await _quota_repo()._get_pool()
    return {"pruned": await prune_auth_events(pool, AUTH_AUDIT_RETENTION_DAYS)}


async def _prune_processed_webhooks() -> dict:
    from reasoner.infrastructure.billing.webhooks import prune_processed_webhooks

    pruned = await prune_processed_webhooks(PROCESSED_WEBHOOK_RETENTION_DAYS)
    return {"available": False} if pruned is None else {"pruned": pruned}


_GRACE_MAX_CONSECUTIVE_FAILURES = 3


async def _expire_past_due_grace() -> dict:
    """Drop the quota of past-due users whose grace window has ended.

    No webhook fires when ``PAST_DUE_GRACE`` runs out, so without this the paid
    quota row outlived the grace until the next billing event.
    """
    if not settings.DATABASE_URL:
        return {"available": False}
    from datetime import UTC, datetime

    from reasoner.domain.saas import PAST_DUE_GRACE, SubscriptionTier
    from reasoner.infrastructure.persistence.cached_subscription_repo import (
        invalidate_subscription,
    )
    from reasoner.infrastructure.persistence.subscription_repo import (
        PostgresSubscriptionRepository,
    )

    repo = PostgresSubscriptionRepository(settings.DATABASE_URL.replace("+asyncpg", ""))
    users = await repo.users_past_grace_with_paid_quota(datetime.now(UTC) - PAST_DUE_GRACE)
    downgraded = failures = 0
    for user_id in users:
        try:
            sub = await repo.get_subscription_by_user(user_id)
            if sub is not None:
                tier = await repo.sync_quota_for_subscription(sub)
                await invalidate_subscription(user_id)
                # A payment that recovered since the query keeps its tier.
                if tier is SubscriptionTier.FREE:
                    downgraded += 1
            failures = 0
        except Exception as exc:
            failures += 1
            if failures >= _GRACE_MAX_CONSECUTIVE_FAILURES:
                # Not one bad user: the database is down. Each try can wait out a
                # pool timeout, so stop and leave the rest for the next pass.
                raise
            # One failing user must not keep the rest on a paid quota.
            degraded("maintenance.past_due_grace", None, exc=exc, detail=f"user {user_id}")
    return {"downgraded": downgraded}


def _jobs() -> list[tuple[str, Callable[[], Awaitable[dict]]]]:
    from reasoner.api.cron import (
        run_compaction,
        run_neuro_maintenance,
        run_reservation_sweep,
        run_unsettled_replay,
    )

    return [
        ("maintenance.reservation_sweep", run_reservation_sweep),
        ("maintenance.unsettled_replay", run_unsettled_replay),
        ("maintenance.past_due_grace", _expire_past_due_grace),
        ("maintenance.dead_letter_prune", _prune_dead_letters),
        ("maintenance.feedback_prune", _prune_feedback),
        ("maintenance.call_telemetry_prune", _prune_call_telemetry),
        ("maintenance.query_log_prune", _prune_query_log),
        ("maintenance.auth_audit_prune", _prune_auth_audit),
        ("maintenance.processed_webhooks_prune", _prune_processed_webhooks),
        ("maintenance.event_compaction", run_compaction),
        ("maintenance.neuro", run_neuro_maintenance),
    ]


async def _run_jobs() -> None:
    for site, job in _jobs():
        try:
            logger.info("%s: %s", site, await job())
        except Exception as exc:
            # One failing job must not stop the others.
            degraded(site, None, exc=exc)


async def _run_under_postgres_lock() -> None:
    """Valkey is down. A Postgres try-lock, held while the jobs run, keeps a second
    worker from running them at the same time (audit 8 WS5-15). With no database
    there is nothing to coordinate on; the jobs are idempotent, so they run."""
    if not settings.DATABASE_URL:
        await _run_jobs()
        return
    from reasoner.infrastructure.persistence.pg_pool import try_advisory_lock

    try:
        async with try_advisory_lock(settings.DATABASE_URL, LOCK_KEY) as held:
            if held:
                await _run_jobs()
    except Exception as exc:
        degraded("maintenance.pg_lock", None, exc=exc)


async def run_maintenance_once() -> None:
    try:
        from reasoner.infrastructure.valkey.client import get_valkey_pool

        held = await get_valkey_pool().set(LOCK_KEY, "1", nx=True, ex=_LOCK_TTL_SECONDS)
    except Exception as exc:
        degraded("maintenance.lock", None, exc=exc)
        await _run_under_postgres_lock()
        return
    if held:
        await _run_jobs()


async def maintenance_loop() -> None:
    # Every worker starts at once, and a restarted one would run at once again.
    await asyncio.sleep(secrets.randbelow(MAINTENANCE_START_JITTER_SECONDS + 1))
    while True:
        try:
            await run_maintenance_once()
        except Exception as exc:
            # _jobs() itself (its imports) sits outside each job's guard; an
            # error there ended this task, and maintenance, for the worker's life.
            degraded("maintenance.run", None, exc=exc)
        await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)

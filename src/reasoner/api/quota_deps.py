"""Quota and plan-tier dependencies.

Read the quota, claim and release a run's slot, and gate presets by plan tier.
"""

from __future__ import annotations

import logging

from fastapi import Depends, HTTPException, Request

# Helpers owned by ``dependencies`` are read through the module, so a test that
# patches one there reaches every caller.
from reasoner.api import dependencies as deps
from reasoner.application.services.quota_service import QuotaService
from reasoner.application.services.spend_limit_service import (
    _reset_subscription_repo,
    required_tier_for,
    tier_satisfies,
)
from reasoner.core.settings import settings
from reasoner.domain.saas import QuotaResult, SubscriptionTier, User

logger = logging.getLogger(__name__)

_quota_service: QuotaService | None = None

def _get_quota_service() -> QuotaService:
    """Factory for QuotaService with cached Postgres repository."""
    global _quota_service
    if _quota_service is None:
        from reasoner.infrastructure.persistence.cached_quota_repo import CachedQuotaRepository
        from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository
        dsn = settings.DATABASE_URL.replace("+asyncpg", "")
        pg_repo = PostgresQuotaRepository(dsn)
        cached_repo = CachedQuotaRepository(pg_repo)
        _quota_service = QuotaService(cached_repo)
    return _quota_service


def _reset_quota_service() -> None:
    """Reset quota service singleton (useful for tests)."""
    global _quota_service
    _quota_service = None
    _reset_subscription_repo()


async def check_quota(
    user: User = Depends(deps.get_current_user),
    request: Request | None = None,
) -> QuotaResult:
    """
    FastAPI dependency: check if user has remaining quota.
    Raises HTTPException 429 if exceeded.
    """
    user_tier = await deps.resolve_request_tier(request, user)

    service = _get_quota_service()
    try:
        result = await service.check(str(user.id), user_tier)
    except Exception as exc:
        # BUG-FIX: Use emergency conservative quota instead of fail open.
        # Previously any DB error granted unlimited quota (-1 remaining),
        # creating a trivial bypass for quota enforcement.
        #
        # This branch is still a fail-open, just a bounded one, and that is a
        # deliberate availability choice rather than an oversight. What was an
        # oversight is that it was SILENT: on 2026-09-01 a PostgreSQL defect
        # had get_quota raising on every call, and a total quota outage was
        # indistinguishable from every user having quota. The only trace was
        # this warning. Emit a metric and log at error level so the condition
        # is alertable; whether the policy itself should change to deny, or to
        # a hard low ceiling, is a separate open decision.
        logger = logging.getLogger(__name__)
        logger.error(
            "Quota check failed (%s: %s) — falling back to the emergency "
            "allowance. Quota is NOT being enforced for this request.",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        try:
            from reasoner.metrics import REASONER_QUOTA_CHECK_FAILURES

            REASONER_QUOTA_CHECK_FAILURES.labels(reason=type(exc).__name__).inc()
        except Exception as metrics_exc:  # metrics must never break auth
            logger.debug("Quota-failure metric could not be recorded: %s", metrics_exc)
        return QuotaResult(allowed=True, remaining=10)

    if not result.allowed:
        from reasoner.core.ports.metrics_port import count_quota_exceeded

        # Count at the point of rejection with the real resolved tier, not in
        # QuotaService.check(), which GET /quota also calls as a status query.
        # reasoner_quota_exceeded_total backs QuotaExceededSpike (alerts.yml).
        count_quota_exceeded(getattr(user_tier, "value", str(user_tier)))
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Quota exceeded",
                "message": result.reason,
                "remaining": result.remaining,
                "retry_after": result.retry_after,
                "upgrade_url": "/pricing",
            },
            headers={
                "Retry-After": str(result.retry_after or 3600),
                "X-RateLimit-Remaining": "0",
            },
        )
    return result


async def claim_quota_slot(
    user: User | None, preset: str, request: Request | None = None
) -> bool:
    """Take one quota slot for an admitted run; True when a slot is held.

    ``check_quota`` only reads, so concurrent runs at 19/20 all passed it and were
    counted at the end (audit 6, finding 3). This is the atomic claim: the run that
    finds the limit reached gets the same 429. ``False`` means no slot is held
    (anonymous, an unlimited tier, or a quota outage), so nothing is released.
    """
    if user is None:
        return False
    # Same guard as reserve_or_402: no database configured outside production.
    if not deps._persistence_is_configured() and settings.ENVIRONMENT != "production":
        return False
    user_tier = await deps.resolve_request_tier(request, user)
    try:
        result = await _get_quota_service().increment(str(user.id), preset)
    except Exception as exc:
        # Same bounded fail-open as check_quota: an outage must not stop the product,
        # and it is counted so it can be alerted on.
        logging.getLogger(__name__).error(
            "Quota claim failed (%s: %s); the run is admitted uncounted",
            type(exc).__name__, exc, exc_info=True,
        )
        try:
            from reasoner.metrics import REASONER_QUOTA_CHECK_FAILURES

            REASONER_QUOTA_CHECK_FAILURES.labels(reason=type(exc).__name__).inc()
        except Exception as metrics_exc:
            logging.getLogger(__name__).debug("Quota-failure metric not recorded: %s", metrics_exc)
        return False
    if not result.allowed:
        from reasoner.core.ports.metrics_port import count_quota_exceeded

        count_quota_exceeded(getattr(user_tier, "value", str(user_tier)))
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Quota exceeded",
                "message": result.reason,
                "remaining": 0,
                "retry_after": result.retry_after,
                "upgrade_url": "/pricing",
            },
            headers={"Retry-After": str(result.retry_after or 3600), "X-RateLimit-Remaining": "0"},
        )
    return result.remaining != -1


async def release_quota_slot(user: User | None) -> None:
    """Give back a slot taken by :func:`claim_quota_slot` when admission then failed."""
    if user is None:
        return
    try:
        await _get_quota_service().release(str(user.id))
    except Exception as exc:
        logging.getLogger(__name__).warning("Quota slot release failed for %s: %s", user.id, exc)


async def check_preset_access(
    preset: str,
    user: User = Depends(deps.get_current_user),
    request: Request | None = None,
) -> None:
    """
    Early HTTP 403 for a preset the caller's plan cannot run (opt-in).

    This is NOT the entitlement gate: premium presets are already refused at
    runtime by check_run_allowed() (spend_limit_service), whatever this flag says.
    Enabling it only moves that refusal ahead of credit reservation, as a plain
    403 instead of an SSE PRESET_TIER_REQUIRED frame after the reservation. Tier
    logic is shared with the runtime gate (required_tier_for / tier_satisfies).
    """
    from fastapi import HTTPException

    # Off by default -- see PRESET_TIER_ENFORCEMENT_ENABLED. Previously this raised
    # 403 for *every* caller in production (paying users included).
    if not settings.PRESET_TIER_ENFORCEMENT_ENABLED:
        return

    required_tier = required_tier_for(preset)
    if required_tier == SubscriptionTier.FREE:
        return

    user_tier = await deps.resolve_request_tier(request, user)
    if not tier_satisfies(user_tier, required_tier):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Preset '{preset}' requires the {required_tier.value} plan. "
                f"Your current plan is {user_tier.value}."
            ),
        )


async def check_preset_access_if_authenticated(
    preset: str,
    user: User | None,
    request: Request | None = None,
) -> None:
    """Enforce preset tier requirements for authenticated callers.

    Called from the route body rather than via Depends: the preset arrives in the
    request body, and a dependency taking the body model cannot be resolved from a
    string annotation, so FastAPI would treat it as a query parameter.

    Mirrors check_quota_if_authenticated -- anonymous access is governed by
    ALLOW_ANONYMOUS_RUNS at the route, so there is no subscription to check.
    """
    if user is None:
        return
    await check_preset_access(preset, user, request)


async def check_quota_if_authenticated(
    user: User | None = Depends(deps.get_optional_user),
    request: Request = None,  # type: ignore[assignment]  # injected by FastAPI
) -> QuotaResult | None:
    """Only check quota if user is authenticated."""
    if user is None:
        return None
    return await check_quota(user, request)

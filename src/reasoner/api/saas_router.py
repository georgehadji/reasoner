"""
SaaS Router — All new SaaS-related API endpoints.

This router is mounted in api/__init__.py to keep the main file
from growing uncontrollably.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from reasoner.api.client_ip import get_client_ip
from reasoner.api.dependencies import (
    get_current_user,
    get_optional_user,
    require_key_scope,
    resolve_request_tier,
)
from reasoner.api.middleware import _anonymize_ip
from reasoner.api.quota_deps import _get_quota_service
from reasoner.application.services.quota_service import TIER_LIMITS
from reasoner.core.settings import settings
from reasoner.domain.api_keys import ACCOUNT_DELETE_SCOPE, ACCOUNT_EXPORT_SCOPE
from reasoner.domain.saas import User
from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

router = APIRouter(prefix="/api", tags=["saas"])

# Strict rate limiter for sensitive endpoints (Critical Enhancement 6.4). Its
# own instance: get_rate_limiter() returns the process-wide singleton and
# ignores a config, so these limits were never applied.
_strict_rate_limiter = RateLimiter(
    RateLimitConfig(
        requests_per_minute=5,
        requests_per_hour=20,
        burst_size=2,
    )
)


async def _check_strict_rate_limit(request: Request):
    """Rate limit sensitive endpoints (export, delete) to prevent DoS."""
    # get_client_ip honours X-Forwarded-For only from a trusted proxy; the raw
    # header let any caller pick a fresh IP per request.
    user = getattr(request.state, "user", None)
    # "strict:" keeps these buckets apart from the global limiter's.
    client_id = f"strict:user:{user.id}" if user else f"strict:ip:{get_client_ip(request)}"
    allowed, info = await _strict_rate_limiter.is_allowed(client_id)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"error": "Rate limit exceeded for sensitive endpoint", "retry_after": int(info.get("retry_after") or 60)},
            headers={"Retry-After": str(int(info.get("retry_after") or 60))},
        )


async def _log_auth_event(
    user_id: UUID | None,
    event_type: str,
    ip: str | None,
    user_agent: str | None,
) -> None:
    """Insert an auth audit log row (Critical Enhancement 6.3)."""
    from reasoner.infrastructure.persistence.auth_audit_repo import record_auth_event
    from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository
    dsn = settings.DATABASE_URL.replace("+asyncpg", "")
    pool = await PostgresQuotaRepository(dsn)._get_pool()
    await record_auth_event(
        pool, str(user_id) if user_id else None, event_type, ip, user_agent,
    )


@router.get("/auth/me")
async def get_me(user: User = Depends(get_current_user)):
    """Return the currently authenticated user's profile."""
    return {
        "id": str(user.id),
        "email": user.email,
        "display_name": user.display_name,
        "auth_provider": user.auth_provider,
        "avatar_url": user.avatar_url,
    }


@router.get("/auth/me/optional")
async def get_me_optional(user: User | None = Depends(get_optional_user)):
    """Return user if authenticated, null otherwise. Useful for UI state hydration."""
    if user is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "id": str(user.id),
        "email": user.email,
        "display_name": user.display_name,
        "auth_provider": user.auth_provider,
        "avatar_url": user.avatar_url,
    }


@router.get("/quota")
async def get_quota_status(request: Request, user: User = Depends(get_current_user)):
    """Return current usage and remaining quota.

    An unlimited plan (ENTERPRISE) reports ``unlimited: true`` and ``max: null``;
    the internal -1 sentinel is not exposed as a limit a client could render.
    """
    user_tier = await resolve_request_tier(request, user)
    service = _get_quota_service()
    result = await service.check(str(user.id), user_tier)
    limit = TIER_LIMITS[user_tier]
    unlimited = limit < 0
    used = (limit - result.remaining) if not unlimited and result.remaining >= 0 else 0
    return {
        "used": used,
        "max": None if unlimited else limit,
        "unlimited": unlimited,
        "remaining": result.remaining,
        "reset_date": (datetime.now(UTC).replace(day=1) + timedelta(days=32)).replace(day=1).isoformat(),
    }


# ── GDPR Endpoints (Critical Enhancement 6.4) ──

@router.get("/account/export")
async def export_data(
    request: Request,
    user: User = Depends(require_key_scope(ACCOUNT_EXPORT_SCOPE)),
    _: None = Depends(_check_strict_rate_limit),
):
    """Export all personal data as JSON (GDPR Article 20).

    One key per store in the user-data registry, so what is exported is what is
    erased (DAT-10). A store that fails fails the export: a shorter document
    would look complete.
    """
    from reasoner.api.user_data import user_data_stores
    from reasoner.application.services.data_eraser import UserDataExporter
    from reasoner.core.exceptions import UserDataExportError

    try:
        data = await UserDataExporter(user_data_stores()).export(str(user.id))
    except UserDataExportError as exc:
        raise HTTPException(
            status_code=500,
            detail={"error": "Export incomplete; please retry.", "stores": exc.details["stores"]},
        ) from exc

    await _log_auth_event(
        user.id, "data_export",
        _anonymize_ip(request.client.host if request.client else None),
        request.headers.get("User-Agent"),
    )

    return {**data, "exported_at": datetime.now(UTC).isoformat()}


@router.post("/account/delete")
async def delete_account(
    request: Request,
    user: User = Depends(require_key_scope(ACCOUNT_DELETE_SCOPE)),
    _: None = Depends(_check_strict_rate_limit),
):
    """Hard delete user and all data (GDPR Article 17).

    Critical Enhancement 6.2: cancels active Stripe subscription first.
    Phase 0.2 fix: atomic transaction with no-FK deletion-log audit.
    """
    from reasoner.api.user_data import refuse_while_runs_live

    # Before anything is cancelled or logged: a live run writes on after the erase.
    await refuse_while_runs_live(str(user.id))
    from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository
    dsn = settings.DATABASE_URL.replace("+asyncpg", "")
    repo = PostgresQuotaRepository(dsn)
    pool = await repo._get_pool()

    # Truncated IP and no user agent: this row outlives the account (audit 8 D10).
    ip = _anonymize_ip(request.client.host if request.client else None)

    # Phase 1: Cancel billing subscriptions (BEFORE transaction — external side-effects).
    # Every live subscription, and any failure aborts: the DELETE below cascades
    # the local rows away, after which nothing can find the subscription and the
    # provider keeps charging. This used to cancel one 'active' row and log
    # failures (docs/plans/audit-remediation-2026-10-20.md BIL-8).
    sub_rows = await pool.fetch(
        "SELECT stripe_sub_id, paypal_sub_id FROM subscriptions "
        "WHERE user_id = $1 AND status <> 'cancelled'",
        str(user.id),
    )
    from reasoner.infrastructure.billing.paypal_adapter import PayPalBillingAdapter
    from reasoner.infrastructure.billing.stripe_adapter import StripeBillingAdapter

    not_cancelled: list[str] = []
    for row in sub_rows:
        for sub_id, adapter_cls in (
            (row["stripe_sub_id"], StripeBillingAdapter),
            (row["paypal_sub_id"], PayPalBillingAdapter),
        ):
            if not sub_id:
                continue
            try:
                await adapter_cls().cancel_subscription(sub_id)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning(
                    "Failed to cancel subscription %s for user %s: %s", sub_id, user.id, exc,
                )
                not_cancelled.append(sub_id)
    if not_cancelled:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "Could not cancel your subscription, so the account was not "
                         "deleted. Please retry, or contact support.",
                "subscriptions": not_cancelled,
            },
        )

    # Phase 2: the deletion log, before any data goes. It is the no-FK record
    # that refuses this account on every worker (BIL-18), so it must exist
    # before the sign-in identity can be removed. One row per user: a repeat
    # DELETE reads its status and resumes from it (SM-M7). The log write stays
    # after the provider cancel above on purpose: a failed cancel is a 502 that
    # leaves the account usable.
    from reasoner.application.services.data_eraser import ACCOUNT_DELETION, DeletionStatus

    prior = await pool.fetch(
        "SELECT status FROM account_deletion_log WHERE user_id = $1", str(user.id),
    )
    status = DeletionStatus(prior[0]["status"]) if prior else DeletionStatus.REQUESTED
    if status is DeletionStatus.ERASED:
        return {"status": "deleted", "user_id": str(user.id), "erased": [], "failed": []}
    await pool.execute(
        "INSERT INTO account_deletion_log (user_id, ip_address, status) "
        "VALUES ($1, $2, 'requested') ON CONFLICT (user_id) DO NOTHING",
        str(user.id), ip,
    )
    status = ACCOUNT_DELETION.move(status, DeletionStatus.ERASING)
    await pool.execute(
        "UPDATE account_deletion_log SET status = $2 WHERE user_id = $1",
        str(user.id), status.value,
    )

    # Phase 3: every store in the user-data registry, content first, the users
    # row and the sign-in identity last (DAT-11). Best-effort per store -- the
    # log above already committed -- but never silent: whatever could not be
    # erased is returned to the caller, who is being told their data is gone.
    from reasoner.api.user_data import user_data_stores
    from reasoner.application.services.data_eraser import UserDataEraser

    receipt = await UserDataEraser(user_data_stores()).erase(str(user.id))
    status = ACCOUNT_DELETION.move(
        status, DeletionStatus.PARTIAL if receipt["failed"] else DeletionStatus.ERASED,
    )
    # Store names only: the error text of a failed store may carry user data.
    await pool.execute(
        "UPDATE account_deletion_log SET status = $2, detail = $3 WHERE user_id = $1",
        str(user.id), status.value, ", ".join(f["store"] for f in receipt["failed"]) or None,
    )
    return {
        # "partial" matches the deletion log: a store failed or was skipped, and
        # a repeat DELETE resumes the erase.
        "status": "partial" if receipt["failed"] else "deleted",
        "user_id": str(user.id),
        "erased": receipt["erased"],
        # Empty on a clean run. Non-empty means the account is closed but some
        # store still holds this user's data -- which the caller has a right to
        # know, and an operator has to finish by hand. Store names only, as the
        # deletion log and routes/gdpr.py: a driver's error text can name hosts,
        # ports or DSNs (see health_service._failed); it goes to the log.
        "failed": [f["store"] for f in receipt["failed"]],
    }

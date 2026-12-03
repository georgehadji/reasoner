"""Credit dependencies.

The ledger service, the monthly allowance, the balance gate and run reservations.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import Depends, HTTPException

# Helpers owned by ``dependencies`` are read through the module, so a test that
# patches one there reaches every caller.
from reasoner.api import dependencies as deps
from reasoner.core.settings import settings
from reasoner.domain.saas import SubscriptionTier, User

if TYPE_CHECKING:
    from reasoner.application.services.credit_service import CreditService

logger = logging.getLogger(__name__)

_credit_service: CreditService | None = None


def _get_credit_service() -> CreditService:
    """Factory for CreditService, backed by Postgres when configured."""
    global _credit_service
    if _credit_service is None:
        from reasoner.application.services.credit_service import CreditService

        if deps._persistence_is_configured():
            from reasoner.infrastructure.persistence.credit_repo_postgres import (
                PostgresCreditRepository,
            )
            dsn = settings.DATABASE_URL.replace("+asyncpg", "")
            repo = PostgresCreditRepository(dsn)
        else:
            from reasoner.infrastructure.persistence.credit_repo_memory import (
                InMemoryCreditRepository,
            )
            logger.warning(
                "DATABASE_URL not configured — credits are using in-process storage "
                "and will not survive a restart."
            )
            repo = InMemoryCreditRepository()
        _credit_service = CreditService(repo)
    return _credit_service


# (user, period, tier) already topped up by this process. A tier change makes
# a new key, so an upgrade grants its increment on the user's next run.
_allowance_checked: set[tuple[str, str, str]] = set()


def allowance_permitted(user: User, tier: SubscriptionTier) -> bool:
    """Whether *user* may receive this period's allowance.

    Only the FREE grant needs a verified email: a paid tier has a real payer
    (docs/plans/email-verification-2026-11-12.md step 3).
    """
    if tier != SubscriptionTier.FREE:
        return True
    from reasoner.application.services.email_verification import (
        GatedFeature,
        email_gate_allows,
    )

    return email_gate_allows(user, GatedFeature.FREE_CREDITS)


async def _top_up_allowance(service, user: User) -> None:
    """Grant any monthly allowance still owed before the balance is checked.

    The allowance was granted only by ``GET /api/credits``. Accounts used only
    through API keys or MCP never received one, and an upgrade mid-month
    granted nothing (BIL-6).
    """
    from reasoner.application.services.credit_service import current_period_key

    user_id = str(user.id)
    try:
        tier = await deps._resolve_user_tier(user_id)
        key = (user_id, current_period_key(), tier.value)
        if key in _allowance_checked:
            return
        if not allowance_permitted(user, tier):
            return  # not cached: the grant lands once the email is verified
        await service.ensure_monthly_allowance(user_id, tier)
        if len(_allowance_checked) > 50_000:  # shortcut: bounded, cleared wholesale
            _allowance_checked.clear()
        _allowance_checked.add(key)
    except Exception:
        logger.warning("Monthly allowance top-up failed", exc_info=True)


async def require_credits(user: User = Depends(deps.get_current_user)) -> User:
    """FastAPI dependency: refuse work when the account has no credits left.

    Runs are settled after completion from actual model spend, so this is a
    balance gate rather than a reservation: any positive balance may start one
    run, and the settlement that follows can leave the balance at or below zero.
    """
    deps._require_persistence("Credits")
    service = _get_credit_service()
    await _top_up_allowance(service, user)
    try:
        balance = await service.get_balance(str(user.id))
    except Exception as exc:
        _refuse_missing_account(exc)
        # Fail closed: an unreadable ledger must not hand out free runs.
        logger.error("Credit balance lookup failed; refusing run", exc_info=True)
        raise HTTPException(status_code=503, detail="Credits are temporarily unavailable.") from exc

    if balance.is_exhausted:
        raise await insufficient_credits(
            str(user.id), "Your credit balance is exhausted.", balance=balance.balance,
        )
    return user


async def insufficient_credits(user_id: str | None, message: str, **extra) -> HTTPException:
    """The 402 for a credit shortfall.

    Marks ``email_unverified: true`` when the shortfall is the FREE grant the
    email gate withheld, so the UI shows "confirm your email", not the buy
    prompt (docs/plans/email-verification-2026-11-12.md step 4). Reads the
    user's row, which only happens on this already-failing path.
    """
    detail = {
        "error": "Insufficient credits", "message": message, **extra, "upgrade_url": "/pricing",
    }
    try:
        from reasoner.application.services.email_verification import gate_refuses

        user = await deps._load_user_by_id(UUID(str(user_id))) if user_id else None
        if (
            user is not None
            and gate_refuses(user)
            and await deps._resolve_user_tier(str(user.id)) == SubscriptionTier.FREE
        ):
            detail["email_unverified"] = True
    except Exception:
        logger.warning("Could not tell whether a 402 is an unverified email", exc_info=True)
    return HTTPException(status_code=402, detail=detail)


def _refuse_missing_account(exc: Exception) -> None:
    """Raise 403 when a ledger write failed because the ``users`` row is gone.

    The ledger tables reference ``users(id)``, so a deleted account's write
    fails on that foreign key. The ledger fail-open above is for outages; it
    let a deleted account run unbilled (audit-remediation-2 BIL-18).
    """
    import asyncpg

    if isinstance(exc, asyncpg.exceptions.ForeignKeyViolationError):
        raise HTTPException(status_code=403, detail="Account not found.") from exc


async def require_credits_if_authenticated(
    user: User | None = Depends(deps.get_optional_user),
) -> None:
    """Credit gate that only applies to authenticated callers."""
    if user is None:
        return None
    await require_credits(user)
    return None


async def reserve_or_402(
    *,
    user_id: str | None,
    preset: str,
    problem: str,
    reference_id: str,
) -> int:
    """Reserve a run's estimated cost, translating a shortfall into a 402.

    The single call site every route uses before constructing its streaming
    response -- reservation has to happen here, not inside the generator
    body, because a generator that's already started can't turn into a 402:
    the response has already begun.

    Returns 0 for anonymous callers (nothing to reserve) or when persistence
    isn't configured outside production (same in-memory fallback every other
    credit operation uses).
    """
    if user_id is None:
        return 0
    if not deps._persistence_is_configured() and settings.ENVIRONMENT != "production":
        return 0
    deps._require_persistence("Credits")

    from reasoner.api.run_observability import CreditSink
    from reasoner.application.services.run_metering import reserve_run_budget
    from reasoner.domain.credits import InsufficientCreditsError

    try:
        return await reserve_run_budget(
            user_id=user_id,
            preset=preset,
            problem=problem,
            reference_id=reference_id,
            sink=CreditSink(),
        )
    except InsufficientCreditsError as exc:
        raise await insufficient_credits(
            user_id,
            "Your credit balance can't cover this run's estimated cost.",
            required=exc.required,
            available=exc.available,
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        _refuse_missing_account(exc)
        # Fail closed, same as require_credits: no reservation, no run.
        logger.error("Credit reservation failed; refusing run", exc_info=True)
        raise HTTPException(status_code=503, detail="Credits are temporarily unavailable.") from exc

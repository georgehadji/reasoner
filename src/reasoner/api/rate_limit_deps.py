"""Per-caller rate limiting: the shared limiter and the ``check_rate_limit`` dependency."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials

# Helpers owned by ``dependencies`` are read through the module, so a test that
# patches one there reaches every caller.
from reasoner.api import dependencies as deps
from reasoner.api.client_ip import get_client_ip
from reasoner.core.settings import settings
from reasoner.domain.saas import User
from reasoner.rate_limiter import RateLimitConfig, get_rate_limiter

if TYPE_CHECKING:
    from reasoner.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

# ── Rate Limiter Singleton ──
_rate_limiter_instance: RateLimiter | None = None

def _get_rate_limiter_instance() -> RateLimiter:
    """Factory for RateLimiter instance."""
    global _rate_limiter_instance
    if _rate_limiter_instance is None:
        _rate_limiter_instance = get_rate_limiter(
            RateLimitConfig(
                requests_per_minute=settings.RATE_LIMIT_PER_MINUTE,
                requests_per_hour=settings.RATE_LIMIT_PER_HOUR,
                burst_size=settings.RATE_LIMIT_BURST,
            )
        )
    return _rate_limiter_instance


async def check_rate_limit(
    request: Request,
    user: User | None = Depends(deps.get_optional_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(deps.security),
):
    """
    Check rate limit using user_id if authenticated, otherwise IP.
    """
    rate_limiter = _get_rate_limiter_instance()

    if user is not None:
        # Authenticated user — use user_id as bucket key with tier multiplier
        client_id = f"user:{user.id}"
        user_tier = await deps.resolve_request_tier(request, user)
        try:
            allowed, info = await rate_limiter.is_allowed_for_user(client_id, tier=user_tier.value)
        except Exception as exc:
            # BUG-FIX: Fail closed on rate limiter errors instead of fail open.
            # Previously any exception (including programming bugs) allowed the request
            # through, creating a trivial bypass vector.
            logger.error("Rate limiter error: %s", exc)
            allowed = False
            info = {"limit_minute": 60, "remaining_minute": 0, "retry_after": 60}
    else:
        # Anonymous — one bucket per address. Mixing in the User-Agent let a
        # caller rotate it for a fresh bucket (audit-remediation-2 BIL-17).
        client_id = f"ip:{get_client_ip(request)}"
        try:
            allowed, info = await rate_limiter.is_allowed(client_id)
        except Exception as exc:
            # BUG-FIX: Fail closed on rate limiter errors instead of fail open.
            logger.error("Rate limiter error: %s", exc)
            allowed = False
            info = {"limit_minute": 60, "remaining_minute": 0, "retry_after": 60}

    request.state.rate_limit_info = info

    if not allowed and info.get("reason") == "rate_limiter_unavailable":
        from reasoner.core.constants_limits import RATE_LIMIT_FAIL_OPEN_PATHS

        # Fail closed, except where denying does harm: a user must be able to cancel a
        # run that is spending their credits, and a denied health probe reports the
        # whole service down (audit 8 WS5-6). They go through undelayed, and still
        # cost nothing the limiter could count.
        if request.url.path.startswith(RATE_LIMIT_FAIL_OPEN_PATHS):
            allowed = True

    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Rate limit exceeded",
                "retry_after": int(info.get("retry_after") or 60),
                "limit_minute": info.get("limit_minute"),
                "remaining_minute": info.get("remaining_minute", 0),
            },
            headers={
                "Retry-After": str(int(info.get("retry_after") or 60)),
                "X-RateLimit-Limit": str(info.get("limit_minute")),
                "X-RateLimit-Remaining": str(info.get("remaining_minute", 0)),
            },
        )
    return True

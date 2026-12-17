"""
FastAPI Dependency Injectors for SaaS Auth.

These functions are used as FastAPI Depends() callables.
They resolve authentication and authorization without
polluting route handlers with auth logic.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from reasoner.application.services.api_key_service import ApiKeyService


from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from reasoner.api.client_ip import get_client_ip
from reasoner.api.service_providers import (  # noqa: F401  (moved from here; re-exported)
    get_event_bus,
    get_event_store,
    get_pipeline_service,
    get_preset_service,
    get_search_service,
    get_watermark_service,
)
from reasoner.api.user_provisioning import (  # noqa: F401  (moved from here; re-exported)
    _PROVISION_CACHE_MAX,
    PROVISION_CACHE_TTL_SECONDS,
    _get_provision_pool,
    _provisioned_user_ids,
    forget_provisioned_user,
)
from reasoner.core.ports.auth_port import AuthPort
from reasoner.core.settings import settings
from reasoner.domain.api_keys import key_allows, looks_like_api_key
from reasoner.domain.auth import AuthenticationError
from reasoner.domain.saas import SubscriptionTier, User
from reasoner.infrastructure.auth import get_auth_adapter
from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

logger = logging.getLogger(__name__)


security = HTTPBearer(auto_error=False)

# Clock for the provisioning-cache TTL; tests patch it on this module.
_monotonic = time.monotonic


#: The route a half-finished account deletion is resumed through (SM-M7).
ACCOUNT_DELETE_PATH = "/api/account/delete"


def _resumes_deletion(request: Request) -> bool:
    return getattr(request.scope.get("route"), "path", None) == ACCOUNT_DELETE_PATH


async def account_is_deleted(user_id: str) -> bool:
    """True when the account has an ``account_deletion_log`` row, in any status.

    For credentials that outlive the HTTP request that minted them (a WebSocket
    ticket). Raises when the lookup fails: the caller must fail closed, as
    :func:`_ensure_user_in_db` does. With no database configured outside
    production there is nothing to look up.
    """
    if not _persistence_is_configured() and settings.ENVIRONMENT != "production":
        return False
    pool = await _get_provision_pool()
    status = await pool.fetchval(
        "SELECT status FROM account_deletion_log WHERE user_id = $1 LIMIT 1", str(user_id),
    )
    return bool(status)


async def _ensure_user_in_db(user: User, *, resume_deletion: bool = False) -> None:
    """Ensure OAuth user has a row in the local users table.

    Idempotent upsert — safe to call on every request. Uses an in-memory
    cache to avoid redundant DB writes for already-provisioned users.

    A deleted account is refused with 403 and never re-created: its JWT can
    outlive the deletion, and the old upsert brought its ``users`` row back.
    ``resume_deletion`` lets the delete route through for a deletion that is not
    finished (requested, erasing, partial), so a repeat DELETE can complete it;
    that path still never provisions the user.
    """
    seen = _provisioned_user_ids.get(user.id)
    if seen is not None and _monotonic() - seen < PROVISION_CACHE_TTL_SECONDS:
        return
    # Same rule as account_is_deleted: with no database outside production there
    # is no account table to check or provision, and every JWT request got a 503.
    if not _persistence_is_configured() and settings.ENVIRONMENT != "production":
        return
    import asyncpg

    # Fail closed: an unanswered lookup must not let a deleted account through.
    try:
        pool = await _get_provision_pool()
        deleted = await pool.fetchval(
            "SELECT status FROM account_deletion_log WHERE user_id = $1 LIMIT 1", str(user.id),
        )
    except Exception as exc:
        logger.warning("Deleted-account check failed for %s: %s", user.id, exc)
        raise HTTPException(status_code=503, detail="Account status unavailable") from exc
    if deleted:
        from reasoner.application.services.data_eraser import ERASE_RETRYABLE

        if resume_deletion and deleted in ERASE_RETRYABLE:
            return
        forget_provisioned_user(user.id)
        raise HTTPException(status_code=403, detail="This account has been deleted.")
    try:
        await pool.execute(
            """
            INSERT INTO users
                (id, email, display_name, auth_provider, avatar_url, email_verified, last_login_at)
            VALUES ($1, $2, $3, $4, $5, $6, NOW())
            ON CONFLICT (id) DO UPDATE SET
                email = EXCLUDED.email,
                display_name = EXCLUDED.display_name,
                auth_provider = EXCLUDED.auth_provider,
                avatar_url = EXCLUDED.avatar_url,
                email_verified = EXCLUDED.email_verified,
                last_login_at = NOW()
            """,
            str(user.id),
            user.email,
            user.display_name,
            user.auth_provider,
            user.avatar_url,
            # A mirror of the provider's flag; gates read User.email_verified, not this.
            user.email_verified,
        )
        _provisioned_user_ids[user.id] = _monotonic()
        _provisioned_user_ids.move_to_end(user.id)
        while len(_provisioned_user_ids) > _PROVISION_CACHE_MAX:
            _provisioned_user_ids.popitem(last=False)
    except HTTPException:
        raise
    except asyncpg.UniqueViolationError as exc:
        # users.email is UNIQUE: another account owns this address (or the
        # provider sent none). Continuing leaves no users row, so credits 403
        # and key creation fails on its FK.
        logger.warning("User provisioning email clash for %s: %s", user.id, exc)
        raise HTTPException(
            status_code=409,
            detail={
                "error": "This email address is already registered to another account.",
                "code": "email_conflict",
            },
        ) from exc
    except Exception as exc:
        # Log but don't fail the request — auth already succeeded
        logger.warning("User provisioning failed for %s: %s", user.id, exc)


_BASE64URL_RE = re.compile(r'^[A-Za-z0-9_-]+$')


def _looks_like_jwt(token: str) -> bool:
    """Heuristic: JWTs have exactly 2 dots separating 3 base64url segments."""
    if token.count(".") != 2:
        return False
    parts = token.split(".")
    if any(len(p) == 0 for p in parts):
        return False
    if not all(_BASE64URL_RE.match(p) for p in parts):
        return False
    # Additional safety: header should decode to reasonable length
    if len(parts[0]) < 4:
        return False
    return True


async def _load_user_by_id(user_id: UUID) -> User | None:
    """Load a canonical User from the local users table.

    Used by the API-key path, which authenticates against a stored key hash and
    therefore has no identity provider payload to build a User from. None means
    no such user; a failed lookup raises, so callers can tell the two apart.
    """
    pool = await _get_provision_pool()
    row = await pool.fetchrow(
        "SELECT id, email, display_name, auth_provider, avatar_url, created_at, "
        "email_verified FROM users WHERE id = $1",
        user_id,
    )
    if row is None:
        return None
    created_at = row["created_at"]
    return User(
        id=row["id"] if isinstance(row["id"], UUID) else UUID(str(row["id"])),
        email=row["email"],
        display_name=row["display_name"],
        auth_provider=row["auth_provider"],
        avatar_url=row["avatar_url"],
        # The row mirrors the provider's flag (step 2 of the email-verification
        # plan); an API key caller has no provider payload, so the row is all there is.
        email_verified=bool(row["email_verified"]),
        **({"created_at": created_at} if created_at is not None else {}),
    )


async def _resolve_api_key(token: str) -> User:
    """Resolve a Reasoner API key (rsn_*) to its owning user.

    The key's scopes are attached to the returned User. Routes enforce them
    through ``require_key_scope``. Attaching them alone limits nothing.
    """
    service = _get_api_key_service()
    record = await service.authenticate(token)
    if record is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or revoked API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        owner = await _load_user_by_id(record.user_id)
    except Exception as exc:
        # A database blip, not a revoked key: a 401 told a valid key's client to drop it.
        logger.warning("User lookup failed for key owner %s: %s", record.user_id, exc)
        raise HTTPException(status_code=503, detail="Account status unavailable") from exc
    if owner is None:
        # The key outlived its owner (deleted account) — treat as revoked.
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")
    # Erasure removes the keys and the users row last, and a PARTIAL erase may
    # never remove them: from the first deletion-log row the key is refused, as
    # a JWT is. Fail closed when the lookup fails.
    try:
        deleted = await account_is_deleted(owner.id)
    except Exception as exc:
        logger.warning("Deleted-account check failed for key owner %s: %s", owner.id, exc)
        raise HTTPException(status_code=503, detail="Account status unavailable") from exc
    if deleted:
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")

    return User(
        id=owner.id,
        email=owner.email,
        display_name=owner.display_name,
        scopes=set(record.scopes),
        auth_provider="api_key",
        avatar_url=owner.avatar_url,
        api_key_id=record.id,
        created_at=owner.created_at,
        email_verified=owner.email_verified,
    )


# A token the auth provider must check costs a blocking call on a small thread pool,
# and the per-address limit in check_rate_limit runs only after authentication, so
# forged tokens rotated from one address queued a call each (defect audit D20).
# Only provider round trips count: a cached token never touches this bucket.
_token_check_limiter = RateLimiter(
    RateLimitConfig(requests_per_minute=30, requests_per_hour=600, burst_size=20)
)


async def _throttle_token_check(adapter: AuthPort, token: str, request: Request | None) -> None:
    answers_locally = getattr(adapter, "answers_locally", None)
    if request is None or answers_locally is None or answers_locally(token):
        return
    client_ip = get_client_ip(request)
    allowed, info = await _token_check_limiter.is_allowed(f"tokencheck:ip:{client_ip}")
    if not allowed:
        retry_after = str(int(info.get("retry_after") or 60))
        # Fail-closed with the limiter's store down refuses every caller: say so rather
        # than blame this address's request rate.
        unavailable = info.get("reason") == "rate_limiter_unavailable"
        raise HTTPException(
            status_code=429,
            detail=(
                "Sign-in checks are briefly unavailable"
                if unavailable
                else "Too many sign-in attempts from this address"
            ),
            headers={"Retry-After": retry_after},
        )


async def _resolve_auth_token(token: str, request: Request | None = None) -> User:
    """
    Unified token resolution.

    Strategy:
    1. If token is a Reasoner API key (rsn_*) → route to ApiKeyService
    2. Else if token looks like JWT → route to AuthPort (Supabase/Local)
    3. Else → reject

    ``request`` throttles provider round trips per client address; without it, none.
    """
    if looks_like_api_key(token):
        return await _resolve_api_key(token)

    if _looks_like_jwt(token):
        adapter: AuthPort = get_auth_adapter()
        await _throttle_token_check(adapter, token, request)
        user = await adapter.authenticate(token)
        # Interactive login only: an API key never resolves here, so no key can
        # carry admin (SEC-6).
        from dataclasses import replace

        from reasoner.domain.api_keys import admin_scopes

        extra = admin_scopes(user.id, settings.ADMIN_USER_IDS)
        return replace(user, scopes=set(user.scopes) | extra) if extra else user

    raise HTTPException(
        status_code=401,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> User:
    """
    Require valid authentication (JWT or rsn_ API key).

    Raises HTTPException 401 if missing or invalid.
    Stores resolved user in request.state for audit middleware.
    """
    if not credentials:
        raise HTTPException(
            status_code=401,
            detail="Missing authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # check_rate_limit (via get_optional_user) may have resolved it already.
    if (resolved := getattr(request.state, "user", None)) is not None:
        return resolved

    is_api_key = looks_like_api_key(credentials.credentials)
    try:
        user = await _resolve_auth_token(credentials.credentials, request)
        # API keys resolve from an existing users row, so re-provisioning would
        # only risk overwriting the real profile with key-derived placeholders.
        if not is_api_key:
            await _ensure_user_in_db(user, resume_deletion=_resumes_deletion(request))
        request.state.user = user
        request.state.auth_method = _auth_method(credentials.credentials)
        return user
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Authentication failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=401, detail="Authentication failed") from exc


async def get_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> User | None:
    """Optional authentication — returns None if no valid credentials.

    Routes that only personalise (health, gate, neuro owner) treat a failed login
    as anonymous. A billed run must not: the reason is recorded on
    ``request.state.auth_failure`` so ``admit_run`` can refuse it. "rejected" is a
    bad or revoked credential; "unavailable" is anything else, such as a database
    error while resolving a real key. No credentials sent leaves it unset.
    """
    if not credentials:
        return None
    if (resolved := getattr(request.state, "user", None)) is not None:
        return resolved
    is_api_key = looks_like_api_key(credentials.credentials)
    try:
        user = await _resolve_auth_token(credentials.credentials, request)
        if not is_api_key:
            await _ensure_user_in_db(user)
        request.state.user = user
        request.state.auth_method = _auth_method(credentials.credentials)
        return user
    except (HTTPException, AuthenticationError) as exc:
        # A 503 from the account check is a database blip, not a bad credential:
        # answering 401 would tell a valid session to sign out.
        request.state.auth_failure = (
            "unavailable" if getattr(exc, "status_code", 401) >= 500 else "rejected"
        )
        return None
    except Exception:
        logger.warning("Optional authentication unavailable", exc_info=True)
        request.state.auth_failure = "unavailable"
        return None


#: Resolved through a bearer secret (rsn_ key): scopes apply.
KEY_AUTH_METHODS = frozenset({"api_key"})


def _auth_method(token: str) -> str:
    """How a bearer token authenticated: ``api_key`` or ``bearer`` (JWT)."""
    if looks_like_api_key(token):
        return "api_key"
    return "bearer"


def require_key_scope(scope: str):
    """Route guard: an rsn_ key caller must hold ``scope``. Returns the user.

    Session and JWT callers always pass, because scopes only narrow what a key
    may do. Before this guard, scopes were attached to the User and never read,
    so a default read-only key could mint keys and erase the account
    (docs/plans/audit-remediation-2026-10-20.md SEC-2).
    """

    async def guard(request: Request, user: User = Depends(get_current_user)) -> User:
        enforce_key_scope(request, user, scope)
        return user

    return guard


def enforce_key_scope(request: Request, user: Any, scope: str) -> None:
    """403 if *user* came in on an rsn_ key that lacks *scope*; anyone else passes."""
    if getattr(request.state, "auth_method", None) in KEY_AUTH_METHODS and not key_allows(
        user.scopes, scope
    ):
        raise HTTPException(status_code=403, detail=f"API key lacks the '{scope}' scope")


async def require_admin_scope(user: User = Depends(get_current_user)) -> User:
    """Route guard: the caller must hold the admin scope. Returns the user."""
    from reasoner.domain.auth import Scope

    if Scope.ADMIN.value not in user.scopes:
        raise HTTPException(status_code=403, detail="Admin scope required")
    return user


async def require_auth_if_legacy_disabled(
    user: User | None = Depends(get_optional_user),
) -> User | None:
    """Require a principal for metered routes unless legacy access is enabled.

    This is the dependency form of the compatibility gate used by the legacy
    pipeline endpoint.  Keeping it in the shared dependency module prevents
    chargeable routes from accidentally implementing different auth semantics.
    """
    if user is None and not settings.ALLOW_ANONYMOUS_RUNS:
        raise HTTPException(
            status_code=401,
            detail=(
                "Authentication required. Sign in, or set ALLOW_ANONYMOUS_RUNS=true "
                "to allow anonymous runs."
            ),
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def resolve_request_tier(request: Request | None, user: User) -> SubscriptionTier:
    """The caller's entitled tier, resolved at most once per request.

    The rate limiter, quota check, preset gate and run metering all need the tier
    and run on the same request; each lookup is bounded but not free (a cold cache
    plus a slow Postgres costs up to the lookup timeout), so the first result is
    kept on request.state. Falls back to FREE on every uncertain path.
    """
    state = getattr(request, "state", None)
    cached = getattr(state, "subscription_tier_cache", None)
    if isinstance(cached, tuple) and cached[0] == str(user.id):
        return cached[1]
    tier = await _resolve_user_tier(str(user.id))
    if state is not None:
        state.subscription_tier_cache = (str(user.id), tier)
    return tier


async def run_tier_label(user: User | None, request: Request | None = None) -> str:
    """Tier label for a run's log context and Prometheus query counter.

    Reuses the tier already resolved for this request (rate limit / quota), so a
    run does not repeat the subscription lookup.
    """
    if user is None:
        return "anonymous"
    return (await resolve_request_tier(request, user)).value


async def close_tier_lookup() -> None:
    """Close the shared Postgres pool behind every adapter (app shutdown)."""
    try:
        from reasoner.infrastructure.persistence.pg_pool import close_shared_pools

        await close_shared_pools()
    except Exception as exc:
        logger.warning("Shared Postgres pool close failed: %s", exc)


# ── API Key Service Singleton ──
_api_key_service: ApiKeyService | None = None


def _persistence_is_configured() -> bool:
    """Whether a real Postgres DSN is available for SaaS persistence."""
    return bool(settings.DATABASE_URL and "postgres" in settings.DATABASE_URL)


def _require_persistence(feature: str) -> None:
    """Fail closed in production when SaaS persistence is unavailable.

    Falling back to in-memory storage in production would hand out free usage
    and lose keys on restart, so it is only allowed outside production.
    """
    if not _persistence_is_configured() and settings.ENVIRONMENT == "production":
        raise HTTPException(
            status_code=503,
            detail=f"{feature} is unavailable: database not configured.",
        )


def _get_api_key_service() -> ApiKeyService:
    """Factory for ApiKeyService, backed by Postgres when configured."""
    global _api_key_service
    if _api_key_service is None:
        from reasoner.application.services.api_key_service import ApiKeyService

        if _persistence_is_configured():
            from reasoner.infrastructure.persistence.api_key_repo_postgres import (
                PostgresApiKeyRepository,
            )
            dsn = settings.DATABASE_URL.replace("+asyncpg", "")
            repo = PostgresApiKeyRepository(dsn)
        else:
            from reasoner.infrastructure.persistence.api_key_repo_memory import (
                InMemoryApiKeyRepository,
            )
            logger.warning(
                "DATABASE_URL not configured — API keys are using in-process storage "
                "and will not survive a restart."
            )
            repo = InMemoryApiKeyRepository()
        _api_key_service = ApiKeyService(repo)
    return _api_key_service


# ── Tier Entitlement ──
# Tier resolution lives in the application layer because the pipeline
# executor needs it too, not just HTTP dependencies. This is a re-export so
# both paths share one definition of what entitles a user to a tier.
from reasoner.application.services.spend_limit_service import (  # noqa: E402
    resolve_user_tier as _resolve_user_tier,
)

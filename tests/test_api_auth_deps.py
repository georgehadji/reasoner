"""Tests for authentication and authorization FastAPI dependencies."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from reasoner.api.auth_deps import require_csrf
from reasoner.api.rate_limit_deps import _get_rate_limiter_instance, check_rate_limit


class TestRateLimiterInstance:
    """Test rate limiter singleton factory."""

    def test_returns_same_instance(self):
        instance1 = _get_rate_limiter_instance()
        instance2 = _get_rate_limiter_instance()
        assert instance1 is instance2

    def test_has_required_methods(self):
        rate_limiter = _get_rate_limiter_instance()
        assert hasattr(rate_limiter, "is_allowed")


class TestRequireCSRF:
    """Test CSRF token validation dependency."""

    @pytest.mark.asyncio
    async def test_missing_csrf_token_raises_403(self, monkeypatch):
        from unittest.mock import MagicMock
        monkeypatch.setenv("CSRF_ENFORCE_BACKEND", "true")
        # Re-import to pick up the new env var
        from reasoner.core.settings import settings
        monkeypatch.setattr(settings, "CSRF_ENFORCE_BACKEND", True)

        request = MagicMock()
        request.headers = {}
        with pytest.raises(HTTPException) as exc_info:
            await require_csrf(request)
        assert exc_info.value.status_code == 403


VALID_KEY = "rsn_live_known-secret"
UNKNOWN_KEY = "rsn_live_unknown-secret"


class _FakeKeyService:
    def __init__(self):
        self.seen: list[str] = []

    async def authenticate(self, token):
        self.seen.append(token)
        return object() if token == VALID_KEY else None


class TestCsrfApiKeyExemption:
    """Audit 8 WS7-6: the API-key exemption is a deliberate CSRF bypass, so it
    must hold only for a key that authenticates. conftest turns enforcement
    off, so no route test reaches these branches."""

    @pytest.fixture
    def keys(self, monkeypatch):
        from reasoner.api import dependencies
        from reasoner.core.settings import settings

        monkeypatch.setattr(settings, "CSRF_ENFORCE_BACKEND", True)
        service = _FakeKeyService()
        monkeypatch.setattr(dependencies, "_api_key_service", service)
        return service

    @staticmethod
    def _request(headers, auth_method=None):
        from types import SimpleNamespace

        return SimpleNamespace(headers=headers, state=SimpleNamespace(auth_method=auth_method))

    @pytest.mark.asyncio
    async def test_valid_api_key_is_exempt(self, keys):
        request = self._request({"Authorization": f"Bearer {VALID_KEY}"})
        assert await require_csrf(request) is True
        assert keys.seen == [VALID_KEY]

    @pytest.mark.asyncio
    async def test_key_shaped_but_unknown_value_still_needs_a_token(self, keys):
        request = self._request({"Authorization": f"Bearer {UNKNOWN_KEY}"})
        with pytest.raises(HTTPException) as exc_info:
            await require_csrf(request)
        assert exc_info.value.status_code == 403
        assert keys.seen == [UNKNOWN_KEY]

    @pytest.mark.asyncio
    async def test_key_resolved_earlier_in_the_chain_is_exempt_without_a_lookup(self, keys):
        request = self._request({"Authorization": f"Bearer {VALID_KEY}"}, auth_method="api_key")
        assert await require_csrf(request) is True
        assert keys.seen == []

    @pytest.mark.asyncio
    async def test_bad_signature_is_refused(self, keys):
        from reasoner.api.csrf import generate_signed_csrf_token

        token = generate_signed_csrf_token()
        tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
        request = self._request({"X-CSRF-Token": tampered})
        with pytest.raises(HTTPException) as exc_info:
            await require_csrf(request)
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Invalid CSRF token."

        assert await require_csrf(self._request({"X-CSRF-Token": token})) is True

    @pytest.mark.asyncio
    async def test_misconfigured_verification_is_a_500(self, keys, monkeypatch):
        from reasoner.api import auth_deps

        def broken(_token):
            raise RuntimeError("CSRF_SECRET must be set")

        monkeypatch.setattr(auth_deps, "verify_csrf_token", broken)
        with pytest.raises(HTTPException) as exc_info:
            await require_csrf(self._request({"X-CSRF-Token": "anything"}))
        assert exc_info.value.status_code == 500

    def test_enforcement_without_a_secret_refuses_to_start(self, monkeypatch):
        # The real misconfiguration surfaces here, at import of api/csrf.py:
        # a missing secret must not fall back to a random one while enforcing.
        from reasoner.api import csrf
        from reasoner.core.settings import settings

        monkeypatch.setattr(settings, "CSRF_ENFORCE_BACKEND", True)
        monkeypatch.setattr(settings, "CSRF_SECRET", "")
        with pytest.raises(RuntimeError, match="CSRF_SECRET must be set"):
            csrf._get_csrf_secret()


class TestCheckRateLimit:
    """Test rate limiting dependency.

    Lives in dependencies.py, not auth_deps (docs/plans/pre-existing-fixes.md
    #3) — every route, including the auth_deps-guarded ones, now shares this
    module's rate-limiter singleton and user/credentials-aware signature.
    """

    @pytest.mark.asyncio
    async def test_rate_limit_blocks_after_threshold(self, monkeypatch):
        from unittest.mock import MagicMock

        from reasoner.api import rate_limit_deps

        request = MagicMock()
        request.headers = {"User-Agent": "test"}
        request.client.host = "127.0.0.1"

        async def reject(*args, **kwargs):
            return False, {"retry_after": 60, "limit_minute": 60, "remaining_minute": 0}

        mock_limiter = MagicMock()
        mock_limiter.is_allowed = reject
        monkeypatch.setattr(rate_limit_deps, "_rate_limiter_instance", mock_limiter)

        with pytest.raises(HTTPException) as exc_info:
            await check_rate_limit(request=request, user=None, credentials=None)
        assert exc_info.value.status_code == 429
        assert "Rate limit" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_authenticated_caller_bucketed_by_user_id(self, monkeypatch):
        """Converged behaviour: an authenticated caller on an auth_deps-guarded
        route is bucketed by user id, not IP — closing the fairness gap where
        uploads/keys/credits used to bucket authenticated users by IP while
        /api/run bucketed them by account."""
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4

        from reasoner.api import dependencies as deps_module
        from reasoner.api import rate_limit_deps
        from reasoner.domain.saas import SubscriptionTier, User

        user = User(id=uuid4(), email="test@example.com", display_name="Test", scopes=["read"])

        request = MagicMock()
        request.headers = {"User-Agent": "test"}
        request.client.host = "127.0.0.1"
        request.state = MagicMock()

        mock_limiter = MagicMock()
        mock_limiter.is_allowed_for_user = AsyncMock(
            return_value=(True, {"limit_minute": 60, "remaining_minute": 59})
        )
        mock_limiter.is_allowed = AsyncMock(side_effect=AssertionError("should not bucket by IP"))
        monkeypatch.setattr(rate_limit_deps, "_rate_limiter_instance", mock_limiter)
        monkeypatch.setattr(
            deps_module, "_resolve_user_tier",
            AsyncMock(return_value=SubscriptionTier.FREE),
        )

        result = await check_rate_limit(request=request, user=user, credentials=None)

        assert result is True
        # Resolved tier, never the old hardcoded "default".
        mock_limiter.is_allowed_for_user.assert_awaited_once_with(f"user:{user.id}", tier="free")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tier", ["free", "pro", "enterprise"])
    async def test_authenticated_caller_gets_their_real_tier_bucket(self, monkeypatch, tier):
        """Paying users were rate limited as free (tier="default" hardcoded), so
        the pro 2x / enterprise 5x multiplier never applied."""
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4

        from reasoner.api import dependencies as deps_module
        from reasoner.api import rate_limit_deps
        from reasoner.domain.saas import SubscriptionTier, User

        user = User(id=uuid4(), email="tier@example.com", display_name="T", scopes=["read"])
        request = MagicMock()
        request.headers = {"User-Agent": "test"}
        request.client.host = "127.0.0.1"
        request.state = MagicMock()

        mock_limiter = MagicMock()
        mock_limiter.is_allowed_for_user = AsyncMock(
            return_value=(True, {"limit_minute": 60, "remaining_minute": 59})
        )
        monkeypatch.setattr(rate_limit_deps, "_rate_limiter_instance", mock_limiter)
        monkeypatch.setattr(
            deps_module, "_resolve_user_tier",
            AsyncMock(return_value=SubscriptionTier(tier)),
        )

        await check_rate_limit(request=request, user=user, credentials=None)

        mock_limiter.is_allowed_for_user.assert_awaited_once_with(f"user:{user.id}", tier=tier)

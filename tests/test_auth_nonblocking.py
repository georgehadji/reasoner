"""Supabase JWT validation does not block the loop, is cached, and runs once
per request (OPS-3).

`SupabaseAuthAdapter.authenticate` made supabase-py's sync HTTPS `get_user`
call inside `async def`, uncached, and agent routes ran it twice
(check_rate_limit's get_optional_user, then get_current_user).
See docs/plans/audit-remediation-2026-10-20.md, OPS-3.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections import OrderedDict
from types import SimpleNamespace

import jwt
import pytest

from reasoner.infrastructure.auth.supabase_adapter import SupabaseAuthAdapter


class _BlockingAuth:
    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls = 0

    def get_user(self, token):
        self.calls += 1
        time.sleep(self.delay)  # supabase-py: a sync HTTPS round trip
        return SimpleNamespace(user=SimpleNamespace(
            id=str(uuid.UUID(int=1)), email="a@b.c", app_metadata={}, user_metadata={},
        ))


def _adapter(delay: float = 0.0) -> SupabaseAuthAdapter:
    adapter = SupabaseAuthAdapter.__new__(SupabaseAuthAdapter)
    adapter._client = SimpleNamespace(auth=_BlockingAuth(delay))
    adapter._cache = OrderedDict()
    adapter._rejected = OrderedDict()
    return adapter


_ISS = "https://p.supabase.co/auth/v1"


def _token(exp_in: float, iss: str = _ISS) -> str:
    return jwt.encode(
        {"sub": "x", "iss": iss, "exp": int(time.time() + exp_in)}, "k" * 32, algorithm="HS256"
    )


@pytest.mark.asyncio
async def test_a_slow_verification_does_not_stall_the_loop():
    adapter = _adapter(delay=0.5)
    gaps: list[float] = []

    async def ticker():
        last = time.monotonic()
        for _ in range(8):
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    user, _ = await asyncio.gather(adapter.authenticate(_token(3600)), ticker())
    assert user.email == "a@b.c"
    assert max(gaps) < 0.3, f"the loop stalled for {max(gaps):.2f}s"


@pytest.mark.asyncio
async def test_a_verified_token_is_cached_but_never_past_its_exp():
    adapter = _adapter()
    auth = adapter._client.auth

    token = _token(3600)
    await adapter.authenticate(token)
    await adapter.authenticate(token)
    assert auth.calls == 1

    # A cache entry that has lapsed is re-verified. The lapse is forced below;
    # a 1s token raced the clock and expired before the second call on slow CI.
    short = _token(60)
    await adapter.authenticate(short)
    adapter._cache[hashlib.sha256(short.encode()).hexdigest()] = (time.time() - 1, None)
    await adapter.authenticate(short)
    assert auth.calls == 3, "a lapsed cache entry must be re-verified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    ["a.b.c", _token(-5), jwt.encode({"iss": _ISS}, "k" * 32)],
    ids=["garbage", "expired", "no-exp"],
)
async def test_bad_tokens_never_reach_supabase(token):
    from reasoner.domain.auth import AuthenticationError

    adapter = _adapter()
    with pytest.raises(AuthenticationError):
        await adapter.authenticate(token)
    assert adapter._client.auth.calls == 0


@pytest.mark.asyncio
async def test_a_token_supabase_rejected_is_not_asked_again():
    from reasoner.domain.auth import AuthenticationError

    adapter = _adapter()
    adapter._client.auth.get_user = lambda t: SimpleNamespace(user=None)
    calls = []
    orig = adapter._verify

    async def counted(t):
        calls.append(t)
        return await orig(t)

    adapter._verify = counted
    token = _token(3600)
    for _ in range(3):
        with pytest.raises(AuthenticationError):
            await adapter.authenticate(token)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_request_authenticates_once(monkeypatch):
    from fastapi.security import HTTPAuthorizationCredentials
    from starlette.requests import Request

    from reasoner.api import dependencies
    from reasoner.domain.saas import User

    calls = []

    async def _resolve(token, request=None):
        calls.append(token)
        return User(id=uuid.uuid4(), email="a@b.c")

    async def _no_db(user):
        return None

    monkeypatch.setattr(dependencies, "_resolve_auth_token", _resolve)
    monkeypatch.setattr(dependencies, "_ensure_user_in_db", _no_db)
    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/"})
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="a.b.c")

    first = await dependencies.get_optional_user(request, creds)
    second = await dependencies.get_current_user(request, creds)
    assert second is first
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_rotating_forged_tokens_from_one_address_are_throttled(monkeypatch):
    """Each fresh token cost a Supabase call on a 4-thread pool, and the per-address
    limit applied only after authentication (defect audit D20)."""
    from fastapi import HTTPException

    from reasoner.api import dependencies
    from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

    adapter = _adapter()
    monkeypatch.setattr(dependencies, "get_auth_adapter", lambda: adapter)
    monkeypatch.setattr(
        dependencies, "_token_check_limiter",
        RateLimiter(RateLimitConfig(requests_per_minute=3, requests_per_hour=3, burst_size=3)),
    )
    # A distinct exp per token: within one second _token(3600) repeats itself, and
    # a repeat is a cache hit that rightly skips the throttle.
    for i in range(3):
        await dependencies._resolve_auth_token(_token(3600 + i), _from("9.9.9.9"))
    with pytest.raises(HTTPException) as exc:
        await dependencies._resolve_auth_token(_token(3610), _from("9.9.9.9"))

    assert exc.value.status_code == 429
    assert adapter._client.auth.calls == 3
    # Another address is not held back.
    verified = _token(7200)
    await dependencies._resolve_auth_token(verified, _from("8.8.8.8"))
    # Nor is a token already verified, even from the throttled address.
    for _ in range(5):
        await dependencies._resolve_auth_token(verified, _from("9.9.9.9"))
    assert adapter._client.auth.calls == 4


def _from(ip: str, token: str | None = None):
    from starlette.requests import Request

    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "headers": headers, "client": (ip, 1)})


@pytest.mark.asyncio
async def test_mcp_http_calls_share_the_per_address_throttle(monkeypatch):
    """resolve_caller passed no request, so forged tokens rotated against the hosted
    /mcp endpoint each reached the provider unthrottled."""
    from unittest.mock import AsyncMock

    from reasoner.api import dependencies
    from reasoner.api.mcp import context as mctx
    from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

    adapter = _adapter()
    monkeypatch.setattr(dependencies, "get_auth_adapter", lambda: adapter)
    monkeypatch.setattr(dependencies, "_ensure_user_in_db", AsyncMock())
    monkeypatch.setattr(
        dependencies, "_token_check_limiter",
        RateLimiter(RateLimitConfig(requests_per_minute=2, requests_per_hour=2, burst_size=2)),
    )

    def ctx(token: str):
        return SimpleNamespace(request_context=SimpleNamespace(request=_from("7.7.7.7", token)))

    for i in range(2):
        await mctx.resolve_caller(ctx(_token(3600 + i)))
    # MCP carries no headers, so the wait HTTP sends as Retry-After is in the message.
    with pytest.raises(mctx.McpAuthError, match=r"Too many sign-in attempts.*retry after \d+s"):
        await mctx.resolve_caller(ctx(_token(3610)))
    assert adapter._client.auth.calls == 2


@pytest.mark.asyncio
async def test_mcp_stdio_calls_are_not_throttled(monkeypatch):
    """stdio has no request and one local caller: a per-address limit has no address."""
    from unittest.mock import AsyncMock

    from reasoner.api import dependencies
    from reasoner.api.mcp import context as mctx
    from reasoner.infrastructure.rate_limiter import RateLimitConfig, RateLimiter

    adapter = _adapter()
    monkeypatch.setattr(dependencies, "get_auth_adapter", lambda: adapter)
    monkeypatch.setattr(dependencies, "_ensure_user_in_db", AsyncMock())
    monkeypatch.setattr(
        dependencies, "_token_check_limiter",
        RateLimiter(RateLimitConfig(requests_per_minute=2, requests_per_hour=2, burst_size=2)),
    )
    stdio = SimpleNamespace(
        request_context=SimpleNamespace(request=None),
        mcp_server=SimpleNamespace(reasoner_stdio=True),
    )
    for i in range(4):
        monkeypatch.setenv("REASONER_API_KEY", _token(3600 + i))
        await mctx.resolve_caller(stdio)
    assert adapter._client.auth.calls == 4


@pytest.mark.asyncio
async def test_a_down_limiter_does_not_blame_the_address(monkeypatch):
    """Fail-closed refuses everyone while the limiter's store is down; the message
    must not claim this address made too many attempts."""
    from fastapi import HTTPException

    from reasoner.api import dependencies

    class _Down:
        async def is_allowed(self, key):
            return False, {"retry_after": None, "reason": "rate_limiter_unavailable"}

    adapter = _adapter()
    monkeypatch.setattr(dependencies, "get_auth_adapter", lambda: adapter)
    monkeypatch.setattr(dependencies, "_token_check_limiter", _Down())
    with pytest.raises(HTTPException) as exc:
        await dependencies._resolve_auth_token(_token(3600), _from("6.6.6.6"))
    assert exc.value.status_code == 429
    assert exc.value.detail == "Sign-in checks are briefly unavailable"
    assert adapter._client.auth.calls == 0


def test_only_a_provider_round_trip_counts():
    adapter = _adapter()
    assert adapter.answers_locally("not-a-jwt") is True
    assert adapter.answers_locally(_token(-10)) is True  # expired: refused locally
    assert adapter.answers_locally(_token(3600)) is False


@pytest.mark.asyncio
async def test_concurrent_requests_with_one_token_verify_once():
    adapter = _adapter(delay=0.2)
    token = _token(3600)
    users = await asyncio.gather(*(adapter.authenticate(token) for _ in range(20)))
    assert adapter._client.auth.calls == 1
    assert {u.email for u in users} == {"a@b.c"}
    assert adapter.__dict__["_flights"] == {}, "a finished flight must not linger"


@pytest.mark.asyncio
async def test_a_cancelled_waiter_does_not_cancel_the_shared_verify():
    adapter = _adapter(delay=0.3)
    token = _token(3600)
    first = asyncio.ensure_future(adapter.authenticate(token))
    second = asyncio.ensure_future(adapter.authenticate(token))
    await asyncio.sleep(0.05)
    first.cancel()
    user = await second
    assert user.email == "a@b.c"
    assert adapter._client.auth.calls == 1


@pytest.mark.asyncio
async def test_a_hung_provider_times_out_as_an_outage_not_a_rejection(monkeypatch):
    from reasoner.domain.auth import AuthenticationError
    from reasoner.infrastructure.auth import supabase_adapter

    monkeypatch.setattr(supabase_adapter, "AUTH_VERIFY_TIMEOUT_SECONDS", 0.1)
    adapter = _adapter(delay=0.5)
    with pytest.raises(AuthenticationError) as exc:
        await adapter.authenticate(_token(3600))
    assert exc.value.rejected is False
    assert not adapter._rejected, "an outage must not blacklist the token"

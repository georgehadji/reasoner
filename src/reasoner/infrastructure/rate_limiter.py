"""
Production-Ready Rate Limiter
Token bucket algorithm with Redis-like sliding window.

ARCHITECTURAL NOTE:
    This implementation stores all state in-memory. In a multi-worker or
    horizontally-scaled deployment each process maintains its own token
    buckets, which means a client can bypass limits by hitting different
    workers. Set RATE_LIMITER_MODE to a shared backend (e.g., 'redis')
    or place a reverse-proxy rate limiter in front of the application
    for production multi-instance deployments.
"""

from __future__ import annotations

import asyncio
import logging
import math  # Added math for ceil in Lua script error fallback
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any

from reasoner.core.ports.clock import Clock, SystemClock

logger = logging.getLogger(__name__)

import valkey.asyncio as aioredis

from reasoner.core.constants import (  # Imported MAX_RATE_LIMIT_BUCKETS
    MAX_RATE_LIMIT_BUCKETS,
    RATE_LIMITER_FAILURES_BEFORE_COOLDOWN,
    RATE_LIMITER_REDIS_RETRY_SECONDS,
)
from reasoner.core.degrade import degraded
from reasoner.core.settings import settings
from reasoner.infrastructure.valkey.client import get_valkey_pool

_REDIS_RATE_LIMITER_ENABLED = settings.RATE_LIMITER_MODE.lower() in ("redis", "valkey")

try:
    from reasoner.metrics import REASONER_RATE_LIMIT_REJECTED
    _METRICS_AVAILABLE = True
except Exception:
    _METRICS_AVAILABLE = False


@dataclass
class RateLimitConfig:
    """Rate limit configuration."""
    requests_per_minute: int = 60
    requests_per_hour: int = 1000
    burst_size: int = 10  # Allow short bursts


@dataclass
class ClientBucket:
    """Token bucket for a client."""
    tokens: float = field(default=0.0)
    last_update: float = field(default_factory=time.monotonic)
    requests_minute: int = 0
    requests_hour: int = 0
    minute_window_start: float = field(default_factory=time.monotonic)
    hour_window_start: float = field(default_factory=time.monotonic)


class RateLimiter:
    """
    Production rate limiter with multiple algorithms.
    
    Features:
    - Token bucket for smooth rate limiting
    - Sliding window for accurate per-minute/hour limits
    - Per-client tracking
    - Async-safe
    """

    # MAX_RATE_LIMIT_BUCKETS is now imported at the top
    _MAX_BUCKETS: int = MAX_RATE_LIMIT_BUCKETS

    def __init__(self, config: RateLimitConfig | None = None, clock: Clock | None = None):
        self.config = config or RateLimitConfig()
        self._clock: Clock = clock or SystemClock()
        self._redis_client: aioredis.Redis | None = None
        self._redis_script: Any = None
        self._redis_available: bool = False
        # Cooldown re-probe (the RunStateManager._should_try_redis pattern):
        # one Redis error used to latch _redis_available off for the life of
        # the process, and fail_closed then denied every request.
        self._redis_last_fail: float = 0.0
        # Calls in a row that failed even after a retry; success resets it.
        self._redis_failures: int = 0

        is_production = settings.ENVIRONMENT == "production"

        if _REDIS_RATE_LIMITER_ENABLED:
            try:
                # VALKEY_URL first, like the startup probe; get_redis() read
                # only REDIS_URL, so the two could point at different servers.
                self._redis_client = get_valkey_pool()
                script_dir = os.path.join(os.path.dirname(__file__), "redis", "scripts")
                script_path = os.path.join(script_dir, "rate_limit.lua")
                if not os.path.isfile(script_path):
                    raise FileNotFoundError(
                        f"Lua rate-limit script not found at {script_path}. "
                        "Check that src/reasoner/infrastructure/redis/scripts/rate_limit.lua exists."
                    )
                with open(script_path, encoding="utf-8") as f:
                    lua_script_content = f.read()
                self._redis_script = self._redis_client.register_script(lua_script_content)
                self._redis_available = True
            except Exception as e:
                error_msg = f"Failed to connect to Redis or load script for rate limiter: {e}"
                if is_production:
                    logger.critical(f"CRITICAL: {error_msg} Failing application startup.")
                    raise RuntimeError(f"Critical rate limiter error: {error_msg}") from e
                else:
                    self._redis_available = False
        else:
            if is_production:
                logger.critical("CRITICAL: RATE_LIMITER_MODE is 'memory' in production. This is unsafe. Failing application startup.")
                raise RuntimeError("Unsafe rate limiter configuration: RATE_LIMITER_MODE=memory in production.")

        # In-memory fallback (always initialized, even if Redis is primary)
        self._buckets: dict[str, ClientBucket] = defaultdict(ClientBucket)
        self._fallback_lock = asyncio.Lock()

    async def _execute_redis_script(
        self,
        client_id: str,
        refill_rate: float,
        burst_capacity: float,
        requests_per_minute: int,
        requests_per_hour: int,
        requested_tokens: int = 1,
    ) -> tuple[bool, dict[str, Any]]:
        if self._redis_client is None or self._redis_script is None:
            raise ConnectionError("Redis rate limiter not available.")
        if (
            not self._redis_available
            and self._clock.monotonic() - self._redis_last_fail < RATE_LIMITER_REDIS_RETRY_SECONDS
        ):
            raise ConnectionError("Redis rate limiter cooling down after a failure.")

        current_time_ms = int(time.time() * 1000)
        token_bucket_key = f"rate_limit:{client_id}:tokens"
        minute_window_key = f"rate_limit:{client_id}:minute"
        hour_window_key = f"rate_limit:{client_id}:hour"

        try:
            # KEYS: token_bucket_key, minute_window_key, hour_window_key
            # ARGV: current_time_ms, refill_rate, burst_capacity, requests_per_minute, requests_per_hour, requested_tokens
            # One retry first: a dropped connection or a pool that was briefly full is
            # not an outage. Worst case, a reply lost after the script ran counts
            # that one request twice.
            try:
                result = await self._run_script(
                    token_bucket_key, minute_window_key, hour_window_key, current_time_ms,
                    refill_rate, burst_capacity, requests_per_minute, requests_per_hour,
                    requested_tokens,
                )
            except Exception:
                result = await self._run_script(
                    token_bucket_key, minute_window_key, hour_window_key, current_time_ms,
                    refill_rate, burst_capacity, requests_per_minute, requests_per_hour,
                    requested_tokens,
                )
            self._redis_failures = 0
            if not self._redis_available:
                logger.info("Redis rate limiter recovered")
                self._redis_available = True
            # Result: [allowed (1/0), tokens_remaining, retry_after_ms, reason_code]
            allowed = bool(result[0])
            tokens_remaining = result[1]
            retry_after_ms = result[2]
            reason = result[3]

            info = {
                "limit_minute": requests_per_minute,
                "limit_hour": requests_per_hour,
                "remaining_minute": 0 if not allowed else requests_per_minute,  # v3.1: Show 0 when rejected (was always showing full limit)
                "remaining_hour": requests_per_hour, # Same as above
                "tokens_remaining": tokens_remaining,
                "retry_after": max(0, retry_after_ms / 1000.0) if retry_after_ms > 0 else None,
                "reason": reason,
            }
            return allowed, info
        except Exception as e:
            # This call fails, and the next one tries Valkey again, until
            # RATE_LIMITER_FAILURES_BEFORE_COOLDOWN calls in a row have failed:
            # then Valkey is unavailable until the cooldown ends. A re-probe that
            # fails keeps the count above the threshold, so it re-trips at once.
            self._redis_failures += 1
            if self._redis_failures >= RATE_LIMITER_FAILURES_BEFORE_COOLDOWN:
                self._redis_available = False
                self._redis_last_fail = self._clock.monotonic()
            degraded("rate_limiter.redis", None, exc=e)
            raise ConnectionError("Redis script execution failed.") from e

    async def _run_script(
        self,
        token_bucket_key: str,
        minute_window_key: str,
        hour_window_key: str,
        current_time_ms: int,
        refill_rate: float,
        burst_capacity: float,
        requests_per_minute: int,
        requests_per_hour: int,
        requested_tokens: int,
    ) -> Any:
        return await self._redis_script(
            keys=[token_bucket_key, minute_window_key, hour_window_key],
            args=[
                current_time_ms,
                refill_rate,
                burst_capacity,
                requests_per_minute,
                requests_per_hour,
                requested_tokens,
            ],
        )

    async def _in_memory_is_allowed_for_user(
        self,
        client_id: str,
        multiplier: float = 1.0,
        requested_tokens: int = 1,
    ) -> tuple[bool, dict[str, Any]]:
        # This is the original in-memory logic, simplified for the fallback.
        # It needs to be self-contained and not rely on self._lock (which is removed).
        async with self._fallback_lock:
            # BUG FIX: Use _in_memory_get_bucket so new clients start with burst_size tokens.
            # Directly accessing self._buckets[client_id] creates a ClientBucket()
            # with tokens=0.0, causing the first request from every client to be rejected.
            self._in_memory_get_bucket(client_id, multiplier)
            bucket = self._buckets[client_id]
            now = self._clock.monotonic()

            # Refill tokens (in-memory logic)
            elapsed = now - bucket.last_update
            refill_rate = (self.config.requests_per_minute * multiplier) / 60.0
            max_tokens = self.config.burst_size * multiplier
            bucket.tokens = min(max_tokens, bucket.tokens + (elapsed * refill_rate))
            bucket.last_update = now

            # Reset windows if expired (in-memory logic)
            elapsed_minutes = int((now - bucket.minute_window_start) // 60)
            if elapsed_minutes > 0:
                bucket.requests_minute = 0
                bucket.minute_window_start += elapsed_minutes * 60

            elapsed_hours = int((now - bucket.hour_window_start) // 3600)
            if elapsed_hours > 0:
                bucket.requests_hour = 0
                bucket.hour_window_start += elapsed_hours * 3600

            rpm = int(self.config.requests_per_minute * multiplier)
            rph = int(self.config.requests_per_hour * multiplier)

            info: dict = {
                "limit_minute": rpm,
                "limit_hour": rph,
                "remaining_minute": rpm - bucket.requests_minute,
                "remaining_hour": rph - bucket.requests_hour,
                "retry_after": None,
            }

            if bucket.requests_minute >= rpm:
                info["retry_after"] = 60 - (self._clock.monotonic() - bucket.minute_window_start)
                info["reason"] = "per_minute_limit_fallback"
                if _METRICS_AVAILABLE:
                    REASONER_RATE_LIMIT_REJECTED.labels(tier="fallback").inc()
                return False, info

            if bucket.requests_hour >= rph:
                info["retry_after"] = 3600 - (self._clock.monotonic() - bucket.hour_window_start)
                info["reason"] = "per_hour_limit_fallback"
                if _METRICS_AVAILABLE:
                    REASONER_RATE_LIMIT_REJECTED.labels(tier="fallback").inc()
                return False, info

            if bucket.tokens < requested_tokens:
                tokens_needed = requested_tokens - bucket.tokens
                refill_rate = (self.config.requests_per_minute * multiplier) / 60.0
                # BUG FIX: Floor retry_after to at least 1 to prevent the confusing
                # "retry_after: 0" case that occurs when tokens refill in <1s.
                info["retry_after"] = max(1.0, tokens_needed / refill_rate)
                # BUG FIX: Show actual remaining tokens (not requests_minute) so the
                # reported remaining reflects the token bucket state, not the clean window.
                info["remaining_minute"] = int(bucket.tokens)
                info["remaining_hour"] = int(bucket.tokens)
                info["reason"] = "burst_limit_fallback"
                if _METRICS_AVAILABLE:
                    REASONER_RATE_LIMIT_REJECTED.labels(tier="fallback").inc()
                return False, info

            bucket.tokens -= requested_tokens
            bucket.requests_minute += 1
            bucket.requests_hour += 1

            info["remaining_minute"] = rpm - bucket.requests_minute
            info["remaining_hour"] = rph - bucket.requests_hour
            return True, info

    async def is_allowed(self, client_id: str) -> tuple[bool, dict[str, Any]]:
        if not _REDIS_RATE_LIMITER_ENABLED:
            # Memory mode is a choice, not an outage: fail_closed must not deny it.
            return await self._in_memory_is_allowed_for_user(client_id, 1.0, 1)
        try:
            return await self._execute_redis_script(
                client_id=client_id,
                refill_rate=self.config.requests_per_minute / 60000.0,
                burst_capacity=self.config.burst_size,
                requests_per_minute=self.config.requests_per_minute,
                requests_per_hour=self.config.requests_per_hour,
                requested_tokens=1,
            )
        except ConnectionError:
            if settings.RATE_LIMITER_REDIS_FAILURE_MODE == "fail_closed":
                logger.warning("Rate limiter Redis unavailable — denying request (fail-closed mode)")
                return False, {
                    "limit_minute": self.config.requests_per_minute,
                    "limit_hour": self.config.requests_per_hour,
                    "remaining_minute": 0,
                    "remaining_hour": 0,
                    "retry_after": None,
                    "reason": "rate_limiter_unavailable",
                }
            logger.warning("Redis unavailable, falling back to in-memory rate limiter for is_allowed.")
            from reasoner.infrastructure.metrics import REASONER_VALKEY_FALLBACK_TOTAL
            REASONER_VALKEY_FALLBACK_TOTAL.labels(subsystem="rate_limiter").inc()
            return await self._in_memory_is_allowed_for_user(client_id, 1.0, 1)

    async def is_allowed_for_user(
        self,
        client_id: str,
        tier: str = "default",
    ) -> tuple[bool, dict[str, Any]]:
        tier_multipliers = {
            "default": 1.0,
            "free": 1.0,
            "pro": 2.0,
            "enterprise": 5.0,
        }
        multiplier = tier_multipliers.get(tier, 1.0)

        # Calculate tier-specific limits
        rpm_limit = int(self.config.requests_per_minute * multiplier)
        rph_limit = int(self.config.requests_per_hour * multiplier)
        burst_cap = int(self.config.burst_size * multiplier)
        refill_rate_ms = (self.config.requests_per_minute * multiplier) / 60000.0 # tokens per ms

        if not _REDIS_RATE_LIMITER_ENABLED:
            return await self._in_memory_is_allowed_for_user(client_id, multiplier, 1)
        try:
            return await self._execute_redis_script(
                client_id=client_id,
                refill_rate=refill_rate_ms,
                burst_capacity=burst_cap,
                requests_per_minute=rpm_limit,
                requests_per_hour=rph_limit,
                requested_tokens=1,
            )
        except ConnectionError:
            if settings.RATE_LIMITER_REDIS_FAILURE_MODE == "fail_closed":
                logger.warning(
                    "Rate limiter Redis unavailable — denying request for %s tier=%s (fail-closed mode)",
                    client_id, tier,
                )
                rpm_limit = int(self.config.requests_per_minute * multiplier)
                rph_limit = int(self.config.requests_per_hour * multiplier)
                return False, {
                    "limit_minute": rpm_limit,
                    "limit_hour": rph_limit,
                    "remaining_minute": 0,
                    "remaining_hour": 0,
                    "retry_after": None,
                    "reason": "rate_limiter_unavailable",
                }
            logger.warning(
                "Redis unavailable, falling back to in-memory rate limiter for user %s (tier: %s).",
                client_id, tier,
            )
            from reasoner.infrastructure.metrics import REASONER_VALKEY_FALLBACK_TOTAL
            REASONER_VALKEY_FALLBACK_TOTAL.labels(subsystem="rate_limiter").inc()
            return await self._in_memory_is_allowed_for_user(client_id, multiplier, 1)


    def _in_memory_stats_snapshot(self, client_id: str) -> dict:
        """Read-only view of a client's in-memory bucket.

        get_client_stats() is observability: it must never mutate the state
        is_allowed() enforces against. _in_memory_get_bucket() would, twice
        over -- it *creates* a bucket for an unknown client_id and, once
        _MAX_BUCKETS is reached, evicts next(iter(self._buckets)) to make
        room. Polling stats for ids that never sent a request therefore used
        to fill the table and drop real clients' buckets, handing them back a
        full burst: a stats endpoint doubling as a rate-limit reset.

        So: look up the bucket, never insert one, and project it onto a
        detached copy so the shared refill/window helpers can be reused
        without writing through to the live bucket. An unknown client has no
        consumption on record, which is what a fresh bucket would report.
        """
        bucket = self._buckets.get(client_id)
        snapshot = replace(bucket) if bucket is not None else ClientBucket(
            tokens=float(self.config.burst_size)
        )
        if bucket is not None:
            self._in_memory_refill_tokens(snapshot, 1.0)
            self._in_memory_reset_windows_if_needed(snapshot)
        return {
            "tokens": snapshot.tokens,
            "requests_minute": snapshot.requests_minute,
            "requests_hour": snapshot.requests_hour,
            "limit_minute": self.config.requests_per_minute,
            "limit_hour": self.config.requests_per_hour,
        }

    async def get_client_stats(self, client_id: str) -> dict:
        if not self._redis_available or self._redis_client is None:
            # Redis is not in play at all: is_allowed() enforces against the
            # in-memory buckets, so reporting them is an authoritative read.
            return self._in_memory_stats_snapshot(client_id)

        token_bucket_key = f"rate_limit:{client_id}:tokens"
        minute_window_key = f"rate_limit:{client_id}:minute"
        hour_window_key = f"rate_limit:{client_id}:hour"
        current_time_ms = int(time.time() * 1000)

        try:
            # Re-run refill logic to get current token count without consuming
            bucket_info = await self._redis_client.hmget(token_bucket_key, 'tokens', 'last_refill_time_ms')
            tokens = float(bucket_info[0]) if bucket_info[0] else self.config.burst_size
            last_refill_time_ms = float(bucket_info[1]) if bucket_info[1] else current_time_ms

            elapsed_time_ms = current_time_ms - last_refill_time_ms
            refill_rate = (self.config.requests_per_minute) / 60000.0
            refilled_tokens = math.floor(elapsed_time_ms * refill_rate)

            current_tokens = min(self.config.burst_size, tokens + refilled_tokens)

            # Get counts for windows (no request added)
            await self._redis_client.zremrangebyscore(minute_window_key, 0, current_time_ms - 60000)
            count_minute = await self._redis_client.zcard(minute_window_key)

            await self._redis_client.zremrangebyscore(hour_window_key, 0, current_time_ms - 3600000)
            count_hour = await self._redis_client.zcard(hour_window_key)

            return {
                "tokens": current_tokens,
                "requests_minute": count_minute,
                "requests_hour": count_hour,
                "limit_minute": self.config.requests_per_minute,
                "limit_hour": self.config.requests_per_hour,
            }
        except Exception as e:
            # Degraded read. Unlike is_allowed(), reaching here does NOT mean
            # the limiter fell back to memory: _redis_available is still True
            # (only _execute_redis_script clears it, and only on ConnectionError),
            # so Redis is still the enforcer and self._buckets holds nothing for
            # this client. The in-memory numbers below are therefore a guess, not
            # a reading -- a client sitting at 0 tokens in Redis looks like it has
            # a full burst. Say so explicitly: "error" (restored) and "degraded"
            # are the only things separating this from a healthy response, whose
            # keys are otherwise identical.
            print(f"[ERROR] Failed to get Redis client stats: {e}")
            stats = self._in_memory_stats_snapshot(client_id)
            stats["degraded"] = True
            stats["error"] = str(e)
            return stats

    async def reset_client(self, client_id: str) -> None:
        if not self._redis_available or self._redis_client is None:
            async with self._fallback_lock:
                self._buckets.pop(client_id, None)
            return

        token_bucket_key = f"rate_limit:{client_id}:tokens"
        minute_window_key = f"rate_limit:{client_id}:minute"
        hour_window_key = f"rate_limit:{client_id}:hour"
        try:
            await self._redis_client.delete(token_bucket_key, minute_window_key, hour_window_key)
        except Exception as e:
            # BUG FIX: A Redis-configured limiter that can't actually reach Redis
            # (e.g. no server in this environment) falls back to the in-memory
            # bucket for is_allowed() -- reset_client() must degrade the same way,
            # or the in-memory bucket it is silently rate-limiting against can
            # never be cleared, unlike is_allowed()'s existing ConnectionError
            # fallback.
            print(f"[ERROR] Failed to reset client {client_id} in Redis: {e}")
            async with self._fallback_lock:
                self._buckets.pop(client_id, None)

    async def reset_all(self) -> None:
        if not self._redis_available or self._redis_client is None:
            async with self._fallback_lock:
                self._buckets.clear()
            return

        # Danger zone: This will delete ALL keys matching the pattern. Use with caution.
        try:
            async for key in self._redis_client.scan_iter("rate_limit:*"):
                await self._redis_client.delete(key)
        except Exception as e:
            # BUG FIX: same in-memory fallback as reset_client() above -- without
            # it, a Redis outage means _buckets can never be cleared even though
            # is_allowed() is actively using it for every request.
            print(f"[ERROR] Failed to reset all rate limits in Redis: {e}") # Fixed double f-string
            async with self._fallback_lock:
                self._buckets.clear()

    def reset_local_buckets(self) -> None:
        """Drop this process's in-memory buckets. Never touches Redis.

        reset_all() is the shared-state reset: with Redis reachable it scans
        and deletes every `rate_limit:*` key, which belongs to every client of
        that deployment, not just this process. Callers that only want to clear
        what this process owns -- notably tests, which must not be able to wipe
        a dev/staging keyspace -- want this instead.

        Deliberately synchronous and lock-free: dict.clear() is atomic under the
        GIL, and _fallback_lock is an asyncio.Lock on a process-wide singleton.
        Awaiting it binds the lock to whichever event loop the caller happens to
        be running in as soon as it is ever contended, after which every acquire
        from another loop raises RuntimeError. A reset primitive callable from
        any loop (or none) must not put that lock at risk.
        """
        self._buckets.clear()

    # In-memory helpers for fallback mode
    def _in_memory_get_bucket(self, client_id: str, multiplier: float = 1.0) -> ClientBucket:
        if client_id not in self._buckets:
            if len(self._buckets) >= self._MAX_BUCKETS:
                oldest = next(iter(self._buckets))
                del self._buckets[oldest]
            bucket = ClientBucket()
            # ClientBucket's dataclass defaults stamp the real wall clock via
            # default_factory=time.monotonic, bypassing an injected FakeClock.
            # Re-stamp from self._clock so a test-supplied clock governs a
            # freshly created bucket too, not just refills on an existing one.
            now = self._clock.monotonic()
            bucket.last_update = now
            bucket.minute_window_start = now
            bucket.hour_window_start = now
            # Start with the tier's full burst, the same cap the refill uses.
            bucket.tokens = self.config.burst_size * multiplier
            self._buckets[client_id] = bucket
        else:
            # Last in line for eviction: the front must be the least recently seen
            # client, or a busy one is dropped and handed a full burst.
            self._buckets[client_id] = self._buckets.pop(client_id)
        return self._buckets[client_id]

    def _in_memory_refill_tokens(self, bucket: ClientBucket, multiplier: float = 1.0) -> None:
        now = self._clock.monotonic()
        elapsed = now - bucket.last_update
        refill_rate = (self.config.requests_per_minute * multiplier) / 60.0
        max_tokens = self.config.burst_size * multiplier
        bucket.tokens = min(max_tokens, bucket.tokens + (elapsed * refill_rate))
        bucket.last_update = now

    def _in_memory_reset_windows_if_needed(self, bucket: ClientBucket) -> None:
        now = self._clock.monotonic()
        elapsed_minutes = int((now - bucket.minute_window_start) // 60)
        if elapsed_minutes > 0:
            bucket.requests_minute = 0
            bucket.minute_window_start += elapsed_minutes * 60

        elapsed_hours = int((now - bucket.hour_window_start) // 3600)
        if elapsed_hours > 0:
            bucket.requests_hour = 0
            bucket.hour_window_start += elapsed_hours * 3600

# Global rate limiter instance
# NOTE: This is a per-process singleton. For horizontal scaling
# (multi-worker/multi-process), each worker maintains its own token bucket.
# A client can bypass limits by hitting different workers. Replace with a
# Redis-backed sliding window or external rate-limiting service.
_rate_limiter: RateLimiter | None = None


def user_bucket_patterns(user_id: str) -> tuple[str, ...]:
    """``SCAN MATCH`` patterns for every bucket key the per-user limits write: client
    ids ``user:<id>`` (dependencies, MCP tools) and ``strict:user:<id>`` (saas_router)."""
    return tuple(f"rate_limit:{prefix}user:{user_id}:*" for prefix in ("", "strict:"))


def get_rate_limiter() -> RateLimiter:
    """The process-wide limiter the API routes share, configured from settings.

    It took a config once and kept whichever reached it first, so any caller
    (a test, in practice) could set the limits every route then enforced. A
    limiter with other limits is built with RateLimiter(config) directly.
    """
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = RateLimiter(
            RateLimitConfig(
                requests_per_minute=settings.RATE_LIMIT_PER_MINUTE,
                requests_per_hour=settings.RATE_LIMIT_PER_HOUR,
                burst_size=settings.RATE_LIMIT_BURST,
            )
        )
    return _rate_limiter


def reset_rate_limiter_state() -> None:
    """Clear the in-memory token buckets of the process-wide limiter.

    The singleton above keys its buckets by client IP, and every FastAPI
    TestClient request presents the same one. A long session therefore drains
    that single bucket, and each later API test sharing the xdist worker gets
    429s instead of the response it asserted on -- which surfaced as unrelated
    upload/admin/pipeline failures that passed in isolation. Exposed as a reset
    hook rather than reached into directly so the suite has one supported way
    to clear it (see tests/conftest.py's ``auto_clean_state``). Synchronous and
    lock-free by design: it runs between tests, when nothing is contending, and
    taking the asyncio.Lock here would bind that lock to whichever loop
    happened to run the reset.
    """
    if _rate_limiter is not None:
        _rate_limiter._buckets.clear()

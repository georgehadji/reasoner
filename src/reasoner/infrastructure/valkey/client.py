"""Shared Valkey connection pool."""

from __future__ import annotations

import os

import valkey.asyncio as aioredis

from reasoner.core.constants_limits import VALKEY_POOL_WAIT_SECONDS

_pool: aioredis.Redis | None = None


def get_valkey_pool() -> aioredis.Redis:
    """Get or create the shared Valkey connection pool.

    Reads VALKEY_URL (canonical) with fallback to REDIS_URL (deprecated).
    """
    global _pool
    if _pool is None:
        url = os.environ.get("VALKEY_URL") or os.environ.get(
            "REDIS_URL", "redis://localhost:6379/0"
        )
        max_conn = int(os.environ.get(
            "VALKEY_MAX_CONNECTIONS",
            os.environ.get("REDIS_MAX_CONNECTIONS", "100"),
        ))
        # A blocking pool: at its limit a caller waits for a free connection (up to
        # VALKEY_POOL_WAIT_SECONDS) instead of failing at once, which the rate limiter
        # and the run-state store each read as a Valkey outage (audit 8 WS5-6).
        _pool = aioredis.Redis(
            connection_pool=aioredis.BlockingConnectionPool.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=float(
                    os.environ.get("VALKEY_CONNECT_TIMEOUT_SECONDS", "2.0")
                ),
                socket_timeout=2.0,
                max_connections=max_conn,
                timeout=VALKEY_POOL_WAIT_SECONDS,
            )
        )
    return _pool


def set_valkey_pool(client: aioredis.Redis) -> None:
    """Override the Valkey client (useful for tests)."""
    global _pool
    _pool = client


async def close_valkey_pool() -> None:
    """Close the shared Valkey connection pool."""
    global _pool
    if _pool is not None:
        await _pool.close()
        # A client built on an explicit pool does not own it, so close() leaves the
        # sockets open.
        owned = getattr(_pool, "connection_pool", None)
        if owned is not None:
            await owned.disconnect()
        _pool = None

"""Audit 8 phase 4 against a real Postgres: retention prunes, the try-lock, the scrub.

Runs only when REASONER_TEST_PG_DSN points at a disposable server, for example the local
`reasoner-pg-test` container:
    REASONER_TEST_PG_DSN=postgresql://postgres:test@127.0.0.1:55499/reasoner_test
(127.0.0.1, not localhost: on Windows localhost tries ::1 first, and where Docker's
IPv6 port forward does not answer, each connection waits 21s before falling back.)
Every scenario uses its own throwaway database. The export side (user_credits,
auth_audit_log, api_keys) is in tests/integration/test_user_data_pg.py.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid

import pytest

from tests.integration.test_alembic_schema_contract import (
    ROOT,
    _alembic_env,
    _alembic_upgrade,
    _fresh_database,
)

DSN = os.environ.get("REASONER_TEST_PG_DSN")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not DSN, reason="REASONER_TEST_PG_DSN not set"),
]


async def _user(conn) -> str:
    return str(await conn.fetchval(
        "INSERT INTO users (email) VALUES ($1) RETURNING id", f"{uuid.uuid4().hex}@t.local"
    ))


async def _close_pools() -> None:
    from reasoner.infrastructure.persistence.pg_pool import close_shared_pools

    await close_shared_pools()


# ── D10: each prune deletes old rows and keeps recent ones ──────────────────────


async def test_query_log_prune_keeps_thirteen_months():
    import asyncpg

    from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        conn = await asyncpg.connect(dsn)
        try:
            uid = await _user(conn)
            for age in ("14 months", "12 months", "1 day"):
                await conn.execute(
                    "INSERT INTO query_log (user_id, method, created_at) "
                    f"VALUES ($1, '{age}', NOW() - interval '{age}')", uid,
                )
            repo = PostgresQuotaRepository(dsn)
            try:
                pruned = await repo.prune_query_log(13)
            finally:
                await _close_pools()
            left = {r["method"] for r in await conn.fetch("SELECT method FROM query_log")}
        finally:
            await conn.close()

    assert pruned == 1
    assert left == {"1 day", "12 months"}


async def test_auth_audit_prune_keeps_ninety_days():
    import asyncpg

    from reasoner.infrastructure.persistence.auth_audit_repo import (
        prune_auth_events,
        record_auth_event,
    )

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
        try:
            async with pool.acquire() as conn:
                uid = await _user(conn)
            await record_auth_event(pool, uid, "login", "203.0.113.0", "ua")
            await pool.execute(
                "INSERT INTO auth_audit_log (user_id, event_type, created_at) "
                "VALUES ($1, 'old', NOW() - interval '91 days')", uid,
            )
            pruned = await prune_auth_events(pool, 90)
            left = [r["event_type"] for r in await pool.fetch("SELECT event_type FROM auth_audit_log")]
        finally:
            await pool.close()

    assert pruned == 1
    assert left == ["login"]


async def test_processed_webhooks_prune_keeps_ninety_days(monkeypatch):
    import asyncpg

    from reasoner.infrastructure.billing import webhooks

    async with _fresh_database() as dsn:
        _alembic_upgrade(dsn)
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
        monkeypatch.setattr(webhooks, "_webhook_pool", pool)
        try:
            await pool.execute(
                "INSERT INTO processed_webhooks (event_id, provider, processed_at) VALUES "
                "('old', 'stripe', NOW() - interval '91 days'), ('new', 'stripe', NOW())"
            )
            pruned = await webhooks.prune_processed_webhooks(90)
            left = [r["event_id"] for r in await pool.fetch("SELECT event_id FROM processed_webhooks")]
        finally:
            await pool.close()

    assert pruned == 1
    assert left == ["new"]


# ── WS5-15: the fallback lock never waits and is released ───────────────────────


async def test_a_second_session_cannot_take_the_try_lock_until_it_is_released():
    from reasoner.infrastructure.persistence.pg_pool import try_advisory_lock

    async with _fresh_database() as dsn:
        try:
            async with try_advisory_lock(dsn, "maintenance:lock") as first:
                async with try_advisory_lock(dsn, "maintenance:lock") as second:
                    pass
            async with try_advisory_lock(dsn, "maintenance:lock") as again:
                pass
        finally:
            await _close_pools()

    assert (first, second, again) == (True, False, True)


# ── D10: revision 001300 scrubs the user agents already stored ──────────────────


def _alembic_to(dsn: str, revision: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=ROOT, env=_alembic_env(dsn), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]


async def test_the_upgrade_nulls_every_stored_user_agent():
    import asyncpg

    async with _fresh_database() as dsn:
        _alembic_to(dsn, "20261201_001200")
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "INSERT INTO account_deletion_log (user_id, ip_address, user_agent) "
                "VALUES ($1, '203.0.113.0', 'Mozilla/5.0 (fingerprint)')", uuid.uuid4(),
            )
            _alembic_to(dsn, "20261201_001300")
            agents = [r["user_agent"] for r in await conn.fetch(
                "SELECT user_agent FROM account_deletion_log"
            )]
            ips = [r["ip_address"] for r in await conn.fetch(
                "SELECT ip_address FROM account_deletion_log"
            )]
        finally:
            await conn.close()

    assert agents == [None]
    assert ips == ["203.0.113.0"]  # the row and its truncated IP stay

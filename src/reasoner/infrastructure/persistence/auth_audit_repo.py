"""``auth_audit_log``: one row per sensitive account action (data export, deletion).

The only module that writes or deletes these rows. The IP arrives already truncated
(``api.middleware._anonymize_ip``); rows live ``AUTH_AUDIT_RETENTION_DAYS`` (audit 8 D10).
"""

from __future__ import annotations

from typing import Any


async def record_auth_event(
    pool: Any, user_id: str | None, event_type: str, ip: str | None, user_agent: str | None,
) -> None:
    await pool.execute(
        "INSERT INTO auth_audit_log (user_id, event_type, ip_address, user_agent) "
        "VALUES ($1, $2, $3, $4)",
        user_id, event_type, ip, user_agent,
    )


async def prune_auth_events(pool: Any, days: int) -> int:
    """Delete rows older than ``days``. Returns the row count."""
    result = await pool.execute(
        "DELETE FROM auth_audit_log WHERE created_at < NOW() - make_interval(days => $1)", days,
    )
    return int(result.rsplit(" ", 1)[-1])

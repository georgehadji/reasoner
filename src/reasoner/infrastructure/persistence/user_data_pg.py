"""Postgres user-data stores (DAT-10, DAT-11): profile, subscriptions, quota,
query log, credit ledger and balance, auth audit log and API keys.

One generic store over (table, key column, export columns). Each table's export
columns are one module-level tuple, and ``EXPORT_FIELDS`` collects them so a
live-Postgres test can assert that every column exists in the schema
`alembic upgrade head` builds. The old export selected columns that did not
exist and returned 500 for everyone.

Erase order matters, and ``pg_user_data_stores`` returns it: the rows that hang
off the user go first, the ``users`` row last. ``query_log`` is
``ON DELETE SET NULL``, so deleting only the user would leave its rows behind
without an owner; they are the user's data and are deleted explicitly.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

PROFILE_FIELDS = (
    "id", "email", "created_at", "last_login_at", "email_verified", "auth_provider", "avatar_url",
)
SUBSCRIPTION_FIELDS = (
    "tier", "status", "current_period_start", "current_period_end", "cancel_at_period_end",
    "stripe_customer_id", "stripe_sub_id", "paypal_sub_id", "created_at",
)
QUOTA_FIELDS = ("tier", "used_queries", "max_queries", "period_start")
QUERY_LOG_FIELDS = ("preset", "method", "tokens_in", "tokens_out", "cost_usd", "created_at")
CREDIT_LEDGER_FIELDS = (
    "delta", "balance_after", "reason", "reference_id", "description", "created_at",
)
CREDIT_BALANCE_FIELDS = ("balance", "lifetime_granted", "lifetime_spent", "updated_at")
AUTH_AUDIT_FIELDS = ("event_type", "ip_address", "user_agent", "created_at")
# Never key_hash: it is a credential, and the export is a document the user passes around.
API_KEY_FIELDS = (
    "name", "key_prefix", "scopes", "last_used_at", "expires_at", "revoked_at", "created_at",
)

# table -> exported columns; tests/integration/test_user_data_pg.py checks them
# against information_schema.columns.
EXPORT_FIELDS: dict[str, tuple[str, ...]] = {
    "users": PROFILE_FIELDS,
    "subscriptions": SUBSCRIPTION_FIELDS,
    "usage_quotas": QUOTA_FIELDS,
    "query_log": QUERY_LOG_FIELDS,
    "credit_ledger": CREDIT_LEDGER_FIELDS,
    "user_credits": CREDIT_BALANCE_FIELDS,
    "auth_audit_log": AUTH_AUDIT_FIELDS,
    "api_keys": API_KEY_FIELDS,
}

# Rows fetched per round trip. The export pages through all of them: a cap
# would hand back a shorter document that looks complete (GDPR Art. 15/20).
EXPORT_PAGE_SIZE = 1000


class WebhookDeadLetterStore:
    """Failed webhook events (``failed_webhook_events``). The table has no user
    column: ``payload`` is the provider's raw event, with the customer's email, name
    and customer id. Rows are matched on the user's provider customer ids and their
    email, read from ``subscriptions`` and ``users``, so this store must erase before
    both of them (audit 7, finding 14)."""

    name = "webhook_dead_letter"

    def __init__(self, get_pool: Callable[[], Awaitable[Any]]) -> None:
        self._get_pool = get_pool

    async def export(self, user_id: str) -> None:
        return None  # the provider's record of the event, not data we hold

    async def erase(self, user_id: str) -> None:
        pool = await self._get_pool()
        await pool.execute(
            """
            DELETE FROM failed_webhook_events f
            USING (
                SELECT stripe_customer_id AS ident FROM subscriptions WHERE user_id = $1
                UNION SELECT paypal_sub_id FROM subscriptions WHERE user_id = $1
                UNION SELECT stripe_sub_id FROM subscriptions WHERE user_id = $1
                UNION SELECT email FROM users WHERE id = $1
            ) i
            WHERE i.ident IS NOT NULL AND i.ident <> ''
              -- The whole JSON string, quotes included: a bare substring match let
              -- bob@x.com erase the events of jimbob@x.com.
              AND strpos(f.payload::text, to_json(i.ident)::text) > 0
            """,
            user_id,
        )


class PgUserDataStore:
    def __init__(
        self,
        name: str,
        table: str,
        key_column: str,
        get_pool: Callable[[], Awaitable[Any]],
        *,
        one_row: bool = False,
        order_by: str | None = None,
        requires: frozenset[str] | str = frozenset(),
    ) -> None:
        self.name = name
        self.requires = requires
        self._table = table
        self._key = key_column
        self._get_pool = get_pool
        self._one_row = one_row
        self._order_by = order_by

    async def export(self, user_id: str) -> Any:
        pool = await self._get_pool()
        columns = ", ".join(EXPORT_FIELDS[self._table])
        order = f" ORDER BY {self._order_by} DESC, ctid" if self._order_by else " ORDER BY ctid"
        # A stable total order (ctid breaks ties), or pages could repeat or skip rows.
        query = (
            f"SELECT {columns} FROM {self._table} WHERE {self._key} = $1{order} "
            "LIMIT $2 OFFSET $3"
        )
        page = 1 if self._one_row else EXPORT_PAGE_SIZE
        out: list[dict[str, Any]] = []
        while True:
            rows = await pool.fetch(query, user_id, page, len(out))
            out.extend(dict(r) for r in rows)
            if self._one_row:
                return out[0] if out else {}
            if len(rows) < page:
                return out

    async def erase(self, user_id: str) -> None:
        pool = await self._get_pool()
        await pool.execute(f"DELETE FROM {self._table} WHERE {self._key} = $1", user_id)


def pg_user_data_stores(get_pool: Callable[[], Awaitable[Any]]) -> list[Any]:
    """In erase order: dependants first, the ``users`` row last."""
    return [
        WebhookDeadLetterStore(get_pool),  # before subscriptions and users: it reads them
        PgUserDataStore("query_log", "query_log", "user_id", get_pool, order_by="created_at"),
        PgUserDataStore(
            "credit_ledger", "credit_ledger", "user_id", get_pool, order_by="created_at"
        ),
        PgUserDataStore("user_credits", "user_credits", "user_id", get_pool, one_row=True),
        PgUserDataStore(
            "auth_audit_log", "auth_audit_log", "user_id", get_pool, order_by="created_at"
        ),
        # The account itself goes only once everything else did: without the keys
        # and the users row the user cannot sign in to repeat a partial delete.
        PgUserDataStore(
            "api_keys", "api_keys", "user_id", get_pool, order_by="created_at", requires="*"
        ),
        PgUserDataStore("quota", "usage_quotas", "user_id", get_pool, one_row=True),
        # webhook_dead_letter finds its rows through these two.
        PgUserDataStore(
            "subscriptions", "subscriptions", "user_id", get_pool,
            requires=frozenset({"webhook_dead_letter"}),
        ),
        PgUserDataStore("profile", "users", "id", get_pool, one_row=True, requires="*"),
    ]

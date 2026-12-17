"""The user-data registry: every store that holds a user's data, in erase order.

Built here, once, and used by all three GDPR routes (`GET /api/account/export`,
`POST /api/account/delete`, `DELETE /api/user/data`), so a store cannot be
exported but not erased, or erased by one route and skipped by another (DAT-10,
DAT-11). `tests/architecture/test_user_data_registry.py` pins which stores exist.

Order is the contract:
  1. content stores (events, vectors, uploads, history, neuro, run and token caches, valkey), which
     need the user id or the upload ids and key on nothing in Postgres;
  2. the Postgres rows, dependants first, the ``users`` row (`profile`) last;
  3. `identity`, the sign-in account, after everything keyed on the user id.
`vectors` precedes `uploads` because it lists the uploads to find their indexes.

`profile` and `identity` are the account itself, and `BILLING_STORE_NAMES` its
balance and limits. `DELETE /api/user/data` is reachable with a `history:delete`
API key and must not close the account or reset what it owes, so it erases
`data_stores()`; `POST /api/account/delete` needs the account-delete
scope and erases the whole registry.
"""

from __future__ import annotations

from uuid import UUID

from reasoner.application.ports.user_data import UserDataStore
from reasoner.core.settings import settings

# api_keys: the route can be called with one of them, and must not revoke its own access.
ACCOUNT_STORE_NAMES = frozenset({"profile", "identity", "api_keys"})
# What the user owes or has paid. `DELETE /api/user/data` leaves them: erasing the
# ledger removes the ``monthly:<period>`` row that blocks a second grant, and erasing
# the spend counter, the quota or the balance resets the ceilings, so the next call is
# free again. Full account deletion erases them with everything else (audit 7, finding 1).
BILLING_STORE_NAMES = frozenset(
    {"credit_ledger", "user_credits", "quota", "subscriptions", "valkey"}
)


async def refuse_while_runs_live(user_id: str) -> None:
    """409 while any run of this user's is in flight, on any worker.

    A live run kept writing after the erase: its events, history file and run
    cache came back, and its events, with no owner row left, were out of reach
    of a second erase. The count is the in-flight slots admission took
    (``owner_key`` is the user id); a crashed run's slot expires at its TTL.
    """
    from fastapi import HTTPException

    from reasoner.infrastructure.redis.run_state import _run_state_manager as runs

    # When Redis cannot answer the count covers this worker only; production
    # refuses rather than miss a run on another one, as _refuse_if_running does.
    if settings.ENVIRONMENT == "production" and not await runs.is_authoritative():
        raise HTTPException(
            status_code=503,
            detail="Run state is unavailable. Retry shortly.",
            headers={"Retry-After": "10"},
        )
    if await runs.count_run_slots(user_id):
        raise HTTPException(
            status_code=409,
            detail="A run of yours is still in progress. Stop it, or wait for it "
                   "to finish, then retry.",
        )


async def _pg_pool():
    from reasoner.infrastructure.persistence.quota_repo_postgres import PostgresQuotaRepository

    dsn = settings.DATABASE_URL.replace("+asyncpg", "")
    return await PostgresQuotaRepository(dsn)._get_pool()


class _AugmentationCacheStore:
    """Article pre-research cached in this worker's memory for up to a day."""

    name = "augmentation_cache"

    async def export(self, user_id: str) -> None:
        return None  # derived from the user's questions, which history exports

    async def erase(self, user_id: str) -> None:
        from reasoner.application.flows.augmentation import erase_owner_augmentations

        erase_owner_augmentations(user_id)


class _IdentityStore:
    """The sign-in identity. Left in place, its JWT kept working, and a worker
    that had cached the id kept serving it (audit-remediation-2 BIL-18)."""

    name = "identity"
    requires = "*"

    async def export(self, user_id: str) -> None:
        return None  # the provider's record of the account, not data we hold

    async def erase(self, user_id: str) -> None:
        from reasoner.api.dependencies import forget_provisioned_user
        from reasoner.infrastructure.auth import get_auth_adapter

        forget_provisioned_user(UUID(user_id))
        await get_auth_adapter().delete_identity(user_id)


def user_data_stores() -> list[UserDataStore]:
    from reasoner.api.cache import erase_owner_cache, export_owner_cache
    from reasoner.api.error_handler import _get_error_store
    from reasoner.api.history import history_repo
    from reasoner.api.run_admission import gate_allowance_key_pattern
    from reasoner.core.ports.memory_port import get_memory_port
    from reasoner.documents.vector_store import DocumentVectorStore
    from reasoner.infrastructure import uploader
    from reasoner.infrastructure.persistence.event_store import get_event_store
    from reasoner.infrastructure.persistence.upload_usage_repo import get_upload_usage_repo
    from reasoner.infrastructure.persistence.user_data_local import (
        ErrorLogStore,
        EventsStore,
        HistoryStore,
        NeuroStore,
        RunCacheStore,
        TokenCacheStore,
        UnsettledRunsStore,
        UploadsStore,
        ValkeyStore,
        VectorsStore,
    )
    from reasoner.infrastructure.persistence.user_data_pg import pg_user_data_stores
    from reasoner.infrastructure.token_cache import existing_token_cache
    from reasoner.infrastructure.valkey.client import get_valkey_pool

    return [
        EventsStore(get_event_store),
        VectorsStore(uploader, DocumentVectorStore),
        UploadsStore(uploader, get_upload_usage_repo),
        HistoryStore(history_repo),
        NeuroStore(get_memory_port),
        RunCacheStore(export_owner_cache, erase_owner_cache),
        TokenCacheStore(existing_token_cache),
        _AugmentationCacheStore(),
        ValkeyStore(get_valkey_pool, extra_patterns=(gate_allowance_key_pattern,)),
        UnsettledRunsStore(),
        ErrorLogStore(_get_error_store),
        *pg_user_data_stores(_pg_pool),
        _IdentityStore(),
    ]


def data_stores() -> list[UserDataStore]:
    """Everything the user produced, without the account or its billing state."""
    kept = ACCOUNT_STORE_NAMES | BILLING_STORE_NAMES
    return [s for s in user_data_stores() if s.name not in kept]

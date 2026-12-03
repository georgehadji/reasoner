"""Per-worker user-provisioning cache and its database pool.

Moved out of ``api/dependencies.py`` (audit 8 WS12-14). ``dependencies``
re-exports every name, and its callers resolve ``_get_provision_pool`` through
their own module globals, so tests that patch ``dependencies._get_provision_pool``
still reach them.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING
from uuid import UUID

from reasoner.core.settings import settings

if TYPE_CHECKING:
    import asyncpg

# ── User Provisioning Singleton ──

# Ids this worker provisioned recently, with when. Bounded and expiring: the
# old unbounded set let a deleted account run on any worker that had cached
# its id (audit-remediation-2 BIL-18). The TTL bounds that window for workers
# that did not handle the deletion; the one that did forgets the id at once.
PROVISION_CACHE_TTL_SECONDS = 60.0
_PROVISION_CACHE_MAX = 10_000
_provisioned_user_ids: OrderedDict[UUID, float] = OrderedDict()


def forget_provisioned_user(user_id: UUID) -> None:
    """Drop *user_id* from this worker's provisioning cache (account deletion)."""
    _provisioned_user_ids.pop(user_id, None)


async def _get_provision_pool() -> asyncpg.Pool:
    """The shared per-worker pool, for lightweight user provisioning upserts."""
    from reasoner.infrastructure.persistence.pg_pool import get_shared_pool

    return await get_shared_pool(settings.DATABASE_URL)

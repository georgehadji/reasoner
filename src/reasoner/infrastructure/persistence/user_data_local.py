"""User-data stores for everything that is not a Postgres row (DAT-10, DAT-11):
the event store, uploaded files, vector indexes, history, Valkey and Neuro.

Each store implements ``application.ports.user_data.UserDataStore``. A store
raises when anything of the user's is left after ``erase``, after trying every
item it could, so the orchestrator can never report a partial erase as
complete. Collaborators are injected as factories: the composition root
(``api/user_data.py``) decides which concrete store backs each one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

_EXPORT_PAGE = 500
_UPLOAD_EXPORT_FIELDS = ("file_id", "filename", "size", "created")


def _raise_if(problems: list[str], what: str) -> None:
    if problems:
        raise RuntimeError(f"{what}: {', '.join(problems)}")


class EventsStore:
    """Event-store aggregates the user owns (pipeline runs and their events)."""

    name = "events"

    def __init__(self, get_store: Callable[[], Any]) -> None:
        self._get_store = get_store

    async def export(self, user_id: str) -> dict[str, Any]:
        store = self._get_store()
        ids = await store.list_aggregate_ids_for_user(user_id)
        return {
            "aggregates": [{"id": aid, "events": await store.count_events(aid)} for aid in ids]
        }

    async def erase(self, user_id: str) -> None:
        store = self._get_store()
        failed: list[str] = []
        # Listing raises on a store error rather than returning [], so an
        # unreachable store is a failed erase, not a clean one.
        for aid in await store.list_aggregate_ids_for_user(user_id):
            try:
                await store.delete_aggregate(aid)
            except Exception as exc:
                failed.append(f"{aid} ({exc})")
        _raise_if(failed, "event aggregates not deleted")


class UploadsStore:
    """Uploaded files, including ones whose write crashed half way."""

    name = "uploads"
    requires = frozenset({"vectors"})  # vectors are found through the upload list

    def __init__(self, files: Any, usage_repo: Callable[[], Any]) -> None:
        self._files = files
        self._usage_repo = usage_repo

    def _uploads(self, user_id: str) -> list[dict[str, Any]]:
        return self._files.list_uploads(user_id=user_id, include_incomplete=True)

    async def export(self, user_id: str) -> list[dict[str, Any]]:
        # Metadata only: the files themselves are not in the export (Q1).
        uploads = await asyncio.to_thread(self._uploads, user_id)
        return [{k: u.get(k) for k in _UPLOAD_EXPORT_FIELDS} for u in uploads]

    async def erase(self, user_id: str) -> None:
        uploads = await asyncio.to_thread(self._uploads, user_id)
        failed = []
        for upload in uploads:
            if not await asyncio.to_thread(self._files.delete_file, upload["file_id"]):
                failed.append(upload["file_id"])
        await self._usage_repo().forget(user_id)
        _raise_if(failed, "uploads not deleted")


class VectorsStore:
    """Vector indexes built from the user's uploads. Needs the upload ids, so
    it runs before ``uploads`` in the registry."""

    name = "vectors"

    def __init__(self, files: Any, vector_store: Callable[[], Any]) -> None:
        self._files = files
        self._vector_store = vector_store

    async def export(self, user_id: str) -> None:
        return None  # derived from the uploads; nothing the user supplied

    async def erase(self, user_id: str) -> None:
        uploads = await asyncio.to_thread(
            lambda: self._files.list_uploads(user_id=user_id, include_incomplete=True)
        )
        store = self._vector_store()
        failed = []
        for upload in uploads:
            try:
                await asyncio.to_thread(store.delete_index, upload["file_id"])
            except Exception:
                failed.append(upload["file_id"])
        _raise_if(failed, "vector indexes not deleted")


class HistoryStore:
    """Run history (PER-12): one directory per owner."""

    name = "history"

    def __init__(self, repo: Callable[[], Any]) -> None:
        self._repo = repo

    async def export(self, user_id: str) -> list[dict[str, Any]]:
        # Every page: a fixed cap would hand back a shorter export that looks whole.
        # Paged by files asked for, not entries returned: an unreadable file makes a
        # page shorter, which used to repeat entries or end the export early.
        entries: list[dict[str, Any]] = []
        offset = 0
        while True:
            page, total = await self._repo().list(user_id, _EXPORT_PAGE, offset)
            entries.extend(page)
            offset += _EXPORT_PAGE
            if offset >= total:
                return entries

    async def erase(self, user_id: str) -> None:
        _, failed = await self._repo().erase(user_id)
        if failed:
            raise RuntimeError(f"{failed} history file(s) not erased")


class RunCacheStore:
    """The run-replay cache (``cache/u-*/``): full SSE events, problem and
    synthesis included. Blocking disk work goes through ``export_fn``/``erase_fn``
    in a worker thread."""

    name = "run_cache"

    def __init__(self, export_fn: Callable[[str], Any], erase_fn: Callable[[str], int]) -> None:
        self._export, self._erase = export_fn, erase_fn

    async def export(self, user_id: str) -> Any:
        return await asyncio.to_thread(self._export, user_id)

    async def erase(self, user_id: str) -> None:
        failed = await asyncio.to_thread(self._erase, user_id)
        if failed:
            raise RuntimeError(f"{failed} run-cache file(s) not erased")


class TokenCacheStore:
    """The LLM response cache (``cache/tokens/u-*/``): raw prompts and responses."""

    name = "token_cache"

    def __init__(self, get_cache: Callable[[], Any]) -> None:
        self._get_cache = get_cache

    async def export(self, user_id: str) -> Any:
        cache = self._get_cache()
        return await cache.export_owner(user_id) if cache else []

    async def erase(self, user_id: str) -> None:
        cache = self._get_cache()
        failed = await cache.erase_owner(user_id) if cache else 0
        if failed:
            raise RuntimeError(f"{failed} token-cache file(s) not erased")


class ValkeyStore:
    """The user's keys in Valkey: the monthly spend (``spend:<id>:<period>``), the
    cached quota and subscription, and the rate-limit buckets. The key builders are
    the writers' own, so the eraser cannot drift from them. It matched ``user:<id>:*``
    once, which nothing writes, and so erased nothing (audit 7, finding 8).

    ``extra_patterns`` are builders whose writers sit above this layer (the gate
    allowance counter in ``api``); the registry passes them in (audit 8 WS6-13)."""

    name = "valkey"

    def __init__(
        self, client: Callable[[], Any], extra_patterns: Sequence[Callable[[str], str]] = (),
    ) -> None:
        self._client = client
        self._extra_patterns = tuple(extra_patterns)

    async def export(self, user_id: str) -> None:
        return None  # a cache of derived values

    async def erase(self, user_id: str) -> None:
        from reasoner.infrastructure.llm.spend_tracker import spend_key_pattern
        from reasoner.infrastructure.persistence.cached_quota_repo import quota_key
        from reasoner.infrastructure.persistence.cached_subscription_repo import (
            subscription_key,
        )
        from reasoner.infrastructure.rate_limiter import user_bucket_patterns

        client = self._client()
        patterns = (
            spend_key_pattern(user_id),
            *user_bucket_patterns(user_id),
            *(build(user_id) for build in self._extra_patterns),
        )
        keys = [k for p in patterns async for k in client.scan_iter(match=p)]
        keys += [quota_key(user_id), subscription_key(user_id)]
        for start in range(0, len(keys), 500):
            await client.unlink(*keys[start : start + 500])


class UnsettledRunsStore:
    """Runs served but not yet billed (``unsettled_runs`` in Valkey).

    They carry the account id, so an erasure has to reach them: ``ValkeyStore`` only
    deletes ``user:<id>:*`` keys and would leave them until the 30-day trim.
    """

    name = "unsettled_runs"

    async def export(self, user_id: str) -> None:
        return None  # billing bookkeeping; the ledger store exports the charges

    async def erase(self, user_id: str) -> None:
        from reasoner.infrastructure.valkey.unsettled_runs import ValkeyUnsettledRunStore

        await ValkeyUnsettledRunStore().erase_user(user_id)


class ErrorLogStore:
    """The error log (``errors`` in SQLite): user id, request path and
    traceback per failure. It was in no registry, so erase left it behind."""

    name = "error_log"

    def __init__(self, get_store: Callable[[], Any]) -> None:
        self._get_store = get_store

    async def export(self, user_id: str) -> list[dict[str, Any]]:
        return await self._get_store().rows_for_user(user_id)

    async def erase(self, user_id: str) -> None:
        await self._get_store().forget_user(user_id)


class NeuroStore:
    """Long-term memory. Goes through the MemoryPort, so application code never
    imports ``reasoner.neuro``."""

    name = "neuro"

    def __init__(self, port: Callable[[], Any]) -> None:
        self._port = port

    def _require(self) -> Any:
        port = self._port()
        if port is None:
            raise RuntimeError(
                "memory port is not registered (neuro unavailable); "
                "long-term memory could not be read or erased"
            )
        return port

    async def export(self, user_id: str) -> Any:
        return await self._require().export_owner(user_id)

    async def erase(self, user_id: str) -> None:
        result = await self._require().erase_owner(user_id)
        if not result.get("erased"):
            raise RuntimeError(result.get("error") or "neuro erasure reported incomplete")

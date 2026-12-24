"""
Neuro API Engine
Internal endpoints for recall and learning.
"""

import asyncio
import gzip
import hashlib
import json
import logging
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from reasoner.core import model_policy
from reasoner.core.constant_time import constant_time_equals
from reasoner.core.constants_limits import (
    NEURO_PROVENANCE_SCHEMA_VERSION,
    NEURO_REEMBED_PER_LEARN,
    TIMEOUTS,
)
from reasoner.core.rerank import rerank_memory_chunks
from reasoner.core.settings import settings
from reasoner.domain.stakes import StakesDomain
from reasoner.hypergate.stakes_patterns import match_stakes
from reasoner.neuro.cache import ContextChunk, L1Cache, L2Index, read_l2_entries
from reasoner.neuro.compression import smart_compress
from reasoner.neuro.config import (
    NeuroConfig,
    get_agent_data_dir,
    get_persona,
    load_config,
    western_embedding_config,
)
from reasoner.neuro.providers import create_resilient_embedding, create_resilient_reasoning
from reasoner.neuro.sessions import SessionConfig, SessionManager
from reasoner.utils.atomic_file import atomic_write_text

log = logging.getLogger("neuro.api")

# Compression cache: (content_hash, level) → compressed string
_compression_cache: dict[str, str] = {}
_COMPRESSION_CACHE_MAX = 512


def _cached_compress(content: str, ext: str, level: str) -> str:
    key = hashlib.sha256(f"{content}\x00{ext}\x00{level}".encode()).hexdigest()[:20]
    if key not in _compression_cache:
        if len(_compression_cache) >= _COMPRESSION_CACHE_MAX:
            # Evict oldest quarter by removing arbitrary keys (dict is insertion-ordered)
            evict = list(_compression_cache)[: _COMPRESSION_CACHE_MAX // 4]
            for k in evict:
                del _compression_cache[k]
        _compression_cache[key] = smart_compress(content, ext=ext, level=level)
    return _compression_cache[key]


# ─────────────────────────────────────────────
#  Request/Response Models
# ─────────────────────────────────────────────


class NeuroHealthResponse(BaseModel):
    status: str
    version: str
    timestamp: str
    reasoning: dict
    embedding: dict
    agents_configured: list[str]
    # A count, not the tenant keys: those are "u-<user uuid>-<conversation>" and
    # this probe is anonymous (DAT-12).
    active_tenant_count: int = 0
    default_persona: str
    sessions: dict


class LearnRequest(BaseModel):
    prompt: str = Field(..., description="The user's prompt")
    response: str = Field(..., description="The agent's response")
    agent_id: str | None = Field(None, description="Agent ID for tenant isolation")
    metadata: dict | None = Field(None, description="Optional metadata")
    western: bool = False  # use the conversation's Western-only store


class LearnResponse(BaseModel):
    status: str
    session_id: str
    entry_number: int
    agent_id: str | None


class RecallRequest(BaseModel):
    prompt: str = Field(..., description="The prompt to search context for")
    agent_id: str | None = Field(None, description="Agent ID for tenant isolation")
    persona: str | None = Field(None, description="Persona mode")
    max_results: int = Field(5, ge=1, le=20)
    compression: Literal["none", "minimal", "aggressive"] = Field(
        "none", description="Compression level"
    )
    western: bool = False  # use the conversation's Western-only store


class RecallChunkResponse(BaseModel):
    content: str
    source: str
    relevance: float
    cache_tier: str
    # Learn-time provenance. Without the field, pydantic dropped it and every
    # chunk failed the recall filter (DAT-4).
    metadata: dict = Field(default_factory=dict)


class RecallResponse(BaseModel):
    chunks: list[RecallChunkResponse]
    total_found: int
    latency_ms: float
    cache_hits: dict
    agent_id: str | None
    persona: str
    provider_used: str


# ─────────────────────────────────────────────
#  Tenant Manager
# ─────────────────────────────────────────────


class TenantManager:
    """Manages per-agent tenant state with LRU eviction to prevent unbounded growth.

    Phase 1.8 fix: caps active tenants, evicts idle tenants, and tracks
    last-access timestamps for TTL-based eviction.
    """

    MAX_TENANTS = 100
    IDLE_TTL_SECONDS = 1800  # 30 minutes
    # How long the shared erasure markers' directory listing is reused. A worker
    # learns of another worker's erasure within this long (DAT-13).
    ERASED_CACHE_SECONDS = 1.0

    def __init__(self, config: NeuroConfig):
        self.config = config
        self._tenants: dict[str, dict] = {}
        self._last_access: dict[str, float] = {}
        self._lock = asyncio.Lock()
        # GDPR erasure state, per tenant-key prefix ("u-{owner}-"). In-process
        # only: a second worker has its own copy, and a restart forgets both.
        #   _erasing  -- prefixes being erased right now; get() waits on the
        #                event so a request cannot re-create a tenant from
        #                files the erasure has not deleted yet.
        #   _erased_until -- prefix -> monotonic expiry. Writes for an erased
        #                owner are dropped until then, so a run that was
        #                already in flight when the user was erased cannot
        #                re-create their memory when it finishes.
        self._erasing: dict[str, asyncio.Event] = {}
        # key -> task building the tenant (first touch), see get().
        self._building: dict[str, asyncio.Task] = {}
        self._erased_until: dict[str, float] = {}
        # Cross-worker view of the same fact: marker files under
        # <data_dir>/agents/.erased, read through a short-lived cache.
        self._marker_cache: dict[str, float] = {}
        self._marker_cache_at: float | None = None

    def _evict_stale_locked(self, now: float) -> int:
        """Evict tenants idle beyond IDLE_TTL_SECONDS. Caller must hold _lock."""
        evicted = 0
        stale = [k for k, t in self._last_access.items() if now - t > self.IDLE_TTL_SECONDS]
        for k in stale:
            del self._tenants[k]
            del self._last_access[k]
            evicted += 1
        return evicted

    def _evict_erased_locked(self) -> None:
        """Drop tenants another worker has erased (a live marker). Caller holds _lock."""
        prefixes = tuple(self._markers())
        if not prefixes:
            return
        for k in [k for k in self._tenants if k.startswith(prefixes)]:
            del self._tenants[k]
            self._last_access.pop(k, None)

    @property
    def _marker_dir(self) -> Path:
        return Path(self.config.data_dir) / ".erased"

    def _write_marker(self, prefix: str) -> None:
        """Record the erasure where every worker can see it (DAT-13).

        A per-process dict cannot carry a cross-process fact, and layering rules
        out Valkey here; the L2 index already requires the shared data_dir.
        """
        try:
            self._marker_dir.mkdir(parents=True, exist_ok=True)
            name = hashlib.sha256(prefix.encode()).hexdigest()[:32]
            atomic_write_text(
                self._marker_dir / name,
                json.dumps({"prefix": prefix, "until": _wall_clock() + self.IDLE_TTL_SECONDS}),
            )
        except OSError as exc:
            # end_erase runs in a finally; failing to publish must not mask the
            # erasure's own outcome. This worker's in-memory window still holds.
            log.warning("could not write erasure marker for another worker to see: %s", exc)
        self._marker_cache_at = None

    def _markers(self) -> dict[str, float]:
        """Live erasure markers, prefix -> expiry (epoch). Expired ones are swept."""
        now = time.monotonic()
        if (
            self._marker_cache_at is not None
            and now - self._marker_cache_at < self.ERASED_CACHE_SECONDS
        ):
            return self._marker_cache
        live: dict[str, float] = {}
        wall = _wall_clock()
        try:
            files = list(self._marker_dir.iterdir())
        except OSError:
            files = []
        for f in files:
            try:
                marker = json.loads(f.read_text(encoding="utf-8"))
                if marker["until"] > wall:
                    live[marker["prefix"]] = marker["until"]
                else:
                    f.unlink(missing_ok=True)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        self._marker_cache, self._marker_cache_at = live, now
        return live

    def _evict_lru_locked(self) -> None:
        """Evict the least-recently-used tenant. Caller must hold _lock."""
        if not self._last_access:
            return
        oldest_key = min(self._last_access, key=lambda k: self._last_access[k])
        del self._tenants[oldest_key]
        del self._last_access[oldest_key]

    async def get(self, agent_id: str | None = None) -> dict:
        key = agent_id or "default"
        # GDPR erasure in progress for this owner: wait it out, so a request
        # cannot re-create the tenant from disk files not yet deleted. The
        # wait is outside the lock because erase_owner needs the lock to
        # evict. No await sits between this check and the lock acquisition
        # below, and asyncio.Lock is FIFO, so a get() that passed the check
        # before an erasure began is queued ahead of the erasure's eviction and
        # is evicted by it.
        while (erasing := self._erasing_event(key)) is not None:
            await erasing.wait()
        now = time.monotonic()
        async with self._lock:
            # TTL eviction pass
            self._evict_stale_locked(now)
            self._evict_erased_locked()

            if key in self._tenants:
                self._last_access[key] = now
                return self._tenants[key]

            # First touch: concurrent callers for one tenant share a build task. It
            # runs outside self._lock so disk IO for one tenant never blocks
            # lookups of the others, and belongs to no caller: awaited directly, one
            # caller's timeout cancelled the build for all of them.
            build = self._building.get(key)
            if build is None:
                build = self._building[key] = asyncio.create_task(self._build(key, agent_id))
                build.add_done_callback(lambda t: t.cancelled() or t.exception())

        # None means an erasure discarded the build: look up again.
        return await asyncio.shield(build) or await self.get(agent_id)

    async def _build(self, key: str, agent_id: str | None) -> dict | None:
        """Load a tenant from disk and register it; None if an erasure began meanwhile."""
        try:
            data_dir = get_agent_data_dir(self.config, agent_id)
            l1_dir = data_dir / "cache" / "l1"
            l2_dir = data_dir / "cache" / "l2"

            # L1Cache/L2Index.__init__ each do a synchronous glob+read of their
            # tenant's cache dir (_load()), so construction is offloaded to a
            # thread: first-touch of a new tenant never stalls the event loop.
            def _open() -> tuple:
                for d in (l1_dir, l2_dir):
                    d.mkdir(parents=True, exist_ok=True)
                return (
                    L1Cache(l1_dir, self.config.cache),
                    L2Index(l2_dir, self.config.cache),
                    SessionManager(data_dir, SessionConfig()),
                )

            l1, l2, sessions = await asyncio.to_thread(_open)
            tenant = {
                "data_dir": data_dir,
                "l1": l1,
                "l2": l2,
                "sessions": sessions,
                # Serializes L1/L2 indexing per tenant -- see ingest()'s use
                # of it for why.
                "index_lock": asyncio.Lock(),
            }
            async with self._lock:
                # An erasure that began during the build must not see this
                # tenant resurrected from files it is deleting.
                if self._erasing_event(key) is not None:
                    return None
                if len(self._tenants) >= self.MAX_TENANTS:
                    self._evict_lru_locked()
                self._tenants[key] = tenant
                self._last_access[key] = time.monotonic()
            return tenant
        finally:
            self._building.pop(key, None)

    def _erasing_event(self, key: str) -> asyncio.Event | None:
        for prefix, event in self._erasing.items():
            if key.startswith(prefix):
                return event
        return None

    @property
    def active_tenants(self) -> list[str]:
        return list(self._tenants.keys())

    async def evict_prefix(self, prefix: str) -> list[str]:
        """Drop every in-memory tenant whose key starts with *prefix*.

        `_tenants` is keyed by the raw tenant_key() string (not the sanitized
        disk name), so a plain prefix match against those keys is exact.
        Without this, a tenant already loaded into memory keeps answering
        recall() from its in-memory L1 cache for up to IDLE_TTL_SECONDS after
        its on-disk directory has been removed -- used by GDPR erasure.
        """
        async with self._lock:
            matched = [k for k in self._tenants if k.startswith(prefix)]
            for k in matched:
                del self._tenants[k]
                self._last_access.pop(k, None)
            return matched

    async def begin_erase(self, prefix: str) -> None:
        """Mark *prefix* as being erased: get() for it waits until end_erase().

        Concurrent erasures of the same prefix are serialized. The check and
        the registration have no await between them, so they are atomic on the
        event loop.
        """
        while prefix in self._erasing:
            await self._erasing[prefix].wait()
        self._erasing[prefix] = asyncio.Event()

    def end_erase(self, prefix: str) -> None:
        """Finish an erasure: start the write tombstone and release waiters.

        Called from erase_owner's finally, so the tombstone starts whether the
        erasure succeeded, failed or was cancelled. That is deliberate: after
        a failed or half-finished erasure some of the owner's data is still on
        disk, and letting new writes land in that state would add to data the
        user asked to be erased. Blocking costs only that owner's Neuro writes
        for IDLE_TTL_SECONDS, and a retry of the erasure is never blocked by it.
        """
        self._erased_until[prefix] = time.monotonic() + self.IDLE_TTL_SECONDS
        self._write_marker(prefix)
        self._erasing.pop(prefix).set()

    def is_erased(self, key: str | None) -> bool:
        """True while *key* belongs to an owner that was erased recently.

        Covers an erasure in progress and the IDLE_TTL_SECONDS afterwards. The
        window is per-process and in memory: it is not shared with other
        workers and does not survive a restart.
        """
        if not key:
            return False
        now = time.monotonic()
        for prefix in [p for p, t in self._erased_until.items() if t <= now]:
            del self._erased_until[prefix]
        return any(
            key.startswith(p) for p in (*self._erasing, *self._erased_until, *self._markers())
        )


# ─────────────────────────────────────────────
#  Router Factory
# ─────────────────────────────────────────────


def require_neuro_key(request: Request) -> None:
    """Gate /api/neuro/* to callers holding the shared internal key.

    The pipeline reaches these endpoints over loopback, but they are mounted
    on the public app: ungated, /learn lets anyone write into a tenant's
    memory.

    An unset key is allowed through so local development works with no
    secrets configured; api/__init__.py refuses to start in production when
    the key is empty, so this branch is never the production posture.
    """
    expected = settings.neuro_internal_key
    if not expected:
        return
    provided = request.headers.get("X-Neuro-Key", "")
    if not constant_time_equals(provided, expected):
        raise HTTPException(status_code=403, detail="Neuro access required")


def _run_stored_turn(entries: list[dict], prompt: str) -> bool:
    """Whether a run already stored its own answer to *prompt*."""
    head = f"User: {prompt.strip()}\nAssistant: "
    return any(
        (e.get("metadata") or {}).get("provenance") == "pipeline_synthesis"
        and str(e.get("content", "")).startswith(head)
        for e in entries
    )


def _wall_clock() -> float:
    """Epoch seconds. Erasure markers are shared between processes, and a
    monotonic clock is only meaningful inside one, so their expiry is wall
    time. (Not a latency measurement: those use perf_counter.)"""
    return datetime.now(UTC).timestamp()


def _owned_prefix(owner: str) -> str:
    """The tenant_key prefix common to every agent_id belonging to *owner*.

    tenant_key(owner, agent_id) is always f"{_owned_prefix(owner)}{agent_id or
    'default'}" for a signed-in owner, so this prefix identifies every tenant
    -- in-memory or on disk -- that belongs to them, without knowing their
    agent_ids in advance. Used by NeuroService.erase_owner (GDPR erasure).
    """
    return f"u-{owner}-"


def _is_canonical_owner(owner: str) -> bool:
    """True when *owner* is exactly str(UUID(owner)): lowercase, hyphenated, 36 chars."""
    try:
        return isinstance(owner, str) and str(UUID(owner)) == owner
    except ValueError:
        return False


def tenant_key(owner: str | None, agent_id: str | None) -> str | None:
    """Scope a caller-supplied agent_id to the identity that owns it.

    agent_id is a conversation id that arrives straight from the request body,
    and it alone used to select the memory directory -- so anyone who learned
    another user's conversation id could recall or poison that conversation's
    memory through the Next proxy.

    Binding the owner into the key closes that by construction rather than by
    lookup: the same agent_id under two identities resolves to two different
    tenants, so a guessed id lands the guesser in their own namespace. No
    ownership table to keep in sync, and nothing to forget to check.

    Both branches carry a literal prefix ("u-"/"a-") neither caller controls,
    not just a separator character -- get_agent_data_dir's path sanitizer
    strips everything outside [A-Za-z0-9_-], including a bare "~", so an
    anonymous agent_id could otherwise be crafted to reproduce an owned key
    once the separator was stripped. A fixed prefix survives sanitization and
    the anonymous branch can never emit "u-...", regardless of agent_id.
    """
    if not owner:
        return f"a-{agent_id}" if agent_id else None
    return f"{_owned_prefix(owner)}{agent_id or 'default'}"


def _json_or_raw(line: str) -> object:
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {"unparsed": line}  # a torn append is still the owner's text


def _read_sessions(tenant: Path) -> dict[str, dict]:
    """The tenant's session logs by tier: {tier: {file name: entries}}.

    Hot logs are JSONL, warm ones one JSON summary, cold ones gzipped JSONL. An
    unreadable file raises, like an unreadable index: a shorter export would
    look complete.
    """
    out: dict[str, dict] = {"hot": {}, "warm": {}, "cold": {}}
    root = tenant / "sessions"
    for tier in out:
        for f in sorted((root / tier).glob("*")) if (root / tier).is_dir() else []:
            if f.is_symlink() or not f.is_file():
                continue
            if f.name.endswith(".gz"):
                text = gzip.decompress(f.read_bytes()).decode("utf-8")
            else:
                text = f.read_text(encoding="utf-8")
            out[tier][f.name] = (
                [_json_or_raw(line) for line in text.splitlines() if line.strip()]
                if f.name.endswith((".jsonl", ".jsonl.gz"))
                else json.loads(text)
            )
    return out


class NeuroService:
    """Owns the providers, tenants, and memory tiers.

    Reachable two ways, both hitting this same instance: in-process through
    MemoryPort (the pipeline) and over HTTP through the router below (the
    Next proxy, on behalf of the browser). One instance matters -- L1 is an
    in-memory cache backed by disk, so a second service object would hold a
    divergent copy of it until something forced a reload.
    """

    def __init__(self, config: NeuroConfig | None = None):
        self.config = config or load_config()
        self.reasoner = create_resilient_reasoning(self.config.reasoning)
        self.embedder = create_resilient_embedding(self.config.embedding)
        self.embedder_western = create_resilient_embedding(
            western_embedding_config(self.config.embedding)
        )
        self.tenants = TenantManager(self.config)

    def _embedder_for(self, agent_id: str | None):
        """Western memory stores are embedded by OpenAI only (core/model_policy.py)."""
        return self.embedder_western if model_policy.is_western_memory(agent_id) else self.embedder

    # ── MemoryPort ────────────────────────────────────────────────────────
    async def recall(
        self,
        prompt: str,
        agent_id: str | None = None,
        max_results: int = 5,
        owner: str | None = None,
    ) -> list[dict]:
        resp = await self.recall_chunks(
            RecallRequest(
                prompt=prompt,
                agent_id=agent_id,
                max_results=max_results,
                compression="none",
            ),
            owner=owner,
        )
        # Metadata first so it cannot overwrite the content keys.
        return [
            {**getattr(c, "metadata", {}), "content": c.content, "source": c.source,
             "relevance": c.relevance}
            for c in resp.chunks
        ]

    async def learn(
        self,
        prompt: str,
        response: str,
        agent_id: str | None = None,
        metadata: dict | None = None,
        owner: str | None = None,
    ) -> None:
        await self.ingest(
            LearnRequest(
                prompt=prompt,
                response=response,
                agent_id=agent_id,
                metadata=metadata or {},
            ),
            owner=owner,
        )

    async def erase_owner(self, owner: str) -> dict:
        """Permanently delete every Neuro tenant belonging to *owner* (GDPR Art. 17).

        tenant_key scopes each (owner, agent_id) pair to its own tenant, so a
        signed-in user's memory is not one directory but one per conversation
        they have ever had. This removes all of them: the live in-memory
        tenant (L1 cache, hot sessions) and the on-disk tenant directory (L1
        disk persistence, L2 index, L3/warm+cold session archives) for every
        agent_id this owner has used.

        *owner* must be the canonical string form of a UUID (what the API
        passes: str(user.id)). Tenant keys are f"u-{owner}-{agent_id}" with a
        free-form agent_id, so for arbitrary owners the prefix is ambiguous:
        "alice" would also match "alice-bob"'s tenants. A UUID has a fixed
        length, so no owner's prefix can be the start of another's. Anything
        else is refused rather than risk erasing someone else's data.

        Concurrency: while this runs, get() for the owner's tenants waits, and
        eviction is repeated after the delete, so a request racing the erasure
        cannot keep or re-create the data. For TenantManager.IDLE_TTL_SECONDS
        afterwards, ingest() drops writes for the owner (WARNING logged), so a
        pipeline run that was already in flight cannot re-create memory when
        it finishes. That window is per-process, in memory only: other
        workers and a restart do not know about it. A request that already
        held a tenant when erasure began can still complete one write.

        Returns {"erased": bool, "dirs_removed": int, "tenants_evicted": int,
        "error": str | None}. "erased" is True only when nothing of this
        owner's was left in this process's view of the store, including the
        case where none ever existed. Best-effort per directory: one failure
        is recorded in "error" but does not stop the others from being
        attempted.
        """
        result: dict = {"erased": False, "dirs_removed": 0, "tenants_evicted": 0, "error": None}
        if not _is_canonical_owner(owner):
            result["error"] = "owner must be a canonical UUID string; refusing ambiguous erasure"
            return result

        prefix = _owned_prefix(owner)
        tenants = self.tenants
        await tenants.begin_erase(prefix)
        try:
            evicted = set(await tenants.evict_prefix(prefix))
            errors = await self._remove_owner_dirs(prefix, result)
            # A tenant re-created between the eviction above and the delete
            # would otherwise keep serving erased data from memory.
            evicted.update(await tenants.evict_prefix(prefix))
        finally:
            tenants.end_erase(prefix)

        result["tenants_evicted"] = len(evicted)
        if errors:
            result["error"] = "; ".join(errors)
        else:
            result["erased"] = True
        return result

    async def export_owner(self, owner: str) -> dict:
        """Every L2 memory entry and every session log (hot, warm, cold) of every
        tenant belonging to *owner* (GDPR Art. 20).

        Keyed by tenant directory name. Embeddings are omitted. A tenant whose
        index cannot be read raises: a shorter export would look complete.
        """
        if not _is_canonical_owner(owner):
            raise ValueError("owner must be a canonical UUID string")
        prefix = _owned_prefix(owner)
        agents_dir = Path(self.config.data_dir) / "agents"

        def read() -> dict:
            out: dict = {}
            if not agents_dir.exists():
                return out
            for tenant in sorted(agents_dir.iterdir()):
                if not tenant.name.startswith(prefix) or tenant.is_symlink() or not tenant.is_dir():
                    continue
                entries = []
                index_dirs = {p.parent for name in ("index.json", "index.jsonl") for p in tenant.rglob(name)}
                for index_dir in sorted(index_dirs):
                    for entry in read_l2_entries(index_dir):
                        entries.append({k: entry.get(k) for k in (
                            "id", "content", "source", "metadata", "created_at")})
                out[tenant.name] = {"memory": entries, "sessions": _read_sessions(tenant)}
            return out

        return await asyncio.to_thread(read)

    async def _remove_owner_dirs(self, prefix: str, result: dict) -> list[str]:
        """Delete every <data_dir>/agents/ entry for *prefix*; returns errors."""
        agents_dir = Path(self.config.data_dir) / "agents"
        if not agents_dir.exists():
            return []
        # prefix is "u-<uuid>-": already safe path characters, so the sanitized
        # on-disk name starts with it unchanged.
        try:
            entries = await asyncio.to_thread(lambda: list(agents_dir.iterdir()))
        except OSError as exc:
            return [f"failed to list neuro agents directory: {exc}"]

        errors: list[str] = []
        for entry in entries:
            # Only ever remove an entry directly inside <data_dir>/agents/
            # whose name starts with this owner's prefix -- a misconfigured
            # data_dir or a sanitizer edge case must not turn erasure into
            # rm -rf. A symlink is unlinked, never followed: rmtree refuses
            # them, and the target is not ours to delete.
            if not entry.name.startswith(prefix):
                continue
            try:
                if entry.is_symlink():
                    await asyncio.to_thread(entry.unlink)
                elif entry.is_dir():
                    await asyncio.to_thread(shutil.rmtree, entry)
                else:
                    continue
                result["dirs_removed"] += 1
            except OSError as exc:
                errors.append(f"{entry.name}: {exc}")
        return errors

    # ── Full request/response surface (shared with the router) ────────────
    async def health(self) -> NeuroHealthResponse:
        config, reasoner, embedder, tenants = (
            self.config,
            self.reasoner,
            self.embedder,
            self.tenants,
        )
        r_ok = await reasoner.health_check()
        e_ok = await embedder.health_check()
        total_sessions = {"hot": 0, "warm": 0, "cold": 0}
        tenant_snapshot = list(tenants._tenants.values())
        for t in tenant_snapshot:
            # .stats globs + stats every session file on disk -- offload so
            # health() doesn't block the loop once tenants hold real data.
            s = await asyncio.to_thread(lambda t=t: t["sessions"].stats)
            total_sessions["hot"] += s["hot_sessions"]
            total_sessions["warm"] += s["warm_sessions"]
            total_sessions["cold"] += s["cold_sessions"]

        return NeuroHealthResponse(
            status="ok" if (r_ok and e_ok) else "degraded",
            version="2.1.0",
            timestamp=datetime.now(UTC).isoformat(),
            reasoning={**reasoner.status, "healthy": r_ok},
            embedding={**embedder.status, "healthy": e_ok},
            agents_configured=list(config.agents.keys()),
            active_tenant_count=len(tenants.active_tenants),
            default_persona="default",
            sessions=total_sessions,
        )

    async def recall_chunks(
        self, req: RecallRequest, owner: str | None = None
    ) -> RecallResponse:
        config, embedder, tenants = self.config, self._embedder_for(req.agent_id), self.tenants
        start = time.perf_counter()
        persona = get_persona(config, req.persona, req.agent_id)
        key = tenant_key(owner, req.agent_id)
        if key is None or not req.prompt.strip() or tenants.is_erased(key):
            # A blank query would match every session.
            # No owner and no conversation: no tenant (tenants.get(None) is the
            # shared "default" one, which every anonymous caller could read).
            # Nothing to recall for an owner being / just erased either, and
            # get() would re-create their empty tenant directories.
            return RecallResponse(
                chunks=[],
                total_found=0,
                latency_ms=0.0,
                cache_hits={},
                agent_id=req.agent_id,
                persona=persona.name,
                provider_used=embedder.active_label,
            )
        tenant = await tenants.get(key)
        l1, l2 = tenant["l1"], tenant["l2"]
        sessions = tenant["sessions"]

        all_chunks = []
        # HOT, L1 and L2 read and parse files (a reload re-parses a whole index), so
        # they run off the event loop, which every other request on this worker
        # shares (audit 8 WS5-8: 17-148 ms for the hot scan alone).
        hot_results = await asyncio.to_thread(
            sessions.search_hot, req.prompt, max_results=min(3, req.max_results)
        )
        for hr in hot_results:
            all_chunks.append(
                ContextChunk(
                    content=f"[{hr['timestamp'][:16]}] User: {hr['prompt']}\nAgent: {hr['response']}",
                    source=f"recent-session:{hr['session_id']}",
                    relevance=0.95,
                    cache_tier="HOT",
                )
            )

        query_embedding: list[float] = []
        try:
            query_embedding = await embedder.embed(
                req.prompt, attempt_timeout=TIMEOUTS.EMBEDDING_ATTEMPT
            )
        except Exception as exc:
            if not all_chunks:
                raise
            log.warning("Recall without semantic search, embedding failed: %s", exc)

        # L1/L2 search. A learn writes both tiers, so L2 is asked for enough to
        # replace the entries L1 already returned.
        remaining = req.max_results - len(all_chunks)
        if query_embedding and remaining > 0:
            l1_hits = await asyncio.to_thread(
                l1.search, query_embedding, top_k=remaining, persona=persona,
            )
            l2_hits = await asyncio.to_thread(
                l2.search, query_embedding, top_k=remaining, persona=persona,
            )
            seen = {c.content for c in l1_hits}
            all_chunks.extend(
                [*l1_hits, *(c for c in l2_hits if c.content not in seen)][:remaining]
            )

        # No L3 scan: the maintenance cron archives sessions without a
        # summarizer, so archived summaries were empty, and L3 chunks carried no
        # provenance, which the orchestrator's recall filter drops anyway. L2
        # keeps the learned content (audit 3, L-1).

        # Optional: cross-encoder rerank for higher precision
        if len(all_chunks) > 1 and settings.COHERE_RERANK_ENABLED:
            try:
                all_chunks = await asyncio.wait_for(
                    rerank_memory_chunks(req.prompt, all_chunks, top_k=req.max_results),
                    TIMEOUTS.MEMORY_RERANK,
                )
            except Exception as exc:
                log.warning("Memory rerank failed in recall: %r", exc)

        # Apply compression if requested (results are cached by content hash + level)
        if req.compression != "none":
            for chunk in all_chunks:
                ext = ""
                if ":" in chunk.source:
                    source_parts = chunk.source.split(":")
                    if "." in source_parts[-1]:
                        ext = source_parts[-1].split(".")[-1]
                chunk.content = _cached_compress(chunk.content, ext=ext, level=req.compression)

        latency = (time.perf_counter() - start) * 1000
        return RecallResponse(
            chunks=[RecallChunkResponse(**c.to_dict()) for c in all_chunks],
            total_found=len(all_chunks),
            latency_ms=round(latency, 1),
            cache_hits={},
            agent_id=req.agent_id,
            persona=persona.name,
            provider_used=embedder.active_label,
        )

    @staticmethod
    def _dropped_for_erased_owner(key: str | None, req: LearnRequest) -> LearnResponse:
        log.warning("Dropping learn for erased owner (tenant %s)", key)
        return LearnResponse(
            status="dropped_erased", session_id="", entry_number=0, agent_id=req.agent_id
        )

    async def ingest(self, req: LearnRequest, owner: str | None = None) -> LearnResponse:
        embedder, tenants = self._embedder_for(req.agent_id), self.tenants
        key = tenant_key(owner, req.agent_id)
        if key is None:
            # An anonymous run with no conversation has no tenant of its own;
            # writing to the shared "default" one let any caller read it back.
            return LearnResponse(
                status="dropped_anonymous", session_id="", entry_number=0, agent_id=None
            )
        user_saved = (req.metadata or {}).get("provenance") == "user_saved"
        # Special-category data (GDPR Art. 9) is never stored. Checked here so
        # every way in is covered, the panel's Learn button included. A saved
        # answer is checked too: a follow-up question often names no health word.
        # A false match there costs little, since the run stores its own synthesis.
        texts = (req.prompt, req.response) if user_saved else (req.prompt,)
        if any(match_stakes(text) is StakesDomain.HEALTH for text in texts):
            return LearnResponse(
                status="dropped_health", session_id="", entry_number=0, agent_id=req.agent_id
            )
        # The owner may be erased moments ago (GDPR Art. 17); a run that was
        # already in flight must not write their memory back. Checked again
        # after every await that could span an erasure: get() (waits out one in
        # progress) and embed() (slow provider call).
        if tenants.is_erased(key):
            return self._dropped_for_erased_owner(key, req)
        tenant = await tenants.get(key)
        if tenants.is_erased(key):
            return self._dropped_for_erased_owner(key, req)
        if user_saved and _run_stored_turn(tenant["l2"].entries, req.prompt):
            # A second copy would take another recall slot, without the run and
            # model ids that let a bad lineage be revoked.
            return LearnResponse(
                status="already_saved", session_id="", entry_number=0, agent_id=req.agent_id
            )
        # ingest_async(), not ingest(): this runs inside an async request
        # handler, and SessionManager's own docstring says as much -- the
        # sync ingest() has no await points, so its open()/write()/flush()
        # blocks the whole event loop, stalling every other concurrent
        # request on this worker for the write's duration.
        result = await tenant["sessions"].ingest_async(req.prompt, req.response, req.metadata)

        # Index the exchange for semantic recall. Without this nothing ever
        # writes L1/L2, so /recall degrades to HOT substring matching.
        #
        # The entry goes into both tiers deliberately: L1 is the hot subset
        # (24h TTL, 50 bundles, 0.75 threshold) that ages out, L2 the durable
        # index (500 entries, 0.5 threshold) that keeps it. Recall queries L1
        # first, so recent context matches at high precision before the wider
        # L2 scan. Both writes reuse the one embedding -- this costs a file
        # write, not a second provider call.
        #
        # Best-effort: a dead embedding provider must not fail the ingest.
        #
        # index_lock: L2Index.add() used to rewrite index.json wholesale from an
        # in-memory snapshot taken before the write is handed to a thread --
        # concurrent same-tenant learns raced two such writes with nothing
        # serializing them, and a slower-finishing thread with an earlier
        # (smaller) snapshot could clobber a faster one's, silently dropping
        # entries. Confirmed under real load (20 concurrent learns -> 4
        # entries lost) rather than fixed speculatively.
        try:
            content = f"User: {req.prompt}\nAssistant: {req.response}"
            embedding = await embedder.embed(content)
            source = f"session:{result['session_id']}"
            if tenants.is_erased(key):
                return self._dropped_for_erased_owner(key, req)
            async with tenant["index_lock"]:
                await tenant["l1"].add(
                    content, source=source, embedding=embedding, metadata=req.metadata or {}
                )
                await tenant["l2"].add(
                    content,
                    source=source,
                    embedding=embedding,
                    metadata=req.metadata or {},
                )
            await self._reembed_foreign(tenant, key, embedder, len(embedding))
        except Exception as exc:
            log.warning(
                "Memory indexing failed for learn (session %s): %s", result["session_id"], exc
            )

        return LearnResponse(
            status="learned",
            session_id=result["session_id"],
            entry_number=result["entry_number"],
            agent_id=req.agent_id,
        )

    async def _reembed_foreign(self, tenant: dict, key: str, embedder, dim: int) -> None:
        """Bring back entries a failover stored in another model's vector space.

        Search skips a vector of another size, so without this whatever was
        learned during an outage stayed unfindable for good.
        """
        if getattr(embedder, "failed_over", False):
            return  # *dim* is the fallback's: the other entries are the good ones
        l2 = tenant["l2"]
        foreign = [e for e in l2.entries if e.get("embedding") and len(e["embedding"]) != dim]
        for entry in foreign[-NEURO_REEMBED_PER_LEARN:]:
            vector = await embedder.embed(entry["content"])
            if len(vector) != dim or self.tenants.is_erased(key):
                return
            async with tenant["index_lock"]:
                await l2.add(
                    entry["content"],
                    source=entry.get("source", "l2-memory"),
                    embedding=vector,
                    metadata=entry.get("metadata"),
                    created_at=entry.get("created_at"),
                )

    async def list_sessions(
        self,
        agent_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        owner: str | None = None,
    ) -> dict:
        """List recent session entries for browsing memory."""
        key = tenant_key(owner, agent_id)
        if key is None or self.tenants.is_erased(key):
            return {"entries": [], "total": 0}
        tenant = await self.tenants.get(key)
        # Reads every hot session file on disk -- offload, same reason as
        # the tenant construction and health() fixes above.
        sessions = tenant["sessions"]
        entries = await asyncio.to_thread(sessions.list_recent_entries, limit, offset)
        total = await asyncio.to_thread(sessions.count_hot_entries)
        return {"entries": entries, "total": total}


_service: NeuroService | None = None


def get_neuro_service() -> NeuroService:
    """Return the process-wide NeuroService, building it on first use.

    Injected as the MemoryPort at startup and used by create_neuro_router(),
    so the pipeline and the HTTP endpoints share one set of tenants and one
    L1 cache.
    """
    global _service
    if _service is None:
        _service = NeuroService()
    return _service


def create_neuro_router(config: NeuroConfig | None = None) -> APIRouter:
    """Mount the HTTP surface over a NeuroService.

    Passing *config* builds an isolated service (tests); the default shares
    the process-wide one so HTTP and in-process callers see the same state.
    """
    service = NeuroService(config) if config is not None else get_neuro_service()

    router = APIRouter(prefix="/api/neuro", dependencies=[Depends(require_neuro_key)])

    # Imported lazily: reasoner.api imports this module, so a module-level
    # import would close the cycle.
    from reasoner.api.dependencies import enforce_key_scope, get_optional_user

    def _scoped_owner(scope: str):
        """``_owner``, but an rsn_ key caller must also hold *scope*.

        Recalled memory reaches the owner's future prompts, so a narrow key
        (say ``preset:read``) must not read or write it. Anonymous and session
        callers are unaffected: scopes only narrow what a key may do.
        """

        async def dep(request: Request, owner: str | None = Depends(_owner)) -> str | None:
            user = getattr(request.state, "user", None)
            if user is not None:
                enforce_key_scope(request, user, scope)
            return owner

        return dep

    async def _owner(user=Depends(get_optional_user)) -> str | None:
        """Identity that owns the requested agent_id, or None if anonymous.

        Resolved from credentials by FastAPI -- never from the request body,
        or a caller could just claim someone else's owner and walk straight
        back into the isolation hole this closes.

        Must stay a real dependency: calling get_optional_user(request) by
        hand leaves its Depends(security) default unresolved, so every caller
        would look anonymous and the scoping would be silently inert.
        """
        if not user:
            return None
        return str(getattr(user, "id", "")) or None

    def _store_id(agent_id: str | None, western: bool, owner: str | None) -> str | None:
        """The id a run of this conversation uses, so the panel sees the same store."""
        with model_policy.restrict_blocs(model_policy.WESTERN_BLOCS if western else None):
            return model_policy.memory_agent_id(agent_id, owner)

    @router.get("/health", response_model=NeuroHealthResponse)
    async def health():
        return await service.health()

    @router.post("/recall", response_model=RecallResponse)
    async def recall(
        req: RecallRequest, owner: str | None = Depends(_scoped_owner("history:read"))
    ):
        req.agent_id = _store_id(req.agent_id, req.western, owner)
        return await service.recall_chunks(req, owner=owner)

    @router.post("/learn")
    async def learn(req: LearnRequest, owner: str | None = Depends(_scoped_owner("write"))):
        req.agent_id = _store_id(req.agent_id, req.western, owner)
        # The server says where an entry came from. The caller's own metadata is
        # kept apart, or it could pass its text off as a run's synthesis. The
        # panel's run_id lands there too: unverified, but enough to find the
        # entry when that run is revoked.
        req.metadata = {
            "provenance": "user_saved",
            "schema_version": NEURO_PROVENANCE_SCHEMA_VERSION,
            **({"client": req.metadata} if req.metadata else {}),
        }
        return await service.ingest(req, owner=owner)

    @router.get("/sessions")
    async def list_sessions(
        agent_id: str | None = None,
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0),
        western: bool = False,
        owner: str | None = Depends(_scoped_owner("history:read")),
    ):
        return await service.list_sessions(
            agent_id=_store_id(agent_id, western, owner),
            limit=limit, offset=offset, owner=owner,
        )

    return router

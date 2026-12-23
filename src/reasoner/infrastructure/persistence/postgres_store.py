"""
PostgreSQL Event Store

Production-grade event persistence using PostgreSQL.
Supports:
- High availability
- Read replicas
- Connection pooling
- Advanced querying
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any

from aiocircuitbreaker import CircuitBreaker  # New import
from tenacity import (  # New import
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

try:
    import asyncpg
    _AsyncpgError: type[Exception] = asyncpg.PostgresError
except ImportError:
    asyncpg = None  # type: ignore[assignment]

    class _AsyncpgError(Exception):
        """Sentinel for when asyncpg is not installed.

        Using a dedicated class instead of bare `Exception` prevents
        `except _AsyncpgError` from inadvertently catching unrelated
        errors like KeyError, TypeError, or ValueError in the try blocks.
        """

from cryptography.fernet import InvalidToken

from reasoner.core.constants import DEFAULT_DB_COMMAND_TIMEOUT
from reasoner.core.events.domain_events import (
    ALL_EVENT_TYPES,
    DomainEvent,
)
from reasoner.core.exceptions import EventVersionConflictError
from reasoner.core.ports.crypto_port import EncryptionPort
from reasoner.infrastructure.persistence.event_store import EventStore
from reasoner.infrastructure.persistence.pg_pool import get_shared_pool
from reasoner.security.encryption import get_encryption_service

# Only transient connectivity failures are worth retrying. Anything else
# (CircuitBreakerError, TypeError from serialization, encryption errors) fails
# the same way every time, so retrying only delays the caller.
_TRANSIENT_DB_ERRORS: tuple[type[BaseException], ...] = (OSError, TimeoutError)
if asyncpg is not None:
    _TRANSIENT_DB_ERRORS += (asyncpg.PostgresConnectionError, asyncpg.InterfaceError)

logger = logging.getLogger(__name__)

# Arbitrary, fixed: every process that builds the schema takes the same lock.
_SCHEMA_LOCK_KEY = 0x5265736E

_UniqueViolation: type[Exception] = (
    asyncpg.UniqueViolationError if asyncpg is not None else _AsyncpgError
)

_VERSION_INDEX_DDL = """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_events_aggregate_version
        ON events(aggregate_id, aggregate_type, version) WHERE version > 0
"""

# For a database Alembic did not build. `updated_at` is set by the aggregate upsert
# itself, so there is no trigger here: its function and trigger DDL raced across workers.
_BOOT_SCHEMA_DDL = """
    CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

    CREATE TABLE IF NOT EXISTS events (
        id BIGSERIAL,
        event_id UUID NOT NULL,
        event_type VARCHAR(100) NOT NULL,
        aggregate_id VARCHAR(255) NOT NULL,
        aggregate_type VARCHAR(50) NOT NULL DEFAULT 'pipeline',
        version INTEGER NOT NULL,
        timestamp DOUBLE PRECISION NOT NULL,
        payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (id, aggregate_type)
    ) PARTITION BY LIST (aggregate_type);

    CREATE TABLE IF NOT EXISTS events_pipeline
        PARTITION OF events FOR VALUES IN ('pipeline');
    CREATE TABLE IF NOT EXISTS events_widget
        PARTITION OF events FOR VALUES IN ('widget');
    CREATE TABLE IF NOT EXISTS events_memory
        PARTITION OF events FOR VALUES IN ('memory');
    CREATE TABLE IF NOT EXISTS events_generic
        PARTITION OF events FOR VALUES IN ('generic');
    -- Catches 'saas' and any aggregate type added later.
    CREATE TABLE IF NOT EXISTS events_default
        PARTITION OF events DEFAULT;

    -- A unique constraint on a partitioned table must include the partition key.
    CREATE UNIQUE INDEX IF NOT EXISTS uq_events_event_id_type
        ON events(event_id, aggregate_type);

    CREATE INDEX IF NOT EXISTS idx_events_aggregate
        ON events(aggregate_id, version);
    -- No idx_events_type (payload is ciphertext) and no GIN on _blind_index (nothing
    -- searches it): an index nobody reads only slows every insert.
    CREATE INDEX IF NOT EXISTS idx_events_timestamp
        ON events(timestamp DESC);
    CREATE INDEX IF NOT EXISTS idx_events_created
        ON events(created_at DESC);

    CREATE TABLE IF NOT EXISTS aggregates (
        aggregate_id VARCHAR(255) PRIMARY KEY,
        aggregate_type VARCHAR(50) NOT NULL,
        current_version INTEGER NOT NULL DEFAULT 0,
        status VARCHAR(50) NOT NULL DEFAULT 'pending',
        problem TEXT,
        preset VARCHAR(100),
        method VARCHAR(100),
        metadata JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_aggregates_status ON aggregates(status);
    CREATE INDEX IF NOT EXISTS idx_aggregates_type ON aggregates(aggregate_type);
    CREATE INDEX IF NOT EXISTS idx_aggregates_created ON aggregates(created_at DESC);

    CREATE TABLE IF NOT EXISTS snapshots (
        aggregate_id VARCHAR(255) PRIMARY KEY,
        version INTEGER NOT NULL,
        state JSONB NOT NULL,
        snapshot_type VARCHAR(50) DEFAULT 'full',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS read_models (
        model_name VARCHAR(100) NOT NULL,
        model_key VARCHAR(255) NOT NULL,
        data JSONB NOT NULL,
        version INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (model_name, model_key)
    );

    CREATE TABLE IF NOT EXISTS pipeline_owners (
        pipeline_id TEXT PRIMARY KEY,
        user_id TEXT,
        run_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_pipeline_owners_user ON pipeline_owners(user_id);
"""


class PostgreSQLEventStore:
    """
    PostgreSQL-based event store for production.
    
    Features:
    - Connection pooling (asyncpg)
    - Read replica support
    - Advanced indexing (Limited for encrypted fields)
    - Full-text search (Limited for encrypted fields)
    - Partitioning for large datasets
    """

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 20,  # v3.4: C5 — raised from 10 to match UVICORN_WORKERS
        use_read_replica: bool = False,
        read_replica_url: str | None = None,
        circuit_breaker_enabled: bool = True,
    ):
        self.connection_string = connection_string
        self.pool_size = pool_size
        self.use_read_replica = use_read_replica
        self.read_replica_url = read_replica_url

        self._pool = None
        self._read_pool = None
        # The loop initialize() took _pool on. None for a pool set from outside.
        self._pool_loop: asyncio.AbstractEventLoop | None = None
        self._init_lock = asyncio.Lock()
        self._encryption: EncryptionPort = get_encryption_service()

        # Initialize circuit breaker.
        # aiocircuitbreaker.CircuitBreaker's constructor is
        # (failure_threshold, recovery_timeout, ...) -- this previously
        # passed fail_max/reset_timeout (pybreaker's kwarg names, not this
        # library's), which raised TypeError on every construction, making
        # PostgreSQLEventStore entirely unconstructable.
        self._circuit_breaker = (
            CircuitBreaker(failure_threshold=5, recovery_timeout=30)
            if circuit_breaker_enabled
            else None
        )

    async def initialize(self) -> None:
        """Initialize connection pools. Idempotent."""
        import asyncpg

        if self._pool is not None:
            return

        # Primary pool (read-write): the shared per-worker pool, sized by
        # DB_POOL_SIZE (pool_size is kept for compatibility). It is closed by
        # close_shared_pools(), not by close(). It is published in _pool only
        # once the schema exists: _ready() hands out a set _pool without the
        # lock, so publishing it earlier let a concurrent first save write to
        # tables not yet created.
        pool = await get_shared_pool(self.connection_string)

        # Read replica pool (optional). A failure propagates so callers can
        # retry; the shared primary pool stays open for the other adapters.
        if self.use_read_replica and self.read_replica_url:
            self._read_pool = await asyncpg.create_pool(
                dsn=self.read_replica_url,
                min_size=2,
                max_size=self.pool_size,
                command_timeout=DEFAULT_DB_COMMAND_TIMEOUT,
            )

        # Initialize schema. On failure _pool stays None, so the next call
        # retries instead of leaving the schema unbuilt until restart.
        try:
            await self._init_schema(pool)
        except Exception:
            if self._read_pool is not None:
                await self._read_pool.close()
                self._read_pool = None
            raise
        self._pool, self._pool_loop = pool, asyncio.get_running_loop()

    async def _ready(self) -> Any:
        """The primary pool, initialized on first use.

        get_event_store() built this store and nothing called initialize(), so
        _pool stayed None and every save raised AttributeError (retried three
        times with backoff). A Postgres deployment persisted no events (PER-1).
        Initializing here covers every entry point: API, CLI, headless and the
        event bus.
        """
        if self._pool_loop is not None and self._pool_loop is not asyncio.get_running_loop():
            # A pool belongs to the loop it was opened on: one store used across
            # asyncio.run() calls must take the shared pool for the new loop.
            # pg_pool terminates the old shared pool; the read pool is ours.
            # terminate() is synchronous, so it works with the old loop gone.
            if self._read_pool is not None:
                try:
                    self._read_pool.terminate()
                except Exception as exc:
                    logger.warning("Could not terminate the old read-replica pool: %s", exc)
            self._pool = self._read_pool = self._pool_loop = None
            self._init_lock = asyncio.Lock()
        if self._pool is None:
            async with self._init_lock:
                await self.initialize()
        return self._pool

    async def _init_schema(self, pool: Any) -> None:
        """Create the schema on a database Alembic has not built.

        Alembic owns the schema (audit 8 WS6-1). A database with ``alembic_version``
        is left alone: running this DDL from every worker at once failed 6 or 7 of 8
        boots, because ``CREATE OR REPLACE FUNCTION`` and ``DROP/CREATE TRIGGER``
        race each other ("tuple concurrently updated"). Anything else (a development
        or test database) is built once at a time, under an advisory lock.
        """
        async with pool.acquire(timeout=10.0) as conn:
            if await conn.fetchval("SELECT to_regclass('alembic_version') IS NOT NULL"):
                return
            await conn.execute("SELECT pg_advisory_lock($1)", _SCHEMA_LOCK_KEY)
            try:
                await conn.execute(_BOOT_SCHEMA_DDL)
                try:
                    await conn.execute(_VERSION_INDEX_DDL)
                except _UniqueViolation:
                    logger.error(
                        "events holds duplicate (aggregate, version) rows: the unique "
                        "version index was not created"
                    )
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", _SCHEMA_LOCK_KEY)

    @retry(
        retry=retry_if_exception_type(_TRANSIENT_DB_ERRORS),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        reraise=True,
    )
    async def save_events(self, events: list[DomainEvent]) -> None:
        """
        Save events atomically.
        
        Raises:
            asyncpg.Error: If database operation fails
            json.JSONDecodeError: If event payload cannot be serialized
            ConnectionError: If database connection is unavailable
        """
        import logging
        logger = logging.getLogger(__name__)

        # If circuit breaker is enabled, wrap the operation with it.
        # aiocircuitbreaker.CircuitBreaker is NOT an async context manager
        # (it has only sync __enter__/__exit__); use .call(coro_fn, *args),
        # which applies the breaker's sync `with self:` around an awaited
        # call. `async with self._circuit_breaker` raised TypeError on every
        # invocation -- previously never reached because the breaker failed
        # to construct at all (fixed in the prior commit), now it would.
        # A version conflict is the caller's failure, not the database's, so it is
        # carried out of the breaker's `call` instead of counting toward opening it.
        conflict: EventVersionConflictError | None = None

        async def attempt() -> None:
            nonlocal conflict
            try:
                await self._save_events_internal(events)
            except EventVersionConflictError as exc:
                conflict = exc

        if self._circuit_breaker:
            await self._circuit_breaker.call(attempt)
        else:
            await attempt()
        if conflict is not None:
            raise conflict

    async def _save_events_internal(self, events: list[DomainEvent]) -> None:
        """
        Internal method for saving events, allowing external decorators to wrap it.
        """
        try:
            async with (await self._ready()).acquire(timeout=10.0) as conn:
                async with conn.transaction():
                    for event in events:
                        # Serialize and ENCRYPT payload (Phase 3: E2EE)
                        raw_payload = {
                            k: v for k, v in asdict(event).items()
                            if k not in ('event_id', 'event_type', 'aggregate_id',
                                         'version', 'timestamp')
                        }
                        payload_json = json.dumps(raw_payload)
                        encrypted_payload = self._encryption.encrypt(payload_json)

                        # Generate blind indexes from the textual content of the raw_payload
                        blind_indexes: list[str] = []
                        if isinstance(raw_payload, dict):
                            # Focus on common textual fields for blind indexing
                            text_to_index = []
                            for key in ['problem', 'content', 'rationale', 'summary', 'message']:
                                if key in raw_payload and isinstance(raw_payload[key], str):
                                    text_to_index.append(raw_payload[key])
                            if text_to_index:
                                blind_indexes = self._encryption.generate_blind_index(" ".join(text_to_index))

                        final_payload = {
                            "_e": encrypted_payload,
                            "_blind_index": blind_indexes # Store blind indexes
                        }

                        # Determine aggregate type
                        aggregate_type = self._get_aggregate_type(event.event_type)

                        # Insert event
                        await conn.execute("""
                            INSERT INTO events
                            (event_id, event_type, aggregate_id, aggregate_type,
                             version, timestamp, payload, created_at)
                            VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                            ON CONFLICT (event_id, aggregate_type) DO NOTHING
                        """,
                            event.event_id,
                            event.event_type.value,
                            event.aggregate_id,
                            aggregate_type,
                            event.version,
                            event.timestamp,
                            json.dumps(final_payload),
                        )

                        # Read model of the replayed stream only; see
                        # EventStore.save_events for why version 0 is skipped.
                        if event.version > 0:
                            await self._update_aggregate(conn, event, aggregate_type)
        except _UniqueViolation as e:
            # The partial unique index on (aggregate, type, version); the event_id
            # key is handled by ON CONFLICT DO NOTHING, so this one is the version.
            if "version" in (getattr(e, "constraint_name", None) or ""):
                raise EventVersionConflictError(
                    "An event with this aggregate version already exists",
                    details={"constraint": e.constraint_name},
                ) from e
            logger.error(f"PostgreSQL error saving events: {e}")
            raise
        except _AsyncpgError as e:
            logger.error(f"PostgreSQL error saving events: {e}")
            raise
        except json.JSONDecodeError as e:
            logger.error(f"Failed to serialize event payload: {e}")
            raise
        except ConnectionError as e:
            logger.error(f"Database connection error: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error saving events: {e}")
            raise

    _get_aggregate_type = EventStore._get_aggregate_type  # identical copy, shared

    async def _update_aggregate(
        self,
        conn: Any,
        event: DomainEvent,
        aggregate_type: str,
    ) -> None:
        """Update aggregate state."""
        from reasoner.core.events.domain_events import (
            PipelineCancelled,
            PipelineCompleted,
            PipelineFailed,
            PipelineStarted,
        )

        problem = preset = method = status = None

        if isinstance(event, PipelineStarted):
            # Encrypt sensitive problem field (Phase 3: E2EE)
            problem = self._encryption.encrypt(event.problem)
            preset = event.preset
            method = event.method
            status = "running"
        elif isinstance(event, PipelineCompleted):
            status = "completed"
        elif isinstance(event, PipelineFailed):
            status = "failed"
        elif isinstance(event, PipelineCancelled):
            status = "cancelled"

        # Upsert aggregate. Version only moves forward, and only an event that
        # carries a status ($8) changes it. EXCLUDED.status is never NULL (an
        # insert writes "running"), so the old COALESCE let any late phase
        # event flip a completed run back to running at a lower version. The
        # SQLite store already did this right (PER-4). A terminal status is
        # absorbing, as in RunLifecycle: the bus's audit copies land in any
        # order, and a late PipelineStarted copy reopened a finished run.
        await conn.execute("""
            INSERT INTO aggregates 
            (aggregate_id, aggregate_type, current_version, status, 
             problem, preset, method, metadata, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, '{}', NOW(), NOW())
            ON CONFLICT (aggregate_id) DO UPDATE SET
                current_version = GREATEST(aggregates.current_version, EXCLUDED.current_version),
                status = CASE WHEN aggregates.status IN ('completed', 'failed', 'cancelled')
                              THEN aggregates.status ELSE COALESCE($8, aggregates.status) END,
                problem = COALESCE(EXCLUDED.problem, aggregates.problem),
                preset = COALESCE(EXCLUDED.preset, aggregates.preset),
                method = COALESCE(EXCLUDED.method, aggregates.method),
                updated_at = NOW()
        """,
            event.aggregate_id,
            aggregate_type,
            event.version,
            status or "running",
            problem,
            preset,
            method,
            status,
        )

    async def get_events(
        self,
        aggregate_id: str,
        from_version: int = 0,
    ) -> list[DomainEvent]:
        """Get events for an aggregate."""
        pool = await self._ready()
        pool = self._read_pool if (self.use_read_replica and self._read_pool is not None) else pool

        async with pool.acquire(timeout=10.0) as conn:
            rows = await conn.fetch("""
                SELECT * FROM events
                WHERE aggregate_id = $1 AND version > $2
                ORDER BY version ASC
            """, aggregate_id, from_version)

            events = []
            for row in rows:
                event = await self._deserialize_event(row)
                if event is not None:
                    events.append(event)
            return events

    async def _publish_error_or_persist(self, error_event: DomainEvent, label: str) -> None:
        """Publish error event to bus; persist directly to event store if bus is unavailable."""
        from reasoner.application.event_bus.bus import get_event_bus
        try:
            bus = get_event_bus()
            await asyncio.wait_for(bus.publish(error_event), timeout=5.0)
        except Exception as exc:
            logger.error(
                "%s: bus publish failed (%s) — persisting error event directly to store",
                label, exc,
            )
            try:
                if self._pool is not None:
                    await self.save_events([error_event])
            except Exception as db_exc:
                logger.error(
                    "%s: error event lost — bus and direct persist both failed: "
                    "bus_err=%s db_err=%s aggregate=%s version=%s event_id=%s",
                    label, exc, db_exc,
                    error_event.aggregate_id, error_event.version, error_event.event_id,
                )

    async def _deserialize_event(self, row: Any) -> DomainEvent | None:
        """Deserialize database row to event. Decrypts payload if necessary (Phase 3)."""
        from reasoner.core.events.domain_events import event_from_payload

        try:
            payload = json.loads(row["payload"])

            # Check for encrypted payload (Phase 3: E2EE)
            if "_e" in payload:
                decrypted_json = self._encryption.decrypt(payload["_e"])
                payload = json.loads(decrypted_json)

            event_type_str = row["event_type"]
            event_type = ALL_EVENT_TYPES.get(event_type_str)
            if event_type is None:
                logger.warning(
                    "Unknown event type '%s' (aggregate %s v%s) — skipping",
                    event_type_str, row["aggregate_id"], row["version"],
                )
                return None
            event = event_from_payload(event_type, row["aggregate_id"], row["version"], payload)

            # Override fields
            object.__setattr__(event, 'event_id', row["event_id"])
            object.__setattr__(event, 'timestamp', row["timestamp"])

            return event
        except InvalidToken as exc:
            # Deliberately NOT downgraded to "skip this event": silently
            # dropping an undecryptable event truncates aggregate history and
            # replay would rebuild a wrong-but-plausible state.
            raise RuntimeError(
                f"Cannot decrypt event {row.get('event_id')} "
                f"(aggregate {row.get('aggregate_id')} v{row.get('version')}): "
                f"ENCRYPTION_KEY does not match the key this event was written with. "
                f"Append the original key to the ENCRYPTION_KEY list to decrypt it."
            ) from exc
        except Exception as exc:
            # Same policy as InvalidToken above: dropping the event made replay
            # rebuild a shorter, wrong-but-plausible history, and the error
            # event written here landed at the bad row's version, so the
            # aggregate held two events at one version (P-1).
            raise RuntimeError(
                f"Cannot read event {row.get('event_id')} "
                f"(aggregate {row.get('aggregate_id')} v{row.get('version')}): {exc}"
            ) from exc

    async def list_pipelines(
        self,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        aggregate_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List pipelines with filtering.

        ``aggregate_ids`` limits the list to an owner's pipelines. An empty
        sequence matches nothing and runs no query; None means all.
        """
        if aggregate_ids is not None and not aggregate_ids:
            return []
        pool = await self._ready()
        pool = self._read_pool if (self.use_read_replica and self._read_pool is not None) else pool

        async with pool.acquire(timeout=10.0) as conn:
            query = """
                SELECT * FROM aggregates
                WHERE aggregate_type = 'pipeline'
            """
            params = []

            if status:
                params.append(status)
                query += f" AND status = ${len(params)}"
            if aggregate_ids is not None:
                params.append(list(aggregate_ids))
                query += f" AND aggregate_id = ANY(${len(params)}::text[])"

            params.append(limit)
            query += f" ORDER BY created_at DESC, aggregate_id LIMIT ${len(params)}"
            params.append(offset)
            query += f" OFFSET ${len(params)}"

            rows = await conn.fetch(query, *params)

            results = []
            for row in rows:
                # Passes legacy plaintext through, but raises on a key
                # mismatch rather than returning ciphertext to the caller.
                problem = self._encryption.decrypt_optional(row["problem"])

                results.append({
                    "aggregate_id": row["aggregate_id"],
                    "status": row["status"],
                    "problem": problem,
                    "preset": row["preset"],
                    "method": row["method"],
                    "version": row["current_version"],
                    "created_at": row["created_at"].isoformat(),
                    "updated_at": row["updated_at"].isoformat(),
                })
            return results

    async def count_pipelines(
        self,
        status: str | None = None,
        aggregate_ids: Sequence[str] | None = None,
    ) -> int:
        """Count pipelines matching the same filters as ``list_pipelines``."""
        if aggregate_ids is not None and not aggregate_ids:
            return 0
        pool = await self._ready()
        pool = self._read_pool if (self.use_read_replica and self._read_pool is not None) else pool

        query = "SELECT COUNT(*) FROM aggregates WHERE aggregate_type = 'pipeline'"
        params: list[Any] = []
        if status:
            params.append(status)
            query += f" AND status = ${len(params)}"
        if aggregate_ids is not None:
            params.append(list(aggregate_ids))
            query += f" AND aggregate_id = ANY(${len(params)}::text[])"
        async with pool.acquire(timeout=10.0) as conn:
            return int(await conn.fetchval(query, *params))

    async def get_aggregate_state(self, aggregate_id: str) -> dict[str, Any] | None:
        """The aggregate's row, shaped as ``EventStore.get_aggregate_state`` returns it.

        Read from the primary, never the replica: a resumed run numbers its next
        event from ``version``, and a lagging replica would make every append
        conflict with an event already stored.
        """
        pool = await self._ready()
        async with pool.acquire(timeout=10.0) as conn:
            row = await conn.fetchrow(
                "SELECT * FROM aggregates WHERE aggregate_id = $1", aggregate_id
            )
        if row is None:
            return None
        return {
            "aggregate_id": row["aggregate_id"],
            "type": row["aggregate_type"],
            "version": row["current_version"],
            "status": row["status"],
            "problem": self._encryption.decrypt_optional(row["problem"]),
            "preset": row["preset"],
            "method": row["method"],
        }

    async def count_events(self, aggregate_id: str) -> int:
        """Count an aggregate's events, as ``EventStore.count_events`` does."""
        pool = await self._ready()
        async with pool.acquire(timeout=10.0) as conn:
            return int(await conn.fetchval(
                "SELECT COUNT(*) FROM events WHERE aggregate_id = $1", aggregate_id
            ))

    @retry(
        retry=retry_if_exception_type(_TRANSIENT_DB_ERRORS),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        reraise=True,
    )
    async def save_snapshot(
        self,
        aggregate_id: str,
        version: int,
        state: dict[str, Any],
        snapshot_type: str = "full",
    ) -> None:
        """
        Save aggregate snapshot.
        
        Args:
            aggregate_id: ID of the aggregate
            version: Version number
            state: State dictionary
            snapshot_type: Type of snapshot
            
        Raises:
            asyncpg.Error: If database operation fails
            json.JSONDecodeError: If state cannot be serialized
        """
        import logging
        logger = logging.getLogger(__name__)

        # If circuit breaker is enabled, wrap the operation with it.
        # See save_events for why this is .call(...) and not `async with`.
        if self._circuit_breaker:
            await self._circuit_breaker.call(
                self._save_snapshot_internal, aggregate_id, version, state, snapshot_type
            )
        else:
            await self._save_snapshot_internal(aggregate_id, version, state, snapshot_type)

    async def _save_snapshot_internal(
        self,
        aggregate_id: str,
        version: int,
        state: dict[str, Any],
        snapshot_type: str = "full",
    ) -> None:
        """
        Internal method for saving snapshots, allowing external decorators to wrap it.
        """
        try:
            # Encrypt snapshot state (Phase 3: E2EE). Snapshots are large,
            # repetitive JSON, so compress before encrypting.
            state_json = json.dumps(state)
            encrypted_state = self._encryption.encrypt(state_json, compress=True)
            final_state = {"_e": encrypted_state}

            async with (await self._ready()).acquire(timeout=10.0) as conn:
                await conn.execute("""
                    INSERT INTO snapshots
                    (aggregate_id, version, state, snapshot_type, created_at)
                    VALUES ($1, $2, $3, $4, NOW())
                    ON CONFLICT (aggregate_id) DO UPDATE SET
                        version = EXCLUDED.version,
                        state = EXCLUDED.state
                """, aggregate_id, version, json.dumps(final_state), snapshot_type)
        except _AsyncpgError as e:
            logger.error(f"PostgreSQL error saving snapshot for {aggregate_id}: {e}")
            raise
        except (TypeError, ValueError) as e:
            logger.error(f"Failed to serialize state for {aggregate_id}: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error saving snapshot for {aggregate_id}: {e}")
            raise

    async def get_snapshot(
        self,
        aggregate_id: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """Get latest snapshot."""
        async with (await self._ready()).acquire(timeout=10.0) as conn:
            row = await conn.fetchrow("""
                SELECT version, state FROM snapshots 
                WHERE aggregate_id = $1
            """, aggregate_id)

            if row:
                try:
                    state = json.loads(row["state"])
                    # Check for encryption (Phase 3: E2EE)
                    if isinstance(state, dict) and "_e" in state:
                        decrypted_json = self._encryption.decrypt(state["_e"])
                        state = json.loads(decrypted_json)
                    return row["version"], state
                except json.JSONDecodeError as exc:
                    logger.error(
                        "Corrupted snapshot data for aggregate %s: JSONDecodeError: %s",
                        aggregate_id, exc,
                    )
                    from reasoner.core.events.domain_events import PipelineEventType, make_event
                    error_event = make_event(
                        PipelineEventType.ERROR_OCCURRED,
                        aggregate_id=aggregate_id,
                        version=0,  # an audit row: a real version would repeat one in the stream
                        error_type="JSONDecodeError",
                        error_message=f"Corrupt snapshot: {exc}",
                    )
                    await self._publish_error_or_persist(error_event, "postgres_store get_snapshot")
                    return None
            return None

    # ─────────────────────────────────────────────────────────────────────
    # CQRS READ MODEL OPERATIONS
    # ─────────────────────────────────────────────────────────────────────

    async def save_read_model(
        self,
        model_name: str,
        model_key: str,
        data: dict[str, Any],
        version: int = 0,
    ) -> None:
        """
        Save denormalized read model. Encrypts data (Phase 3: E2EE).
        """
        import logging
        logger = logging.getLogger(__name__)

        try:
            # Encrypt read model data (Phase 3: E2EE). Compress first — read
            # models are denormalized JSON with the same redundancy profile
            # as snapshots.
            data_json = json.dumps(data)
            encrypted_data = self._encryption.encrypt(data_json, compress=True)
            final_data = {"_e": encrypted_data}

            async with (await self._ready()).acquire(timeout=10.0) as conn:
                await conn.execute("""
                    INSERT INTO read_models
                    (model_name, model_key, data, version, updated_at)
                    VALUES ($1, $2, $3, $4, NOW())
                    ON CONFLICT (model_name, model_key) DO UPDATE SET
                        data = EXCLUDED.data,
                        version = EXCLUDED.version,
                        updated_at = NOW()
                """, model_name, model_key, json.dumps(final_data), version)
        except _AsyncpgError as e:
            logger.error(f"PostgreSQL error saving read model {model_name}/{model_key}: {e}")
            raise
        except (TypeError, ValueError) as e:
            logger.error(f"Failed to serialize read model data: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error saving read model {model_name}/{model_key}: {e}")
            raise

    async def get_read_model(
        self,
        model_name: str,
        model_key: str,
    ) -> dict[str, Any] | None:
        """Get denormalized read model. Decrypts data (Phase 3: E2EE)."""
        pool = await self._ready()
        pool = self._read_pool if (self.use_read_replica and self._read_pool is not None) else pool

        async with pool.acquire(timeout=10.0) as conn:
            row = await conn.fetchrow("""
                SELECT data, version FROM read_models 
                WHERE model_name = $1 AND model_key = $2
            """, model_name, model_key)

            if row:
                try:
                    data = json.loads(row["data"])
                    # Check for encryption (Phase 3: E2EE)
                    if isinstance(data, dict) and "_e" in data:
                        decrypted_json = self._encryption.decrypt(data["_e"])
                        data = json.loads(decrypted_json)
                    return data
                except json.JSONDecodeError as exc:
                    logger.error(
                        "Corrupted read model data for %s/%s: JSONDecodeError: %s",
                        model_name, model_key, exc,
                    )
                    from reasoner.core.events.domain_events import PipelineEventType, make_event
                    error_event = make_event(
                        PipelineEventType.ERROR_OCCURRED,
                        aggregate_id=model_key,
                        version=0,  # an audit row, as in get_snapshot
                        error_type="JSONDecodeError",
                        error_message=f"Corrupt read model: {exc}",
                        context={"model_name": model_name, "model_key": model_key},
                    )
                    await self._publish_error_or_persist(error_event, "postgres_store get_read_model JSONDecodeError")
                    return None
                except ValueError as exc:
                    logger.error(
                        "Corrupted read model data for %s/%s: ValueError: %s",
                        model_name, model_key, exc,
                    )
                    from reasoner.core.events.domain_events import PipelineEventType, make_event
                    error_event = make_event(
                        PipelineEventType.ERROR_OCCURRED,
                        aggregate_id=model_key,
                        version=0,  # an audit row, as in get_snapshot
                        error_type="ValueError",
                        error_message=f"Corrupt read model: {exc}",
                        context={"model_name": model_name, "model_key": model_key},
                    )
                    await self._publish_error_or_persist(error_event, "postgres_store get_read_model ValueError")
                    return None
            return None

    async def get_stats(self) -> dict[str, Any]:
        """Get event store statistics."""
        pool = await self._ready()
        pool = self._read_pool if (self.use_read_replica and self._read_pool is not None) else pool

        async with pool.acquire(timeout=10.0) as conn:
            # Total events
            total_events = await conn.fetchval("SELECT COUNT(*) FROM events")

            # Total aggregates
            total_aggregates = await conn.fetchval("SELECT COUNT(*) FROM aggregates")

            # By status
            by_status_rows = await conn.fetch("""
                SELECT status, COUNT(*) as count 
                FROM aggregates 
                GROUP BY status
            """)
            by_status = {row["status"]: row["count"] for row in by_status_rows}

            # By type
            by_type_rows = await conn.fetch("""
                SELECT aggregate_type, COUNT(*) as count 
                FROM aggregates 
                GROUP BY aggregate_type
            """)
            by_type = {row["aggregate_type"]: row["count"] for row in by_type_rows}

            return {
                "total_events": total_events,
                "total_aggregates": total_aggregates,
                "by_status": by_status,
                "by_type": by_type,
                "storage": "postgresql",
            }

    async def delete_aggregate(self, aggregate_id: str) -> None:
        """
        Delete aggregate and all events (GDPR).
        
        Args:
            aggregate_id: ID of the aggregate to delete
            
        Raises:
            asyncpg.Error: If database operation fails
        """
        import logging
        logger = logging.getLogger(__name__)

        try:
            async with (await self._ready()).acquire(timeout=10.0) as conn:
                async with conn.transaction():
                    await conn.execute("""
                        DELETE FROM events WHERE aggregate_id = $1
                    """, aggregate_id)
                    await conn.execute("""
                        DELETE FROM aggregates WHERE aggregate_id = $1
                    """, aggregate_id)
                    await conn.execute("""
                        DELETE FROM snapshots WHERE aggregate_id = $1
                    """, aggregate_id)
                    await conn.execute("""
                        DELETE FROM read_models WHERE model_key = $1
                    """, aggregate_id)
            # Ownership is removed after the events: a failure here is a failed erase,
            # and the surviving row lets the erase be retried.
            from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
                get_pipeline_ownership_repo,
            )
            await get_pipeline_ownership_repo().delete_owner(aggregate_id)
            logger.info(f"Aggregate {aggregate_id} and all related data deleted")
        except _AsyncpgError as e:
            logger.error(f"PostgreSQL error deleting aggregate {aggregate_id}: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error deleting aggregate {aggregate_id}: {e}")
            raise

    async def list_aggregate_ids_for_user(self, user_id: str) -> list[str]:
        """Return all aggregate IDs for a given user (GDPR erasure support).

        This method was previously entirely absent from PostgreSQLEventStore
        (only EventStore, the SQLite backend, had it), so data_eraser.py's
        call to it raised AttributeError on any deployment running
        EVENT_STORE_BACKEND=postgres -- caught by the caller's broad except,
        but combined with a separate receipt-construction bug meant the
        erasure receipt could still claim "completed" via cache eviction
        alone, while the user's actual pipeline data was never touched.

        The aggregates table here has no user_id column -- ownership was
        never tracked in either event-store backend's own schema, only in
        the separate ownership store, which get_pipeline_ownership_repo()
        resolves to the ``pipeline_owners`` table when the event store is
        Postgres.
        """
        from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
            ensure_pipeline_ownership_backfilled,
            get_pipeline_ownership_repo,
        )
        await ensure_pipeline_ownership_backfilled()
        repo = get_pipeline_ownership_repo()
        return await repo.list_pipeline_ids_for_user(user_id)

    async def prune_events_before(
        self,
        cutoff: datetime,
        batch_size: int = 500,
    ) -> int:
        """Delete events older than cutoff that are covered by a snapshot.

        Uses a CTE to work around the PostgreSQL restriction that partitioned
        tables do not support LIMIT in a top-level DELETE statement.

        Returns:
            Number of event rows deleted.
        """
        async with (await self._ready()).acquire(timeout=10.0) as conn:
            result = await conn.execute(
                """
                WITH to_delete AS (
                    SELECT e.id
                    FROM events e
                    INNER JOIN snapshots s ON s.aggregate_id = e.aggregate_id
                    WHERE e.version <= s.version
                      AND e.created_at < $1
                    ORDER BY e.created_at ASC
                    LIMIT $2
                )
                DELETE FROM events
                WHERE id IN (SELECT id FROM to_delete)
                """,
                cutoff,
                batch_size,
            )
            # asyncpg returns "DELETE N" string
            deleted = int(result.split()[-1]) if result else 0

            # Nothing saves snapshots, so the pass above never matches. Delete
            # versioned history of aggregates untouched since the cutoff, crashed
            # runs included (a live run updates its row on every event); version-0
            # audit rows are left to prune_audit_events_before. Every aggregate
            # type is in scope: saas, widget and memory rows are never replayed,
            # and their events fall under the same EVENT_RETENTION_DAYS.
            # Whole aggregates only, so the last one may pass batch_size: a run
            # cut between two batches has a version gap, which replay rejects.
            if deleted < batch_size:
                result = await conn.execute(
                    """
                    WITH due AS (
                        SELECT a.aggregate_id, COUNT(*) AS n,
                               SUM(COUNT(*)) OVER (
                                   ORDER BY a.updated_at, a.aggregate_id
                               ) AS upto
                        FROM events e
                        INNER JOIN aggregates a ON a.aggregate_id = e.aggregate_id
                        WHERE a.updated_at < $1
                          AND e.version > 0
                        GROUP BY a.aggregate_id, a.updated_at
                    )
                    DELETE FROM events
                    WHERE version > 0
                      AND aggregate_id IN (SELECT aggregate_id FROM due WHERE upto - n < $2)
                    """,
                    cutoff,
                    batch_size - deleted,
                )
                deleted += int(result.split()[-1]) if result else 0

            # Then aggregates past the cutoff with no events left
            await conn.execute(
                """
                DELETE FROM aggregates
                WHERE updated_at < $1
                  AND NOT EXISTS (
                      SELECT 1 FROM events
                      WHERE events.aggregate_id = aggregates.aggregate_id
                  )
                """,
                cutoff,
            )

            return deleted

    async def count_eligible_events(self, cutoff: datetime) -> int:
        """Count events eligible for pruning (dry-run support)."""
        async with (await self._ready()).acquire(timeout=10.0) as conn:
            row = await conn.fetchrow(
                """
                SELECT COUNT(*) AS cnt
                FROM events e
                INNER JOIN snapshots s ON s.aggregate_id = e.aggregate_id
                WHERE e.version <= s.version
                  AND e.created_at < $1
                """,
                cutoff,
            )
            return row["cnt"] if row else 0

    async def prune_audit_events_before(self, cutoff: datetime, batch_size: int = 500) -> int:
        """Delete version-0 audit rows older than cutoff (audit-5 decision Q6).

        Same CTE-with-LIMIT form as ``prune_events_before`` (partitioned table).
        Replay reads only ``version > 0``, so versioned rows stay untouched.
        """
        async with (await self._ready()).acquire(timeout=10.0) as conn:
            result = await conn.execute(
                """
                WITH to_delete AS (
                    SELECT id FROM events
                    WHERE version = 0 AND created_at < $1
                    ORDER BY created_at ASC
                    LIMIT $2
                )
                DELETE FROM events
                WHERE id IN (SELECT id FROM to_delete)
                """,
                cutoff,
                batch_size,
            )
            return int(result.split()[-1]) if result else 0

    async def count_eligible_audit_events(self, cutoff: datetime) -> int:
        """Count version-0 audit rows eligible for pruning (dry-run support)."""
        async with (await self._ready()).acquire(timeout=10.0) as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM events WHERE version = 0 AND created_at < $1", cutoff
            )

    async def close(self) -> None:
        """Close connection pools."""
        self._pool = None  # shared pool, closed by close_shared_pools()
        if self._read_pool:
            await self._read_pool.close()


# ─────────────────────────────────────────────────────────────────────
# GLOBAL INSTANCE
# ─────────────────────────────────────────────────────────────────────

_postgres_store: PostgreSQLEventStore | None = None


def get_postgres_store(
    connection_string: str | None = None,
    pool_size: int = 20,  # v3.4: C5 — raised from 10 to match UVICORN_WORKERS
) -> PostgreSQLEventStore:
    """Get or create PostgreSQL event store."""
    global _postgres_store
    if _postgres_store is None:
        _postgres_store = PostgreSQLEventStore(
            connection_string=connection_string,
            pool_size=pool_size,
        )
    return _postgres_store


async def initialize_postgres_store(
    connection_string: str | None = None,
    pool_size: int = 20,  # v3.4: C5 — raised from 10 to match UVICORN_WORKERS
) -> PostgreSQLEventStore:
    """Initialize PostgreSQL event store."""
    store = get_postgres_store(connection_string, pool_size)
    try:
        await store.initialize()
    except Exception:
        # Reset singleton so the next call creates a fresh instance
        global _postgres_store
        _postgres_store = None
        raise
    return store

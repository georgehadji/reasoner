"""
Event Persistence Layer

Stores domain events in SQLite for durability and replay.
Supports aggregate reconstruction and temporal queries.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reasoner.core.events.domain_events import (
    ALL_EVENT_TYPES,
    DomainEvent,
    MemoryEventType,
    PipelineEventType,
    SaaSEventType,
    WidgetEventType,
)
from reasoner.infrastructure.persistence.event_store_connection import EventStoreConnection

logger = logging.getLogger(__name__)


def _utc_iso(stamp: str | None) -> str | None:
    """SQLite's naive UTC ``YYYY-MM-DD HH:MM:SS`` as ISO 8601 with an offset, the
    form the Postgres store returns: a browser reads a naive stamp as local time."""
    if not stamp:
        return stamp
    parsed = datetime.fromisoformat(stamp)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).isoformat()


class EventStore:
    """
    SQLite-based event store for persistence.

    Features:
    - Append-only event log
    - Aggregate reconstruction from events
    - Temporal queries (get events by time range)
    - Pipeline listing and filtering
    - Connection lifecycle and compaction delegated to sub-modules
    """

    def __init__(self, db_path: str | Path | None = None):
        if db_path is None:
            from reasoner.core.settings import settings

            # EVENT_STORE_DB_PATH lets a deployment point this at a mounted
            # volume (the installed package dir is replaced on every
            # container redeploy). Empty keeps the historical in-package
            # default so local dev/tests are unaffected when it's unset.
            db_path = settings.EVENT_STORE_DB_PATH or (
                Path(__file__).parent.parent / "events.db"
            )

        self.db_path = Path(db_path)
        # Delegate connection lifecycle to dedicated module
        self.conn = EventStoreConnection(self.db_path)

        # Initialize database
        self.conn.init_db()

    # ── Connection method delegation (backward-compat) ──

    def _get_connection(self) -> sqlite3.Connection:
        return self.conn._get_connection()

    async def _run_in_executor(self, func: Callable, *args: Any) -> Any:
        return await self.conn.run_in_executor(func, *args)


    async def save_events(self, events: list[DomainEvent]) -> None:
        """
        Save events to the event store.

        Events are persisted atomically within a transaction.

        Raises:
            sqlite3.Error: If database operation fails
            json.JSONDecodeError: If event payload cannot be serialized
            OSError: If database file is inaccessible
        """
        def _save_events_sync():
            # Acquired OUTSIDE the try: every except branch below calls
            # conn.rollback(), so a failure to open the connection raised
            # UnboundLocalError from the handler and destroyed the real
            # sqlite3.Error this method documents itself as raising.
            conn = self._get_connection()
            try:
                for event in events:
                    # Serialize event payload
                    payload = json.dumps({
                        k: v for k, v in asdict(event).items()
                        if k not in ('event_id', 'event_type', 'aggregate_id',
                                     'version', 'timestamp')
                    }, default=str)

                    # Determine aggregate type
                    aggregate_type = self._get_aggregate_type(event.event_type)

                    # Insert event
                    conn.execute("""
                        INSERT INTO events
                        (event_id, event_type, aggregate_id, aggregate_type,
                         version, timestamp, payload, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
                        ON CONFLICT(event_id) DO NOTHING
                    """, (
                        event.event_id,
                        event.event_type.value,
                        event.aggregate_id,
                        aggregate_type,
                        event.version,
                        event.timestamp,
                        payload,
                    ))

                    # The aggregates row is the read model of the replayed
                    # stream (version > 0). Version-0 records are audit copies
                    # and refused runs' failures, outside replay: they made
                    # phantom "unknown" rows and marked another caller's live
                    # run failed while replay said running.
                    if event.version > 0:
                        self._update_aggregate(conn, event, aggregate_type)

                conn.commit()
            except sqlite3.IntegrityError as e:
                conn.rollback()
                if "aggregate_version" in str(e) or "events.version" in str(e):
                    from reasoner.core.exceptions import EventVersionConflictError

                    raise EventVersionConflictError(
                        "An event with this aggregate version already exists",
                        details={"error": str(e)},
                    ) from e
                logger.error(f"Database error saving events: {e}")
                raise
            except sqlite3.Error as e:
                conn.rollback()
                logger.error(f"Database error saving events: {e}")
                raise
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                conn.rollback()
                logger.error(f"Failed to serialize event payload — writing to DLQ: {e}")
                # Write raw event data to dead-letter queue (DM8)
                for event in events:
                    try:
                        conn.execute("""
                            INSERT INTO dead_letter_queue
                            (event_id, event_type, raw_payload, error)
                            VALUES (?, ?, ?, ?)
                        """, (
                            event.event_id,
                            str(event.event_type.value) if hasattr(event.event_type, 'value') else str(event.event_type),
                            str({k: v for k, v in vars(event).items()}),
                            str(e),
                        ))
                    except Exception:
                        pass  # DLQ write failure is non-fatal
                conn.commit()
                raise
            except Exception as e:
                conn.rollback()
                logger.error(f"Unexpected error saving events — writing to DLQ: {e}")
                try:
                    for event in events:
                        conn.execute("""
                            INSERT INTO dead_letter_queue
                            (event_id, event_type, raw_payload, error)
                            VALUES (?, ?, ?, ?)
                        """, (
                            event.event_id,
                            str(event.event_type.value) if hasattr(event.event_type, 'value') else str(event.event_type),
                            str(event)[:2000],
                            str(e)[:500],
                        ))
                except Exception:
                    pass
                conn.commit()
                raise

        await self._run_in_executor(_save_events_sync)

    def _get_aggregate_type(self, event_type: PipelineEventType | WidgetEventType | MemoryEventType | SaaSEventType) -> str:
        """Determine aggregate type from event type."""
        if event_type in (
            PipelineEventType.PIPELINE_STARTED,
            PipelineEventType.PHASE_STARTED,
            PipelineEventType.PHASE_COMPLETED,
            PipelineEventType.PHASE_FAILED,
            PipelineEventType.PIPELINE_COMPLETED,
            PipelineEventType.PIPELINE_FAILED,
            PipelineEventType.PIPELINE_CANCELLED,
        ):
            return "pipeline"
        elif event_type in (
            WidgetEventType.WIDGET_DETECTED,
            WidgetEventType.WIDGET_EXECUTED,
            WidgetEventType.WIDGET_FAILED,
        ):
            return "widget"
        elif event_type in (
            MemoryEventType.MEMORY_STORED,
            MemoryEventType.MEMORY_RECALLED,
        ):
            return "memory"
        elif event_type in (
            SaaSEventType.USER_REGISTERED,
            SaaSEventType.USER_LOGGED_IN,
        ):
            return "saas"
        else:
            return "generic"

    def _update_aggregate(
        self,
        conn: sqlite3.Connection,
        event: DomainEvent,
        aggregate_type: str,
    ) -> None:
        """Update aggregate state snapshot."""
        from reasoner.core.events.domain_events import (
            PipelineCancelled,
            PipelineCompleted,
            PipelineFailed,
            PipelineStarted,
        )

        # Extract relevant fields based on event type
        problem = None
        preset = None
        method = None
        status = None

        if isinstance(event, PipelineStarted):
            problem = event.problem
            preset = event.preset
            method = event.method
            status = "running"
        elif isinstance(event, PipelineCompleted):
            status = "completed"
        elif isinstance(event, PipelineFailed):
            status = "failed"
        elif isinstance(event, PipelineCancelled):
            status = "cancelled"

        # Build update query
        updates = []
        values = []

        # MAX(), not plain assignment: two writers append to the same
        # aggregate concurrently (the request coroutine's _persist_event and
        # the event bus' persist_all_events subscriber), so the last INSERT to
        # win the lock is not the one carrying the highest version. Assigning
        # unconditionally let current_version regress below the aggregate's
        # true head, which get_aggregate_state()/list_pipelines() then report.
        updates.append("current_version = MAX(current_version, ?)")
        values.append(event.version)

        updates.append("updated_at = datetime('now')")

        if aggregate_type == "pipeline":
            if problem:
                updates.append("problem = ?")
                values.append(problem)
            if preset:
                updates.append("preset = ?")
                values.append(preset)
            if method:
                updates.append("method = ?")
                values.append(method)
            if status:
                # Terminal is absorbing, as in RunLifecycle: the bus's audit
                # copies land in any order, and a late PipelineStarted copy
                # flipped a completed run back to running.
                updates.append(
                    "status = CASE WHEN status IN ('completed', 'failed', 'cancelled')"
                    " THEN status ELSE ? END"
                )
                values.append(status)

        conn.execute(f"""
            INSERT INTO aggregates 
            (aggregate_id, aggregate_type, current_version, status, 
             problem, preset, method, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            ON CONFLICT(aggregate_id) DO UPDATE SET
            {', '.join(updates)}
        """, (
            event.aggregate_id,
            aggregate_type,
            event.version,
            status or "running",
            problem,
            preset,
            method,
            *values,
        ))

    async def get_events(
        self,
        aggregate_id: str,
        from_version: int = 0,
    ) -> list[DomainEvent]:
        """
        Get events for an aggregate.

        Optionally filter by minimum version for incremental loading.
        
        Args:
            aggregate_id: ID of the aggregate
            from_version: Minimum version to retrieve
            
        Returns:
            List of DomainEvent objects
            
        Raises:
            sqlite3.Error: If database operation fails
            ValueError: If aggregate_id is invalid
        """
        def _get_events_sync() -> list[DomainEvent]:
            try:
                conn = self._get_connection()
                cursor = conn.execute("""
                    SELECT * FROM events
                    WHERE aggregate_id = ? AND version > ?
                    ORDER BY version ASC
                """, (aggregate_id, from_version))
                events = []
                for row in cursor.fetchall():
                    event = self._deserialize_event(row)
                    if event:
                        events.append(event)
                return events
            except sqlite3.Error as e:
                logger.error(f"Database error retrieving events for {aggregate_id}: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error retrieving events for {aggregate_id}: {e}")
                raise

        return await self._run_in_executor(_get_events_sync)

    def _deserialize_event(self, row: sqlite3.Row) -> DomainEvent | None:
        """Deserialize database row to domain event."""
        from reasoner.core.events.domain_events import event_from_payload

        try:
            payload = json.loads(row["payload"])

            event_type_str = row["event_type"]
            event_type = ALL_EVENT_TYPES.get(event_type_str)
            if event_type is None:
                logger.warning(
                    "Unknown event type '%s' (aggregate %s v%s) — skipping",
                    event_type_str, row["aggregate_id"], row["version"],
                )
                return None
            event = event_from_payload(event_type, row["aggregate_id"], row["version"], payload)

            # Override fields from row
            object.__setattr__(event, 'event_id', row["event_id"])
            object.__setattr__(event, 'timestamp', row["timestamp"])

            return event

        except Exception as e:
            # Raise, not skip: a dropped event makes replay rebuild a shorter,
            # wrong-but-plausible history (P-1, same rule as postgres_store).
            raise RuntimeError(
                f"Cannot read event (aggregate {row['aggregate_id']} v{row['version']}): {e}"
            ) from e

    async def list_pipelines(
        self,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        aggregate_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """
        List pipelines with optional filtering.

        Args:
            limit: Maximum number of results
            offset: Number of results to skip
            status: Filter by status
            aggregate_ids: Only these pipelines (an owner's ids). An empty
                sequence matches nothing and runs no query; None means all.

        Returns:
            List of pipeline dictionaries

        Raises:
            sqlite3.Error: If database operation fails
        """
        if aggregate_ids is not None and not aggregate_ids:
            return []

        def _list_pipelines_sync() -> list[dict[str, Any]]:
            try:
                conn = self._get_connection()
                query = "SELECT * FROM aggregates WHERE aggregate_type = 'pipeline'"
                params: list = []
                if status:
                    query += " AND status = ?"
                    params.append(status)
                if aggregate_ids is not None:
                    # One JSON parameter, so the id list has no SQLite variable limit.
                    query += " AND aggregate_id IN (SELECT value FROM json_each(?))"
                    params.append(json.dumps(list(aggregate_ids)))
                # created_at has 1 s resolution: without the id, pages skip or repeat.
                query += " ORDER BY created_at DESC, aggregate_id LIMIT ? OFFSET ?"
                params.extend([limit, offset])
                cursor = conn.execute(query, params)
                return [
                    {
                        "aggregate_id": row["aggregate_id"],
                        "status": row["status"],
                        "problem": row["problem"],
                        "preset": row["preset"],
                        "method": row["method"],
                        "version": row["current_version"],
                        "created_at": _utc_iso(row["created_at"]),
                        "updated_at": _utc_iso(row["updated_at"]),
                    }
                    for row in cursor.fetchall()
                ]
            except sqlite3.Error as e:
                logger.error(f"Database error listing pipelines: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error listing pipelines: {e}")
                raise

        return await self._run_in_executor(_list_pipelines_sync)

    async def count_pipelines(
        self,
        status: str | None = None,
        aggregate_ids: Sequence[str] | None = None,
    ) -> int:
        """Count pipelines matching the same filters as ``list_pipelines``."""
        if aggregate_ids is not None and not aggregate_ids:
            return 0

        def _count_pipelines_sync() -> int:
            conn = self._get_connection()
            query = "SELECT COUNT(*) FROM aggregates WHERE aggregate_type = 'pipeline'"
            params: list = []
            if status:
                query += " AND status = ?"
                params.append(status)
            if aggregate_ids is not None:
                query += " AND aggregate_id IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(list(aggregate_ids)))
            return conn.execute(query, params).fetchone()[0]

        return await self._run_in_executor(_count_pipelines_sync)

    async def get_aggregate_state(
        self,
        aggregate_id: str,
    ) -> dict[str, Any] | None:
        """
        Get current aggregate state from snapshot.
        
        Args:
            aggregate_id: ID of the aggregate
            
        Returns:
            Dictionary with aggregate state or None if not found
            
        Raises:
            sqlite3.Error: If database operation fails
        """
        def _get_aggregate_state_sync() -> dict[str, Any] | None:
            try:
                conn = self._get_connection()
                cursor = conn.execute(
                    "SELECT * FROM aggregates WHERE aggregate_id = ?",
                    (aggregate_id,),
                )
                row = cursor.fetchone()
                if row:
                    return {
                        "aggregate_id": row["aggregate_id"],
                        "type": row["aggregate_type"],
                        "version": row["current_version"],
                        "status": row["status"],
                        "problem": row["problem"],
                        "preset": row["preset"],
                        "method": row["method"],
                    }
                return None
            except sqlite3.Error as e:
                logger.error(f"Database error retrieving aggregate state for {aggregate_id}: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error retrieving aggregate state for {aggregate_id}: {e}")
                raise

        return await self._run_in_executor(_get_aggregate_state_sync)

    async def save_snapshot(
        self,
        aggregate_id: str,
        version: int,
        state: dict[str, Any],
    ) -> None:
        """
        Save aggregate state snapshot for faster reconstruction.

        Args:
            aggregate_id: ID of the aggregate
            version: Version number
            state: State dictionary to save

        Raises:
            sqlite3.Error: If database operation fails
            json.JSONDecodeError: If state cannot be serialized
        """
        def _save_snapshot_sync():
            try:
                conn = self._get_connection()

                conn.execute("""
                    INSERT OR REPLACE INTO snapshots
                    (aggregate_id, version, state, created_at)
                    VALUES (?, ?, ?, datetime('now'))
                """, (
                    aggregate_id,
                    version,
                    json.dumps(state),
                ))

                conn.commit()
            except sqlite3.Error as e:
                conn.rollback()
                logger.error(f"Database error saving snapshot for {aggregate_id}: {e}")
                raise
            except (TypeError, ValueError) as e:
                conn.rollback()
                logger.error(f"Failed to serialize state for {aggregate_id}: {e}")
                raise
            except Exception as e:
                conn.rollback()
                logger.error(f"Unexpected error saving snapshot for {aggregate_id}: {e}")
                raise

        await self._run_in_executor(_save_snapshot_sync)

    async def get_snapshot(
        self,
        aggregate_id: str,
    ) -> tuple[int, dict[str, Any]] | None:
        """
        Get latest snapshot for aggregate.
        
        Args:
            aggregate_id: ID of the aggregate
            
        Returns:
            Tuple of (version, state) or None if not found
            
        Raises:
            sqlite3.Error: If database operation fails
            json.JSONDecodeError: If snapshot data is corrupted
        """
        def _get_snapshot_sync() -> tuple[int, dict[str, Any]] | None:
            try:
                conn = self._get_connection()
                cursor = conn.execute(
                    "SELECT version, state FROM snapshots WHERE aggregate_id = ?",
                    (aggregate_id,),
                )
                row = cursor.fetchone()
                if row:
                    try:
                        return row["version"], json.loads(row["state"])
                    except json.JSONDecodeError as e:
                        logger.error(f"Corrupted snapshot data for {aggregate_id}: {e}")
                        raise
                return None
            except sqlite3.Error as e:
                logger.error(f"Database error retrieving snapshot for {aggregate_id}: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error retrieving snapshot for {aggregate_id}: {e}")
                raise

        return await self._run_in_executor(_get_snapshot_sync)


    async def count_events(self, aggregate_id: str) -> int:
        """
        Count total events for an aggregate.
        
        Args:
            aggregate_id: ID of the aggregate
            
        Returns:
            Total event count
            
        Raises:
            sqlite3.Error: If database operation fails
        """
        def _count_events_sync() -> int:
            try:
                conn = self._get_connection()
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE aggregate_id = ?",
                    (aggregate_id,),
                )
                return cursor.fetchone()[0]
            except sqlite3.Error as e:
                logger.error(f"Database error counting events for {aggregate_id}: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error counting events for {aggregate_id}: {e}")
                raise

        return await self._run_in_executor(_count_events_sync)

    async def list_aggregate_ids_for_user(self, user_id: str) -> list[str]:
        """Return all aggregate IDs for a given user (GDPR erasure support).

        Reads the pipeline_owners table (via PipelineOwnershipRepository),
        scoped to this event store's own db_path rather than the global
        singleton, so tests constructing multiple EventStore instances against
        different temp DBs each see their own ownership records.

        Unlike the JSON-file version this replaces, a genuine lookup failure
        RAISES rather than returning []. GDPR erasure (data_eraser.py) already
        wraps this call in a try/except that logs an error and reports the
        failure -- silently returning [] here made every failure look like
        "this user owns nothing", so erasure reported success while deleting
        nothing. Only a query that ran and genuinely found no owned pipelines
        returns [].
        """
        from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
            PipelineOwnershipRepository,
        )
        repo = PipelineOwnershipRepository(db_path=self.db_path)
        # Bound to this store's own file (the global repo may point elsewhere),
        # so it is closed here instead of leaking one connection per call.
        try:
            try:
                await repo.backfill_from_json()
            except Exception as exc:
                logger.warning("Pipeline ownership backfill failed during GDPR lookup: %s", exc)
            return await repo.list_pipeline_ids_for_user(user_id)
        finally:
            repo.close()

    async def delete_aggregate(self, aggregate_id: str) -> None:
        """
        Delete aggregate and all its events (for GDPR compliance).

        Args:
            aggregate_id: ID of the aggregate to delete

        Raises:
            sqlite3.Error: If database operation fails
        """
        def _delete_aggregate_sync():
            try:
                conn = self._get_connection()

                conn.execute("""
                    DELETE FROM events WHERE aggregate_id = ?
                """, (aggregate_id,))

                conn.execute("""
                    DELETE FROM aggregates WHERE aggregate_id = ?
                """, (aggregate_id,))

                conn.execute("""
                    DELETE FROM snapshots WHERE aggregate_id = ?
                """, (aggregate_id,))

                # The owner row ties the pipeline to a user_id; erasing the
                # pipeline without it keeps that link on file.
                conn.execute("""
                    DELETE FROM pipeline_owners WHERE pipeline_id = ?
                """, (aggregate_id,))

                # Events that failed to save sit here as their repr, which can
                # carry the problem text. The payload is either vars(event) as a
                # dict or the dataclass repr; match the aggregate_id field in each.
                conn.execute("""
                    DELETE FROM dead_letter_queue
                    WHERE instr(raw_payload, ?) > 0 OR instr(raw_payload, ?) > 0
                """, (f"'aggregate_id': {aggregate_id!r}", f"aggregate_id={aggregate_id!r}"))

                conn.commit()
                logger.info(f"Aggregate {aggregate_id} and all related data deleted")
            except sqlite3.Error as e:
                conn.rollback()
                logger.error(f"Database error deleting aggregate {aggregate_id}: {e}")
                raise
            except Exception as e:
                conn.rollback()
                logger.error(f"Unexpected error deleting aggregate {aggregate_id}: {e}")
                raise

        await self._run_in_executor(_delete_aggregate_sync)

    async def get_stats(self) -> dict[str, Any]:
        """
        Get event store statistics.
        
        Returns:
            Dictionary with statistics
            
        Raises:
            sqlite3.Error: If database operation fails
        """
        def _get_stats_sync() -> dict[str, Any]:
            try:
                conn = self._get_connection()
                stats: dict[str, Any] = {}
                cursor = conn.execute("SELECT COUNT(*) FROM events")
                stats["total_events"] = cursor.fetchone()[0]
                cursor = conn.execute("SELECT COUNT(*) FROM aggregates")
                stats["total_aggregates"] = cursor.fetchone()[0]
                cursor = conn.execute(
                    "SELECT status, COUNT(*) FROM aggregates GROUP BY status"
                )
                stats["by_status"] = {row["status"]: row[1] for row in cursor.fetchall()}
                cursor = conn.execute(
                    "SELECT aggregate_type, COUNT(*) FROM aggregates GROUP BY aggregate_type"
                )
                stats["by_type"] = {
                    row["aggregate_type"]: row[1] for row in cursor.fetchall()
                }
                return stats
            except sqlite3.Error as e:
                logger.error(f"Database error retrieving stats: {e}")
                raise
            except Exception as e:
                logger.error(f"Unexpected error retrieving stats: {e}")
                raise

        return await self._run_in_executor(_get_stats_sync)

    async def prune_events_before(
        self,
        cutoff: datetime,
        batch_size: int = 500,
    ) -> int:
        """Delete events older than cutoff that are covered by a snapshot.

        Only deletes events where a snapshot at version >= the event's version
        exists for the same aggregate. Never creates version gaps that would
        trigger EventStoreCorruptionError on replay.

        Returns:
            Number of event rows deleted.
        """
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")

        def _prune_sync() -> int:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    """
                    DELETE FROM events
                    WHERE id IN (
                        SELECT e.id
                        FROM events e
                        INNER JOIN snapshots s ON s.aggregate_id = e.aggregate_id
                        WHERE e.version <= s.version
                          AND e.created_at < ?
                        ORDER BY e.created_at ASC
                        LIMIT ?
                    )
                    """,
                    (cutoff_str, batch_size),
                )
                deleted = cursor.rowcount

                # Nothing saves snapshots, so the snapshot-covered pass above
                # never matches. An aggregate untouched since the cutoff is done:
                # a live run updates its row on every event, so one still
                # "running" there crashed, and its history outlived retention.
                # Every aggregate type is in scope, not only pipelines: saas,
                # widget and memory rows are never replayed, and their events
                # fall under the same EVENT_RETENTION_DAYS.
                # Version-0 audit rows are left to prune_audit_events_before.
                # Whole aggregates only, so the last one may pass batch_size: a run
                # cut between two batches has a version gap, which replay rejects.
                if deleted < batch_size:
                    deleted += conn.execute(
                        """
                        DELETE FROM events
                        WHERE version > 0 AND aggregate_id IN (
                            SELECT aggregate_id FROM (
                                SELECT a.aggregate_id, COUNT(*) AS n,
                                       SUM(COUNT(*)) OVER (
                                           ORDER BY a.updated_at, a.aggregate_id
                                       ) AS upto
                                FROM events e
                                INNER JOIN aggregates a ON a.aggregate_id = e.aggregate_id
                                WHERE a.updated_at < ?
                                  AND e.version > 0
                                GROUP BY a.aggregate_id, a.updated_at
                            ) AS due
                            WHERE upto - n < ?
                        )
                        """,
                        (cutoff_str, batch_size - deleted),
                    ).rowcount

                # Then aggregates past the cutoff with no events left
                conn.execute(
                    """
                    DELETE FROM aggregates
                    WHERE updated_at < ?
                      AND NOT EXISTS (
                          SELECT 1 FROM events
                          WHERE events.aggregate_id = aggregates.aggregate_id
                      )
                    """,
                    (cutoff_str,),
                )

                conn.commit()
                return deleted
            except sqlite3.Error as e:
                conn.rollback()
                logger.error("prune_events_before failed: %s", e)
                raise

        return await self._run_in_executor(_prune_sync)

    async def count_eligible_events(self, cutoff: datetime) -> int:
        """Count events eligible for pruning (dry-run support)."""
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")

        def _count_sync() -> int:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT COUNT(*)
                FROM events e
                INNER JOIN snapshots s ON s.aggregate_id = e.aggregate_id
                WHERE e.version <= s.version
                  AND e.created_at < ?
                """,
                (cutoff_str,),
            )
            return cursor.fetchone()[0]

        return await self._run_in_executor(_count_sync)

    async def prune_audit_events_before(self, cutoff: datetime, batch_size: int = 500) -> int:
        """Delete version-0 audit rows older than cutoff (audit-5 decision Q6).

        Replay reads only ``version > 0`` (``get_events``), so these rows are
        never part of an aggregate's history; versioned rows are kept because
        status and resume rebuild aggregates from full history. Readers of
        version-0 rows (``get_all_events``, ``get_events_by_type``,
        ``get_event_stats``) see at most ``EVENT_RETENTION_DAYS`` of them.
        """
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")

        def _prune_sync() -> int:
            conn = self._get_connection()
            try:
                cursor = conn.execute(
                    "DELETE FROM events WHERE id IN (SELECT id FROM events"
                    " WHERE version = 0 AND created_at < ? ORDER BY created_at ASC LIMIT ?)",
                    (cutoff_str, batch_size),
                )
                conn.commit()
                return cursor.rowcount
            except sqlite3.Error as e:
                conn.rollback()
                logger.error("prune_audit_events_before failed: %s", e)
                raise

        return await self._run_in_executor(_prune_sync)

    async def count_eligible_audit_events(self, cutoff: datetime) -> int:
        """Count version-0 audit rows eligible for pruning (dry-run support)."""
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")

        def _count_sync() -> int:
            return self._get_connection().execute(
                "SELECT COUNT(*) FROM events WHERE version = 0 AND created_at < ?",
                (cutoff_str,),
            ).fetchone()[0]

        return await self._run_in_executor(_count_sync)

    def close(self) -> None:
        """Close database connection and thread pool.

        Delegates to the connection module (self.conn), matching
        _get_connection/_run_in_executor above. This method previously
        referenced self._connection/self._executor directly, but EventStore
        never sets those attributes -- they live on self.conn since the
        connection-lifecycle extraction (see EventStoreConnection's own
        docstring) -- so every call raised AttributeError instead of closing
        anything.
        """
        self.conn.close()


# ─────────────────────────────────────────────────────────────────────
# GLOBAL EVENT STORE
# ─────────────────────────────────────────────────────────────────────

_event_store: EventStore | None = None


def get_event_store(db_path: str | Path | None = None) -> Any:
    """Get or create global event store."""
    global _event_store
    if _event_store is None:
        from reasoner.core.settings import settings
        if settings.EVENT_STORE_BACKEND == "postgres" and settings.DATABASE_URL:
            # The process-wide Postgres store, shared with compaction and the
            # admin routes rather than one pool each. It initializes on first
            # use (PostgreSQLEventStore._ready, PER-1).
            from reasoner.infrastructure.persistence.postgres_store import get_postgres_store
            _event_store = get_postgres_store(
                connection_string=settings.asyncpg_dsn,
                pool_size=settings.DB_POOL_SIZE,
            )
        else:
            _event_store = EventStore(db_path)
    return _event_store


async def close_event_store() -> None:
    """Close the global event store, awaiting the close when it is async.

    get_event_store() returns either backend: EventStore.close() is sync, but
    PostgreSQLEventStore.close() is a coroutine that awaits both the write and
    read asyncpg pools. Calling it without awaiting discards the coroutine and
    leaks both pools, with only a RuntimeWarning to show for it. Dispatch on
    awaitability rather than on the class, so a third backend cannot silently
    reintroduce the same leak.
    """
    global _event_store
    if _event_store is None:
        return
    try:
        result = _event_store.close()
        if inspect.isawaitable(result):
            await result
    finally:
        _event_store = None


async def reset_event_store() -> None:
    """Reset global event store (for testing).

    Async because the Postgres backend's close() is. This had no call sites
    when it was made async, so nothing needed updating -- but a sync caller
    that forgot to await would leak exactly what this exists to release.
    """
    await close_event_store()


# Fields stored as their default. They carry the user's question, the model's
# answer, or text derived from them (errors, queries, options): kept, they sat
# under aggregate "unknown" (or a caller-chosen conversation id) beyond erasure.
_UNPERSISTED_TEXT_FIELDS = frozenset({
    "system_prompt", "user_prompt", "raw_response", "problem", "solution", "result",
    "error", "error_message", "context", "config", "options", "metadata",
    "query", "plan", "queries", "scenario", "failure_mode",
})


def _field_default(f: dataclasses.Field) -> Any:
    if f.default_factory is not dataclasses.MISSING:
        return f.default_factory()
    return None if f.default is dataclasses.MISSING else f.default


async def persist_all_events(event: DomainEvent) -> None:
    """Persist all events to the EventStore for audit trail and replay.

    The EventBus already runs handlers in a dedicated worker task with
    queue-based backpressure, so we call EventStore.save_events directly.
    Registered by ``reasoner/bootstrap.py``; it lived in the event bus, which
    then imported this module (audit 8 WS1-10).
    """
    try:
        import dataclasses

        store = get_event_store()
        # Stored at version 0: kept for audit, outside replay (get_events reads
        # version > 0). Publishers stamp version=1 on everything, and these
        # landed in the run's stream beside RunStream's own 1..n, so
        # PipelineAggregate raised "version 1 doesn't match expected version 2"
        # and status and resume broke for every streamed run. The aggregate's
        # stream has one writer (docs/plans/audit-remediation-2026-10-20.md PER-2).
        # Prompt and response bodies are not persisted. Every LLM call of every
        # tenant appended them, often under aggregate "unknown", which erasure
        # never reaches. Model, tokens and cost stay; live subscribers (tracing)
        # still get the full event (PER-3).
        stripped = {
            f.name: _field_default(f)
            for f in dataclasses.fields(event)
            if f.name in _UNPERSISTED_TEXT_FIELDS and f.init
        }
        await store.save_events([dataclasses.replace(event, version=0, **stripped)])
    except Exception as exc:
        # Raise, not swallow: the bus retries, then calls its error handlers
        # and writes the dead-letter log. Swallowed, a lost copy left no trace.
        logger.warning("EventStore persistence failed for %s: %s", event.event_type.value, exc)
        raise

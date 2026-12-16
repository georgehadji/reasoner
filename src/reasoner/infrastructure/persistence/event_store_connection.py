"""
SQLite connection management for the EventStore.

Extracted from ``event_store.py`` to keep the main class focused on
event persistence rather than connection lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


_TERMINAL = "('completed', 'failed', 'cancelled')"
_TERMINAL_EVENTS = "('pipeline_completed', 'pipeline_failed', 'pipeline_cancelled')"
_REBUILD_ROWS_SQL = f"""
    DELETE FROM aggregates WHERE current_version = 0;
    UPDATE aggregates SET status = 'running'
    WHERE status IN {_TERMINAL}
      AND EXISTS (SELECT 1 FROM events e
                  WHERE e.aggregate_id = aggregates.aggregate_id AND e.version > 0)
      AND NOT EXISTS (SELECT 1 FROM events e
                      WHERE e.aggregate_id = aggregates.aggregate_id AND e.version > 0
                        AND e.event_type IN {_TERMINAL_EVENTS});
"""


class EventStoreConnection:
    """Manages a single SQLite connection with WAL mode, thread pool, and locking."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None

    def _get_executor(self) -> ThreadPoolExecutor:
        """Get or create thread pool executor."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="event_store"
            )
        return self._executor

    def _get_connection(self) -> sqlite3.Connection:
        """Get or create database connection."""
        if self._connection is None:
            # A configured path (EVENT_STORE_DB_PATH) may sit in a directory
            # that does not exist yet; sqlite won't create it. For
            # ":memory:" the parent is "." so this is a no-op.
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(
                str(self.db_path), check_same_thread=False,
            )
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=NORMAL")
            self._connection.execute("PRAGMA busy_timeout=5000")
        return self._connection

    async def run_in_executor(self, func: Callable, *args: Any) -> Any:
        """Run a sync function in the thread pool with the store lock held."""
        loop = asyncio.get_running_loop()
        executor = self._get_executor()

        def locked_func() -> Any:
            with self._lock:
                return func(*args)

        return await loop.run_in_executor(executor, locked_func)

    def init_db(self) -> None:
        """Create tables if they don't exist."""
        conn = self._get_connection()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                event_type TEXT NOT NULL,
                aggregate_id TEXT NOT NULL,
                aggregate_type TEXT NOT NULL DEFAULT 'pipeline',
                version INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_events_aggregate
                ON events(aggregate_id, version);
            CREATE INDEX IF NOT EXISTS idx_events_type
                ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_created_at
                ON events(created_at);

            CREATE TABLE IF NOT EXISTS snapshots (
                aggregate_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS pipeline_owners (
                pipeline_id TEXT PRIMARY KEY,
                user_id TEXT,
                run_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- Aggregates table (current state snapshot). The refactor that split
            -- connection handling into this module dropped it; prune_events_before,
            -- aggregate persistence, stats and listing all query it.
            CREATE TABLE IF NOT EXISTS aggregates (
                aggregate_id TEXT PRIMARY KEY,
                aggregate_type TEXT NOT NULL,
                current_version INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                problem TEXT,
                preset TEXT,
                method TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_aggregates_status
                ON aggregates(status);
            CREATE INDEX IF NOT EXISTS idx_aggregates_created
                ON aggregates(created_at);

            -- Dead-letter queue for un-persistable events (DM8)
            CREATE TABLE IF NOT EXISTS dead_letter_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT,
                event_type TEXT NOT NULL,
                raw_payload TEXT NOT NULL,
                error TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
        """)
        conn.commit()
        self._ensure_version_unique_index(conn)
        self._migrate_pipeline_owners_nullable(conn)
        self._rebuild_rows_from_replayed_stream(conn)
        # After the migration: it rebuilds the table and would drop an earlier
        # index. list_pipeline_ids_for_user filters on user_id for every
        # GET /api/pipelines, and without this it scans the whole table.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pipeline_owners_user ON pipeline_owners(user_id)"
        )
        conn.commit()

    def _ensure_version_unique_index(self, conn: sqlite3.Connection) -> None:
        """One event per (aggregate, type, version) for version > 0 (audit 8 WS1-2).

        Version 0 holds the audit copies the event bus writes, so it is exempt. A
        database that already holds duplicates cannot take the index: it is
        skipped with an error in the log (the SQLite store is for development;
        production refuses it) rather than refusing to start.
        """
        # Only the first open pays the duplicate scan; it reads the whole table.
        if conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'index' AND name = 'uq_events_aggregate_version'"
        ).fetchone():
            return
        dupes = conn.execute(
            "SELECT aggregate_id, aggregate_type, version, count(*) AS n FROM events "
            "WHERE version > 0 GROUP BY aggregate_id, aggregate_type, version "
            "HAVING count(*) > 1 LIMIT 5"
        ).fetchall()
        if dupes:
            logger.error(
                "event store has duplicate (aggregate, version) rows, e.g. %s: the "
                "unique version index was not created",
                [tuple(r)[:3] for r in dupes],
            )
            return
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_aggregate_version "
            "ON events(aggregate_id, aggregate_type, version) WHERE version > 0"
        )
        conn.commit()

    def _rebuild_rows_from_replayed_stream(self, conn: sqlite3.Connection) -> None:
        """Drop what version-0 records wrote into the aggregates rows. Runs once.

        The rows are the read model of the replayed stream (version > 0), but
        version-0 records (the bus's audit copies, a refused run's failure)
        used to update them too: rows with no replayed event at all, and runs
        marked finished whose stream holds no finishing event. With terminal
        statuses sticky, those never recovered. Same SQL as Alembic revision
        20261217_000100.
        """
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        conn.executescript(_REBUILD_ROWS_SQL + "PRAGMA user_version = 1;")
        conn.commit()

    def _migrate_pipeline_owners_nullable(self, conn: sqlite3.Connection) -> None:
        """Relax pipeline_owners.user_id to nullable (anonymous ownership).

        The table originally had ``user_id TEXT NOT NULL``. SQLite has no
        ALTER COLUMN, and CREATE TABLE IF NOT EXISTS is a no-op on a table
        that already exists with the old constraint — so any DB created
        before this change needs an explicit rebuild. Idempotent: no-op once
        migrated, and a no-op on brand-new DBs where the table above was
        already created nullable.
        """
        cols = conn.execute("PRAGMA table_info(pipeline_owners)").fetchall()
        user_id_col = next((c for c in cols if c["name"] == "user_id"), None)
        if user_id_col is None or user_id_col["notnull"] == 0:
            return
        conn.executescript("""
            ALTER TABLE pipeline_owners RENAME TO pipeline_owners_old;
            CREATE TABLE pipeline_owners (
                pipeline_id TEXT PRIMARY KEY,
                user_id TEXT,
                run_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            INSERT INTO pipeline_owners SELECT * FROM pipeline_owners_old;
            DROP TABLE pipeline_owners_old;
        """)
        conn.commit()

    def close(self) -> None:
        """Close the database connection and shut down the thread pool.

        Previously only closed the sqlite3 connection; the executor was
        never shut down here, so every close() leaked its worker thread.
        EventStore.close() called this only by accident of never actually
        running (see EventStore.close()'s own history) -- the leak was
        masked by that bug rather than fixed by it.
        """
        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:
                pass
            self._connection = None
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

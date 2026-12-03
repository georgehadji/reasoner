"""SQLite posterior store for ACR Phase 6 online learning.

Implements ``core.ports.online_learning_port.PosteriorStorePort``. One row per
(model, role) arm holding success and failure sums. Every observation is an
``INSERT ... ON CONFLICT DO UPDATE`` increment inside one transaction, so
uvicorn workers sharing the file never overwrite each other's counts.

shortcut: one SQLite file is shared by the workers of one host only; a
multi-host deployment needs a Postgres or Valkey adapter for the same port.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import aiosqlite

from reasoner.core.ports.online_learning_port import PosteriorTable


class SQLitePosteriorStore:
    """Beta-posterior sums per (model, role), shared through one SQLite file."""

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or str(Path.home() / ".reasoner" / "acr" / "posteriors.db")
        parent = os.path.dirname(self._db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    async def _connect(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self._db_path, timeout=5.0)
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS acr_posteriors ("
            " model_id TEXT NOT NULL, role TEXT NOT NULL,"
            " successes REAL NOT NULL, failures REAL NOT NULL, n INTEGER NOT NULL,"
            " PRIMARY KEY (model_id, role))"
        )
        return conn

    async def apply(self, observations: Sequence[tuple[str, str, float]]) -> None:
        if not observations:
            return
        rows = []
        for model_id, role, reward in observations:
            r = max(0.0, min(1.0, float(reward)))
            rows.append((model_id, role, r, 1.0 - r))
        conn = await self._connect()
        try:
            await conn.executemany(
                "INSERT INTO acr_posteriors (model_id, role, successes, failures, n)"
                " VALUES (?, ?, ?, ?, 1)"
                " ON CONFLICT(model_id, role) DO UPDATE SET"
                " successes = successes + excluded.successes,"
                " failures = failures + excluded.failures,"
                " n = n + 1",
                rows,
            )
            await conn.commit()
        finally:
            await conn.close()

    async def load_all(self) -> PosteriorTable:
        conn = await self._connect()
        try:
            async with conn.execute(
                "SELECT model_id, role, successes, failures, n FROM acr_posteriors"
            ) as cur:
                return {
                    (str(m), str(r)): (float(s), float(f), int(n))
                    for m, r, s, f, n in await cur.fetchall()
                }
        finally:
            await conn.close()


__all__ = ["SQLitePosteriorStore"]

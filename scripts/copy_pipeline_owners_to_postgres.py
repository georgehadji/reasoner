"""Copy pipeline ownership rows from the SQLite event store into Postgres, once.

A deployment that switches EVENT_STORE_BACKEND from sqlite to postgres starts with an
empty ``pipeline_owners`` table, so every existing run reads as unowned until its rows
are copied (audit 8 WS6-4). Run after ``alembic upgrade head``, before the switch:

    python scripts/copy_pipeline_owners_to_postgres.py [path/to/events.db]

The path defaults to EVENT_STORE_DB_PATH. Rows already in Postgres are never changed
(ON CONFLICT DO NOTHING), so the script is safe to run again. Read-only on SQLite.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import asyncpg

from reasoner.core.settings import settings


def read_sqlite_owners(db_path: Path) -> list[tuple[str, str | None, str]]:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute("SELECT pipeline_id, user_id, run_id FROM pipeline_owners").fetchall()
    finally:
        conn.close()
    return [(r[0], r[1], r[2]) for r in rows]


async def copy_owners(dsn: str, rows: list[tuple[str, str | None, str]]) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        before = await conn.fetchval("SELECT count(*) FROM pipeline_owners")
        await conn.executemany(
            "INSERT INTO pipeline_owners (pipeline_id, user_id, run_id) VALUES ($1, $2, $3) "
            "ON CONFLICT (pipeline_id) DO NOTHING",
            rows,
        )
        after = await conn.fetchval("SELECT count(*) FROM pipeline_owners")
        return int(after - before)
    finally:
        await conn.close()


def main(argv: list[str]) -> int:
    db_path = Path(argv[1] if len(argv) > 1 else settings.EVENT_STORE_DB_PATH or "")
    if not db_path.is_file():
        print(f"SQLite event store not found: {db_path}", file=sys.stderr)
        return 2
    if not settings.DATABASE_URL:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    rows = read_sqlite_owners(db_path)
    inserted = asyncio.run(copy_owners(settings.DATABASE_URL.replace("+asyncpg", ""), rows))
    print(f"{len(rows)} row(s) read, {inserted} inserted, {len(rows) - inserted} already present")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

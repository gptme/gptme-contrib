"""Read cache-generation metadata without guessing timestamps for legacy data."""

import sqlite3
from datetime import datetime, timezone


def index_started_at(conn: sqlite3.Connection) -> float | None:
    """Epoch seconds when source reading began; legacy caches miss once."""
    row = conn.execute(
        "SELECT value FROM metadata WHERE key = 'index_started_at'"
    ).fetchone()
    if row is None:
        return None
    try:
        return datetime.fromisoformat(str(row[0])).timestamp()
    except ValueError:
        return None


def require_started_at(conn: sqlite3.Connection) -> str:
    """Preserve the generation time when a validated index is loaded again."""
    started_at = index_started_at(conn)
    assert started_at is not None  # is_fresh() required valid metadata
    return datetime.fromtimestamp(started_at, timezone.utc).isoformat()

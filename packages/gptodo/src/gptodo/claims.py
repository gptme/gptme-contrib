"""Read which tasks another session holds in the coordination database."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def _claim_expired(expires_at: object, now: datetime) -> bool | None:
    """Whether a claim's ``expires_at`` has passed; None when it does not parse.

    Accepts both spellings in the DB: SQLite's ``YYYY-MM-DD HH:MM:SS`` (UTC) and
    ISO 8601 with ``T`` and an offset. Compared as text, the second always sorts
    after the first, so the comparison is done on parsed instants.
    """
    if expires_at is None:
        return False
    try:
        stamp = datetime.fromisoformat(str(expires_at).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp < now


def get_claimed_task_ids(repo_root: Path) -> set[str] | None:
    """Return task IDs actively claimed by another agent in the coordination DB.

    Queries ``state/coordination/coord.db`` using stdlib sqlite3 — no coordination
    package dependency.  Returns an empty set if there is no DB, and None (after a
    warning on stderr) if the DB exists but cannot be read: the claims are unknown
    then, not absent. A claim whose expiry does not parse counts as held.
    """
    db_path = repo_root / "state" / "coordination" / "coord.db"
    if not db_path.exists():
        return set()

    prefix = "cascade:task:"
    my_agent = (
        os.environ.get("CASCADE_COORDINATION_AGENT") or os.environ.get("AGENT_ID") or ""
    ).strip()

    try:
        with closing(sqlite3.connect(str(db_path))) as conn:
            rows = conn.execute(
                """SELECT task_id, expires_at FROM work
                WHERE task_id LIKE 'cascade:task:%'
                  AND status = 'claimed'
                  AND (? = '' OR claimer IS NULL OR claimer != ?)""",
                (my_agent, my_agent),
            ).fetchall()
    except (sqlite3.Error, OSError) as e:
        print(
            f"Warning: cannot read claims from {db_path} ({e}); "
            "claimed tasks are unknown and not filtered out",
            file=sys.stderr,
        )
        return None

    now = datetime.now(timezone.utc)
    claimed: set[str] = set()
    for key, expires_at in rows:
        expired = _claim_expired(expires_at, now)
        if expired:
            continue
        task_id = key[len(prefix) :]
        if expired is None:
            print(
                f"Warning: claim on {task_id} has an unreadable expiry "
                f"({expires_at!r}); treating it as held",
                file=sys.stderr,
            )
        claimed.add(task_id)
    return claimed

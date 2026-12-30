"""Write a session's turns, leaving alone the ones that are already stored.

Most re-reads find the same turns again: the session only grew, or a new parser
changed something else. Replacing them would write every turn and its full-text
entries again.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

# seq, ts, role, tool_name, is_error, text
TurnRow = tuple[int, str | None, str, str | None, int, str]


def reusable(
    conn: sqlite3.Connection, path: str, rows: Sequence[TurnRow]
) -> tuple[int | None, int]:
    """Key of the session stored at *path* and its number of turns, if *rows* starts with them.

    ``(None, 0)`` when nothing is stored, or any stored turn differs from the new ones.
    """
    found = conn.execute("SELECT key FROM sessions WHERE path = ?", (path,)).fetchone()
    if found is None:
        return None, 0
    count = 0
    for stored in conn.execute(
        "SELECT seq, ts, role, tool_name, is_error, text FROM turn_rows"
        " WHERE session_key = ? ORDER BY seq",
        found,
    ):
        if count >= len(rows) or stored != rows[count]:
            return None, 0
        count += 1
    return found[0], count


def insert(conn: sqlite3.Connection, key: int, rows: Sequence[TurnRow]) -> None:
    conn.executemany(
        "INSERT INTO turn_rows (session_key, seq, ts, role, tool_name, is_error, text)"
        " VALUES (?,?,?,?,?,?,?)",
        [(key, *row) for row in rows],
    )


def delete_session(conn: sqlite3.Connection, path: str, *, keep_turns: bool = False) -> None:
    row = conn.execute("SELECT key FROM sessions WHERE path = ?", (path,)).fetchone()
    if row:
        conn.execute("DELETE FROM session_refs WHERE session_key = ?", row)
        if not keep_turns:  # the caller stores the session again under the same key
            conn.execute("DELETE FROM turn_rows WHERE session_key = ?", row)
        conn.execute("DELETE FROM sessions WHERE key = ?", row)

"""Bring an index of an older version up to date without building a second one.

A rebuild beside the live index needs the disk space of two and reads every
transcript, though most versions change how one harness is read. When every step
between the two versions says which harnesses it touches (:data:`UPGRADES`),
only those sessions are read again, in the live index. A run that stops part-way,
or a further version deployed meanwhile, keeps the sessions already done.

The stored version stays the old one until the run finishes. Failed upgrade reads
keep their old turns and remain due for later runs, without holding the version
back; archived sessions wait for a run that can read their bundles.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Collection
from contextlib import closing
from pathlib import Path

from . import archived_rows, session_index

EVERY_HARNESS = "*"
# Which harnesses' sessions each index version reads again: ``("copilot",)`` names
# them, ``("*",)`` is all of them. None is a rebuild, for a version that changes a
# table, or what is stored for harnesses you cannot name.
UPGRADES: dict[int, tuple[str, ...] | None] = {
    19: None,
    20: ("*",),
    21: (),
    22: ("codex",),
    23: (),
}
_TARGET = "upgrading_to"  # meta key: sessions due for this version are listed in upgrade_due


_DUE_TABLE = "CREATE TABLE IF NOT EXISTS upgrade_due (path TEXT PRIMARY KEY)"

COVERAGE_INDEX_STATEMENT = (
    "CREATE INDEX IF NOT EXISTS sessions_by_coverage"
    " ON sessions(recency_at, harness, kind, parent_reason)"
)

TURN_META_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS turn_meta (
        id INTEGER PRIMARY KEY,
        session_key INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS turn_meta_ai AFTER INSERT ON turn_rows BEGIN
        INSERT INTO turn_meta(id, session_key, seq, role)
        VALUES (new.id, new.session_key, new.seq, new.role);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS turn_meta_ad AFTER DELETE ON turn_rows BEGIN
        DELETE FROM turn_meta WHERE id = old.id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS turn_meta_au
    AFTER UPDATE OF session_key, seq, role ON turn_rows BEGIN
        UPDATE turn_meta SET session_key = new.session_key, seq = new.seq, role = new.role
        WHERE id = new.id;
    END
    """,
)


def _target(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_TARGET,)).fetchone()
    return int(row[0]) if row else None


def _steps(version: int | None, target: int | None) -> set[str] | None:
    """Harnesses still to be marked as due, or None if the index must be rebuilt."""
    current = session_index.INDEX_VERSION
    # Sessions already read by a newer parser cannot be told from the others.
    if version is None or version > current or (target or 0) > current:
        return None
    due: set[str] = set()
    for step in range(version + 1, current + 1):
        harnesses = UPGRADES.get(step)
        if harnesses is None:
            return None
        if step > (target or 0):
            due.update(harnesses)
    return due


def needs_rebuild(path: Path) -> bool:
    """Whether the index at *path* cannot reach the current version in place."""
    if not path.exists():
        return False
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        try:
            return _steps(session_index._stored_version(conn), _target(conn)) is None
        except (sqlite3.DatabaseError, ValueError):
            return True


def _touched(harnesses: Collection[str]) -> tuple[str, tuple[object, ...]]:
    """SQL condition on ``files f LEFT JOIN sessions s`` for what *harnesses* make due."""
    if not harnesses:
        return "0", ()
    # A file that failed may have no harness, and the new parser may read it.
    marks = ",".join("?" * len(harnesses))
    return (
        "(? OR s.key IS NULL OR f.error IS NOT NULL OR f.refs_error IS NOT NULL"
        f" OR s.harness IN ({marks}))",
        (EVERY_HARNESS in harnesses, *harnesses),
    )


def due_share(path: Path) -> float | None:
    """Share of indexed turns due for a version upgrade, from 0 to 1.

    Includes what a finished run left due, even at the current version: sources it
    could not read, and archived sessions that wait for their bundle.
    Returns 0 when there is no index yet, or None if the next run builds or
    continues a second index instead.

    An upgrade in place grows the file too, until SQLite has reused the space of the
    replaced rows: by up to a third when every session is read again and its turns changed.
    """
    if not path.exists():
        return 0.0
    # An unfinished rebuild is continued or started over, whatever the versions say.
    if path.with_name(path.name + session_index.STAGE_SUFFIX).exists() or needs_rebuild(path):
        return None
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        harnesses = _steps(session_index._stored_version(conn), _target(conn)) or set()
        where, params = _touched(harnesses)
        left = outdated(conn)
        total = again = 0
        for source, turns, touched in conn.execute(
            f"SELECT s.path, s.turn_count, {where}"  # noqa: S608
            " FROM sessions s LEFT JOIN files f ON f.path = s.path",
            params,
        ):
            total += turns
            if touched or source in left:
                again += turns
    return again / total if total else 0.0


def has_turn_meta(conn: sqlite3.Connection) -> bool:
    """Whether *conn* has the ``turn_meta`` side table."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'turn_meta'"
        ).fetchone()
        is not None
    )


def _ensure_turn_meta(conn: sqlite3.Connection) -> None:
    """Create and backfill ``turn_meta`` in the caller's open transaction."""
    if has_turn_meta(conn):
        return
    for stmt in TURN_META_STATEMENTS:
        conn.execute(stmt)
    conn.execute(
        "INSERT OR IGNORE INTO turn_meta(id, session_key, seq, role)"
        " SELECT id, session_key, seq, role FROM turn_rows"
    )


def begin(conn: sqlite3.Connection) -> None:
    """List the sessions that the steps up to the current version ask to read again."""
    current = session_index.INDEX_VERSION
    target = _target(conn)
    version = session_index._stored_version(conn)
    if version == current or target == current:
        return
    harnesses = _steps(version, target)
    assert harnesses is not None, "the caller checked needs_rebuild()"
    # Legacy sqlite3 transaction control does not begin a transaction for DDL.
    # Commit the schema, backfill and target together, or leave none on failure.
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        if current >= 21:
            _ensure_turn_meta(conn)
        if current >= 23:
            conn.execute(COVERAGE_INDEX_STATEMENT)
        conn.execute(_DUE_TABLE)
        where, params = _touched(harnesses)
        conn.execute(
            "INSERT OR IGNORE INTO upgrade_due SELECT f.path FROM files f"  # noqa: S608
            f" LEFT JOIN sessions s ON s.path = f.path WHERE {where}",
            params,
        )
        # Keep work for the named harnesses visible even if a fingerprint was lost.
        # Unnamed harnesses do not need this parser change. Without the fingerprint
        # reparse cannot identify a bundle, so touched archived rows remain pending.
        conn.execute(
            "INSERT OR IGNORE INTO upgrade_due SELECT s.path FROM sessions s"  # noqa: S608
            f" LEFT JOIN files f ON f.path = s.path WHERE f.path IS NULL AND {where}",
            params,
        )
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (_TARGET, str(current)))


def due(conn: sqlite3.Connection) -> set[str]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'upgrade_due'").fetchone():
        return set()
    return {path for (path,) in conn.execute("SELECT path FROM upgrade_due")}


def add_due(conn: sqlite3.Connection, paths: Collection[str]) -> None:
    if paths:
        conn.execute(_DUE_TABLE)
        conn.executemany("INSERT OR IGNORE INTO upgrade_due VALUES (?)", [(p,) for p in paths])


def outdated(conn: sqlite3.Connection) -> set[str]:
    """Sessions whose rows an older parser wrote, though the index is current.

    The rows stay for a search of the snapshot. Their turn numbers may not be the
    current parser's, so callers that cite sources must read the file instead.
    """
    return due(conn) | archived_rows.reparse_pending(conn)


def done(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("DELETE FROM upgrade_due WHERE path = ?", (path,))


def hand_to_reparse(conn: sqlite3.Connection, paths: Collection[str]) -> set[str]:
    """Leave the due sessions that are archived to the re-read from their bundles.

    Returns the ones to read from disk: an archived session can be there too, when
    it was resumed or another one took its path. Run it after the gone sessions
    were archived or dropped. The caller commits.
    """
    if not paths:
        return set()
    archived = {
        path: prefix
        for path, prefix in conn.execute(
            "SELECT path, archived_prefix FROM sessions WHERE archived_at IS NOT NULL"
        )
        if path in paths
    }
    if archived:
        pending, only = archived_rows.take_reparse_pending(conn)
        everything = pending and only is None
        archived_rows.mark_reparse_pending(
            conn, None if everything else set(archived).union(only or ())
        )
    gone = {p for p in paths if not os.path.lexists(p)}
    # Ordinary archived sessions now belong to the persistent bundle queue. A
    # continued session still owes its live suffix, even if that read fails.
    handed = {p for p, prefix in archived.items() if not prefix}
    conn.executemany("DELETE FROM upgrade_due WHERE path = ?", [(p,) for p in gone | handed])
    return set(paths) - gone


def finish(conn: sqlite3.Connection) -> None:
    """Record that the index is of the current version. The caller commits.

    A source that could not be read or parsed stays in ``upgrade_due`` for later runs. It
    does not hold the version back: one broken link would do that for good.
    """
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'version'", (str(session_index.INDEX_VERSION),)
    )
    conn.execute("DELETE FROM meta WHERE key = ?", (_TARGET,))

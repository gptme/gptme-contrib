"""The file a rebuild is written to, beside the index it will replace.

See :func:`open_build_writer`, which decides when to use one.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from pathlib import Path

from . import archived_rows, index_upgrade, session_index


COMMIT_EVERY = 1000  # files per transaction; an interrupted build loses at most these
FTS_BUFFER_BYTES = 64 * 1024 * 1024
LIVE_FTS_BUFFER_BYTES = 1024 * 1024  # SQLite's default


def _set_fts_buffer(conn: sqlite3.Connection, size: int) -> None:
    """Set how much full-text data is held in memory; the index file stores it."""
    # Only a speed-up: a SQLite that does not know the option keeps its default.
    with suppress(sqlite3.DatabaseError):
        conn.execute("INSERT INTO turns_fts(turns_fts, rank) VALUES ('hashsize', ?)", (size,))
    conn.commit()


def write_once(conn: sqlite3.Connection) -> None:
    """Set up a build to write each page to disk about once.

    A WAL writes every page twice, and it only helps readers, which a build does
    not have. A rollback journal holds just the pages that existed before the
    transaction, and a build mostly appends. Small transactions and a small
    full-text buffer make many small segments, which SQLite then merges again and
    again: the larger both are, the less is rewritten.

    An interrupted build stays usable: SQLite rolls back the open transaction.
    """
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=FULL")
    _set_fts_buffer(conn, FTS_BUFFER_BYTES)


def _roll_back(stage: Path) -> None:
    """Undo the transaction a killed build had open.

    Until then the file mixes old and new pages, and the read-only checks here,
    which ignore the journal, would take it for something else.
    """
    if stage.exists() and stage.with_name(stage.name + "-journal").exists():
        with suppress(sqlite3.DatabaseError), closing(sqlite3.connect(stage)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()


def commit_every(conn: sqlite3.Connection) -> int:
    """Files per transaction: more for a build than for the live index."""
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return session_index.COMMIT_EVERY if mode == "wal" else COMMIT_EVERY


def recover(stage: Path, path: Path) -> None:
    """Turn what an interrupted rebuild left into the index, when the index is gone.

    Either file may hold the only copy of an archived session. The stage's carry
    is deleted once its archived rows are safely in the stage, so while it exists
    it is the copy to keep: the whole old index. Without it the stage has them,
    also when another version built it: the next build upgrades it like any index.
    """
    carry = stage.with_name(stage.name + archived_rows.CARRY_SUFFIX)
    if carry.exists():
        discard(stage)
        carry.rename(path)
    elif stage.exists() and _build_version(stage) is not None:
        publish(sqlite3.connect(stage), stage, path)
    else:
        discard(stage)


_READY = "stage_ready"  # meta key: the archived sessions are in, so the build can be continued


def mark_ready(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO meta VALUES (?, '1')", (_READY,))
    conn.commit()


def can_continue(
    stage: Path, path: Path, sealed: archived_rows.Sealed, *, empty_dirs: Sequence[Path] = ()
) -> bool:
    """Whether finishing *stage* gives everything a build started now from *path* would.

    Transcripts on disk are compared one by one anyway. What the build cannot read
    again is a session whose transcript is gone, or the mark of an archived one:
    the stage must have those as the index has them. A gone session that is not
    marked counts only when *sealed* holds it, or could if ``empty_dirs`` were
    mounted: any other build drops it, so it must not make each run start over.
    Comparing the files instead would drop a finished build whenever SQLite
    tidies up the index's WAL.
    """
    if not is_current(stage):
        return False
    try:
        with closing(sqlite3.connect(path)) as old, closing(sqlite3.connect(stage)) as new:
            if not new.execute("SELECT 1 FROM meta WHERE key = ?", (_READY,)).fetchone():
                return False
            columns = {row[1] for row in old.execute("PRAGMA table_info(sessions)")}
            mark = "archived_at IS NOT NULL" if "archived_at" in columns else "0"
            staged = dict(new.execute("SELECT path, archived_at IS NOT NULL FROM sessions"))
            files = {row[1] for row in old.execute("PRAGMA table_info(files)")}
            file_id = "f.file_id" if "file_id" in files else "NULL"
            for p, marked, *stored in old.execute(
                f"SELECT s.path, {mark}, f.size, f.mtime_ns, {file_id}"  # noqa: S608
                " FROM sessions s LEFT JOIN files f ON f.path = s.path"
            ):
                if os.path.lexists(p) or (p in staged and (not marked or staged[p])):
                    continue
                if marked or empty_dirs or archived_rows.sealed_as(p, tuple(stored), sealed):
                    return False
            return True
    except sqlite3.DatabaseError:
        return False


def _build_version(stage: Path) -> int | None:
    """The index version *stage* is built for, or None if it is not a session index."""
    try:
        version, tables = session_index._probe_index(stage)
    except (OSError, sqlite3.DatabaseError, ValueError, TypeError):
        return None
    return version if {"meta", "sessions", "files", "turn_rows"} <= tables else None


def is_current(stage: Path) -> bool:
    return _build_version(stage) == session_index.INDEX_VERSION


def discard(stage: Path) -> None:
    """Delete an unfinished build, but never a file of the same name that is not one."""
    if stage.exists() and stage.stat().st_size:
        try:
            _, tables = session_index._probe_index(stage)
            # The schema is committed at once, so a build has no tables or all of them.
            ours = not tables or {"meta", "sessions", "files", "turn_rows"} <= tables
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError):
            ours = False
        if not ours:
            raise session_index.SessionIndexError(
                f"{stage} is in the way of a rebuild and is not a session index; "
                "move it aside yourself"
            )
    session_index._remove_db(stage)


def _leave_wal_mode(path: Path) -> bool:
    """Fold the WAL of the index at *path* into its main file and drop WAL mode.

    SQLite refuses while anyone has the index open, even an idle reader. After it, a
    reader that opens the old file makes no ``-wal`` or ``-shm`` beside it, which the
    new index would then share. False if a reader is in the way.
    """
    try:
        with closing(sqlite3.connect(path)) as conn:
            return bool(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete")
    except sqlite3.OperationalError:
        return False
    except sqlite3.DatabaseError:
        return True  # a broken index: nothing to keep readable


def publish(conn: sqlite3.Connection, stage: Path, path: Path) -> None:
    """Replace the index at *path* by the finished build at *stage*."""
    if path.exists():
        # Until the swap the main file must be whole without its WAL.
        if not _leave_wal_mode(path):
            conn.close()
            raise session_index.SessionIndexError(
                f"{path} is being read, so the rebuilt index was not swapped in; "
                "run 'gptme-sessions index' again to finish"
            )
    _set_fts_buffer(conn, LIVE_FTS_BUFFER_BYTES)
    conn.execute("PRAGMA journal_mode=WAL")  # as the live index is: readers beside a writer
    busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    conn.close()
    stage_wal = stage.with_name(stage.name + "-wal")
    if busy or (stage_wal.exists() and stage_wal.stat().st_size):
        raise session_index.SessionIndexError(
            f"the rebuilt index {stage} still has uncheckpointed data; run 'gptme-sessions index' "
            "again to finish"
        )
    # A WAL left beside a broken old index would be applied to the new file.
    for suffix in ("-wal", "-shm"):
        stage.with_name(stage.name + suffix).unlink(missing_ok=True)
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    os.replace(stage, path)
    with suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def open_build_writer(
    path: Path,
    rebuild: bool,
    sealed: archived_rows.Sealed,
    *,
    sealing: bool = False,
    empty_dirs: Sequence[Path] = (),
) -> tuple[sqlite3.Connection, int, list[Path], Callable[[], None]]:
    """Open the index for a build; caller holds the writer lock.

    Returns the connection, the number of carried archived sessions, the
    transcripts this build must read besides those it was given, and a
    ``publish`` callable to run once the build is complete.

    Those transcripts are the ones the old index holds, unless ``rebuild`` was
    asked for: a run for the last week that happens to upgrade the index, or to
    finish an interrupted rebuild, must not swap in an index of one week.

    A rebuild or version change is built in a file beside the index and swapped
    in by ``publish``, so the old index keeps answering search, read and sql for
    the whole build. That costs the disk space of two indexes meanwhile. A run
    that stopped part-way leaves the file; the next run continues it, unless the
    old index has archived sessions the unfinished one lacks. ``rebuild`` always
    starts over.

    A version change that says which harnesses it touches needs no second file:
    see :mod:`.index_upgrade`.
    """
    stage = path.with_name(path.name + session_index.STAGE_SUFFIX)
    carry = stage.with_name(stage.name + archived_rows.CARRY_SUFFIX)
    _roll_back(stage)
    if not path.exists():
        recover(stage, path)
    if not path.exists():
        return (
            *session_index._open_writer_counting(path, rebuild, sealing, empty_dirs),
            [],
            lambda: None,
        )
    session_index._sweep_stale_probes(path)
    session_index._sweep_stale_probes(stage)
    version = session_index._existing_version(path)
    asked = rebuild
    resume = False
    if stage.exists():
        resume = not rebuild and can_continue(stage, path, sealed, empty_dirs=empty_dirs)
        if not resume:
            # A run the unmounted archive will refuse must not throw the stage away first.
            archived_rows.refuse_unmounted(path, empty_dirs)
            discard(stage)
            session_index._remove_db(carry)
            rebuild = True  # the build that was asked for never finished: start over
    parked = path.with_name(path.name + archived_rows.CARRY_SUFFIX)
    if not (rebuild or resume or index_upgrade.needs_rebuild(path)):
        if version != session_index.INDEX_VERSION:
            archived_rows.drop_stale_carry(path, parked)
        conn, carried = session_index._connect_writer(path, False, parked)
        index_upgrade.begin(conn)
        return conn, carried, [], lambda: None
    # An index parked by an older release and never restored duplicates this one.
    archived_rows.drop_stale_carry(path, parked)
    if not resume:
        session_index._remove_db(carry)
        archived_rows.park(path, carry, sealing=sealing, empty_dirs=empty_dirs, keep=True)
    conn, carried = session_index._connect_writer(stage, not resume, carry, stage=True)
    if not resume:
        mark_ready(conn)

    owed = [] if asked else _sources_on_disk(path)
    return conn, carried, owed, lambda: publish(conn, stage, path)


def _sources_on_disk(path: Path) -> list[Path]:
    with closing(sqlite3.connect(path)) as old:
        return [Path(p) for (p,) in old.execute("SELECT path FROM files") if os.path.lexists(p)]

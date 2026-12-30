"""Index rows of sessions whose transcript left the disk but sits in a sealed bundle.

For these sessions the index is no longer a cache of a file on disk, so every
step here prefers keeping rows over dropping them: only a session with no
matching sealed member is dropped.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import product
from pathlib import Path

from . import index_upgrade, session_index
from .agy import full_companion_path, restore_truncated_fields
from .archive import SealedMember, iter_verified, verify_members
from .compressed import COMPRESSED_SUFFIX
from .trajectory import parse_trajectory
from .transcript import read_transcript

logger = logging.getLogger(__name__)

CARRY_SUFFIX = ".carry"
# Set when rows were carried into a fresh index without any bundle to re-read
# them from (a version bump on a plain ``index`` run). The next build that is
# given archives re-renders them, even though it no longer sees a carry.
REPARSE_PENDING = "reparse_pending"
_CARRIED = ("sessions", "turn_rows", "session_refs", "files")

# ``(size, metadata token, file_id)`` of a ``files`` row.
Fingerprint = tuple[int, int, "str | None"]
Sealed = Mapping[str, Sequence[SealedMember]]
# ``archived_at`` of a session whose bundle matched but did not verify: the rows
# are kept by every later run, with or without ``--archive``, and the next run
# that can read the bundle promotes the mark to a plain timestamp.
UNVERIFIED = "unverified:"
# A resumed session whose live segment is not archived: no bundle has vouched for
# the turns after its prefix, and no prune recorded that it is removing them.
_LIVE_SUFFIX = "archived_prefix > 0 AND archived_prefix < turn_count AND prune_prefix IS NULL"


def is_archived(conn: sqlite3.Connection, path: Path) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sessions WHERE path = ? AND archived_at IS NOT NULL", (str(path),)
    ).fetchone()
    return row is not None


def _gone(paths: Iterable[str]) -> list[str]:
    return [p for p in paths if not os.path.lexists(p)]


def _retained_paths(conn: sqlite3.Connection, schema: str = "main") -> list[str]:
    """Also carry a resumed session: its live file lacks its sealed prefix."""
    columns = {r[1] for r in conn.execute(f"PRAGMA {schema}.table_info(sessions)")}
    prefix = "archived_prefix" if "archived_prefix" in columns else "0"
    mark = "archived_at" if "archived_at" in columns else "NULL"
    return [
        path
        for path, count, archived in conn.execute(  # noqa: S608
            f"SELECT path, {prefix}, {mark} FROM {schema}.sessions"
        )
        # On an upgrade the old schema has no boundary yet, but an archived
        # row beside a recreated file is exactly the history we must preserve.
        if count or archived is not None or not os.path.lexists(path)
    ]


def _unvouched(conn: sqlite3.Connection) -> list[str]:
    """Sessions with turns that are in no file on disk and in no known bundle."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    if "archived_at" not in columns:
        where = "1"
    elif "archived_prefix" not in columns:
        where = "archived_at IS NULL"
    else:
        where = f"archived_at IS NULL OR ({_LIVE_SUFFIX})"
    return _gone(p for (p,) in conn.execute(f"SELECT path FROM sessions WHERE {where}"))  # noqa: S608


def _unmounted(empty_dirs: Sequence[Path], count: int) -> session_index.SessionIndexError:
    return session_index.SessionIndexError(
        f"no sealed manifests found in {', '.join(map(str, empty_dirs))}, and {count} "
        "indexed sessions have no transcript on disk; is the archive drive mounted? "
        "Nothing was dropped."
    )


def refuse_unmounted(path: Path, empty_dirs: Sequence[Path]) -> None:
    """Raise what :func:`park` would raise for an unmounted archive, but earlier.

    For a caller that is about to throw something away and then park: the run
    refuses anyway, so what it would have thrown away must stay.
    """
    if not empty_dirs:
        return
    try:
        with closing(sqlite3.connect(path)) as old:
            columns = {row[1] for row in old.execute("PRAGMA table_info(sessions)")}
            files = {row[1] for row in old.execute("PRAGMA table_info(files)")}
            if "path" not in columns or "file_id" not in files:
                return
            unmarked = _unvouched(old)
    except sqlite3.DatabaseError:
        return
    if unmarked:
        raise _unmounted(empty_dirs, len(unmarked))


def park(
    path: Path,
    carry: Path,
    *,
    sealing: bool = False,
    empty_dirs: Sequence[Path] = (),
    keep: bool = False,
) -> bool:
    """Move an index aside if it holds sessions whose transcript is gone.

    Those have no file to re-read, so discarding the index would lose them.
    Only a marked session, or an unmarked one when this run reads sealed
    manifests (``sealing``), can outlive the rebuild; any other gone session is
    dropped anyway, so it never makes a rebuild wait for a reader.
    Returns False when there is nothing to keep. Raises when that cannot be
    established, or when a reader stops the WAL from being folded in: the WAL
    may hold the only copy of the rows. Also raises, before anything moves,
    when ``empty_dirs`` (see :func:`archive_gone`) could hold the bundle of an
    unmarked gone session: parking first would leave a rebuilt index with only
    the carried sessions when :func:`archive_gone` then refuses.

    With ``keep`` the index stays where it is, readable, and *carry* is a hard
    link to it (a copy where links are refused): the caller builds the new index
    beside it and swaps it in when done.
    """
    try:
        with closing(sqlite3.connect(path)) as old:
            columns = {row[1] for row in old.execute("PRAGMA table_info(sessions)")}
            files = {row[1] for row in old.execute("PRAGMA table_info(files)")}
            if "path" not in columns or "file_id" not in files:
                return False  # too old to match against a sealed member
            # An index from before ``archived_at`` may still hold a session that was
            # sealed and lost its transcript since the last run.
            mark = "archived_at" if "archived_at" in columns else "NULL"
            rows = old.execute(f"SELECT path, {mark} FROM sessions").fetchall()  # noqa: S608
            gone_paths = set(_retained_paths(old))
            unmarked = _unvouched(old)
            if empty_dirs and unmarked:
                raise _unmounted(empty_dirs, len(unmarked))
            if not any(mark is not None and p in gone_paths for p, mark in rows) and not (
                sealing and unmarked
            ):
                return False
            busy = old.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise session_index.SessionIndexError(
            f"cannot tell whether {path} holds archived sessions, so it was not discarded "
            f"({exc}); retry, or move it aside yourself"
        ) from exc
    if busy:
        raise session_index.SessionIndexError(
            f"{path} is being read and holds archived sessions; retry the rebuild when the "
            "reader is done"
        )
    if keep:
        carry.unlink(missing_ok=True)
        try:
            os.link(path, carry)
        except OSError:
            session_index._create_private(carry)  # copyfile alone would follow the umask
            try:
                shutil.copyfile(path, carry)
            except OSError as exc:
                carry.unlink(missing_ok=True)  # a truncated copy would pass for the index
                raise session_index.SessionIndexError(
                    f"could not copy {path} to {carry} ({exc}); a rebuild needs room for "
                    "three indexes"
                ) from exc
        return True
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    os.replace(path, carry)
    return True


def drop_stale_carry(path: Path, carry: Path) -> None:
    """Delete a parked index that an index holding sessions already supersedes.

    ``carry_over`` leaves the parked file behind when a reader blocks its
    checkpoint, so both files exist, and the index holds the carried rows. An
    index with no sessions means the copy never committed: the carry is then
    the only copy and stays.
    """
    if not carry.exists():
        return
    with closing(sqlite3.connect(path)) as conn:
        if conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is not None:
            carry.unlink(missing_ok=True)


def carry_over(conn: sqlite3.Connection, carry: Path) -> int:
    """Copy sessions whose transcript is gone from a parked index, then drop it.

    Runs on an empty index, so the old row keys carry over unchanged and the
    turns, refs and file records stay attached. Columns present in both
    versions are copied, so a schema change does not lose the sessions.
    Idempotent: a non-empty index means an earlier run already committed the copy.
    Returns the number of sessions carried. The caller still decides which of
    them a sealed bundle vouches for.
    """
    carried = 0
    if conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is None:
        conn.execute("ATTACH DATABASE ? AS old", (str(carry),))
        try:
            gone = _retained_paths(conn, "old")
            # One statement per session: ``turn_rows`` has an insert trigger, so
            # SQLite first collects all rows of an INSERT ... SELECT in a temp
            # table, and the writer keeps those in memory. In a single statement
            # that is the text of every archived session at once.
            by_key = "session_key = (SELECT key FROM old.sessions WHERE path = ?)"
            where = {
                "sessions": "path = ?",
                "turn_rows": by_key,
                "session_refs": by_key,
                "files": "path = ?",
            }
            with conn:
                for table in _CARRIED:
                    new_cols = [r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")]
                    old_cols = {r[1] for r in conn.execute(f"PRAGMA old.table_info({table})")}
                    cols = ", ".join(c for c in new_cols if c in old_cols)
                    conn.executemany(
                        f"INSERT INTO main.{table} ({cols}) SELECT {cols} FROM old.{table}"  # noqa: S608
                        f" WHERE {where[table]}",
                        [(p,) for p in gone],
                    )
                # Re-read a file that is still there even if its stat is unchanged.
                # The fingerprint of a file that differs stays: it is the key to
                # the sealed member that :func:`reparse` reads the rows from.
                indexed = {
                    path: (size, token, file_id)
                    for path, size, token, file_id in conn.execute(
                        "SELECT path, size, mtime_ns, file_id FROM main.files"
                    )
                }
                _forget_stat(
                    conn, [p for p in gone if os.path.lexists(p) and _is_indexed_file(p, indexed)]
                )
                # In the same transaction: a run killed before the re-read is done
                # no longer has the parked index to tell it that one is due.
                if gone:
                    mark_reparse_pending(conn)
            carried = len(gone)
        finally:
            conn.execute("DETACH DATABASE old")
    # A synchronous=NORMAL commit is not durable until a checkpoint, and the
    # parked index is the only other copy. If a reader blocks it, the parked
    # file stays and the next run drops it. TRUNCATE, because the copy is one
    # transaction: its WAL is as large as all archived sessions together and
    # would keep that size on disk for the rest of the build.
    if not conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        carry.unlink(missing_ok=True)
    return carried


def _forget_stat(conn: sqlite3.Connection, paths: Iterable[str]) -> None:
    """Make the next build read these files, whatever their stat says."""
    conn.executemany("UPDATE files SET mtime_ns = -1 WHERE path = ?", [(p,) for p in paths])


def mark_reparse_pending(conn: sqlite3.Connection, only: Collection[str] | None = None) -> None:
    """Remember that carried rows still need a parser re-read from their bundle:
    the sessions in *only*, or all of them."""
    value = json.dumps(None if only is None else sorted(only))
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (REPARSE_PENDING, value))


def take_reparse_pending(conn: sqlite3.Connection) -> tuple[bool, list[str] | None]:
    """Return and clear the pending mark, so a re-read does not repeat every run.

    The second value is what ``mark_reparse_pending`` got as *only*.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (REPARSE_PENDING,)).fetchone()
    if row is None:
        return False, None
    conn.execute("DELETE FROM meta WHERE key = ?", (REPARSE_PENDING,))
    only = json.loads(row[0])
    return True, only if isinstance(only, list) else None


def reparse_pending(conn: sqlite3.Connection) -> set[str]:
    """Archived sessions that still wait for that re-read.

    Without continued ones: :func:`reparse` never replaces their sealed prefix, so
    they would wait forever. Their live suffix is read from disk.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (REPARSE_PENDING,)).fetchone()
    if row is None:
        return set()
    only = json.loads(row[0])
    archived = {
        path
        for (path,) in conn.execute(
            "SELECT path FROM sessions WHERE archived_at IS NOT NULL AND archived_prefix = 0"
        )
    }
    return archived.intersection(only) if isinstance(only, list) else archived


def sealed_as(path: str, stored: Fingerprint, sealed: Sealed) -> tuple[SealedMember, ...] | None:
    """The sealed members holding exactly the bytes a ``files`` row describes.

    One member, or two for a native agy log read together with its full
    companion. Compares size, inode and the metadata token (mtime plus
    identity). A device number may have been renumbered since, so the stored
    one is trusted for the token. Every sealed version of the path is tried.
    """
    size, token, file_id = stored
    if file_id is None or path not in sealed:
        return None
    ids = file_id.split("|")
    versions = [sealed[path]]
    if len(ids) == 2:
        companion = full_companion_path(Path(path))
        versions.append(sealed.get(str(companion), ()))
    for members in product(*versions):
        stamp = ":".join(f"{m.member.mtime_ns}:{i}" for m, i in zip(members, ids))
        if (
            len(members) == len(ids)
            and size == sum(m.member.size for m in members)
            and [i.rpartition(":")[2] for i in ids] == [str(m.member.ino) for m in members]
            and token == session_index._stamp_token(stamp)
        ):
            return members
    return None


@dataclass
class Kept:
    """Gone transcripts whose rows must stay."""

    archived: set[str] = field(default_factory=set)  # already marked and verified
    newly: set[str] = field(default_factory=set)  # verified in a bundle just now
    unverified: set[str] = field(default_factory=set)  # sealed, but the bundle did not verify
    # resumed sessions whose live segment is in no bundle: only the prefix stays
    prefix_only: set[str] = field(default_factory=set)

    def __contains__(self, path: str) -> bool:
        return path in self.archived or path in self.newly or path in self.unverified


def _is_indexed_file(path: str, known: Mapping[str, Fingerprint]) -> bool:
    """Whether the file at *path* is the one the index last read (size and mtime)."""
    stored = known.get(path)
    if stored is None:
        return True
    try:
        return session_index._source_fingerprint(Path(path)) == stored[:2]
    except OSError:
        return True


def archive_gone(
    conn: sqlite3.Connection,
    gone: Sequence[str],
    known: Mapping[str, Fingerprint],
    sealed: Sealed,
    *,
    empty_dirs: Sequence[Path] = (),
) -> Kept:
    """Mark gone sessions that a sealed bundle holds, and say which rows to keep.

    A session stays archived once marked. A newly missing one is marked when
    the exact file that was indexed is sealed and its sha256 holds in the
    bundle; the bundle is read once, here, not on every build. When the bundle
    cannot be read or no longer matches (a damaged file, a bundle gone from the
    drive), the rows are kept and marked ``unverified:``, so later builds keep
    them even without ``--archive``; the first build that can read the bundle
    verifies them. They may be the last readable copy.

    ``empty_dirs`` are the named archive directories that hold no manifest. Such
    a directory (an unmounted drive) may hold the bundle of any gone session, and
    the other directories cannot say it does not, so unmarked gone sessions are
    not dropped: that raises instead.

    The live segment of a resumed session follows the same rules as a whole
    session: vouched for, it joins the archived prefix; never sealed, it is for
    the caller to drop (:func:`drop_live_suffix`).
    """
    kept = Kept()
    # A transcript moved back with its inode and mtime intact counts as
    # unchanged, so no re-read would clear the mark. A file that differs from
    # the one indexed keeps the mark: the re-read decides whether it is the same
    # session, and an unrelated one at the same path must not take the rows.
    marked = conn.execute("SELECT path FROM sessions WHERE archived_at IS NOT NULL").fetchall()
    back = [row for row in marked if os.path.lexists(row[0]) and _is_indexed_file(row[0], known)]
    pending = reparse_pending(conn)
    conn.executemany(
        "UPDATE sessions SET archived_at = NULL WHERE path = ? AND archived_prefix = 0", back
    )
    # No longer archived, so the re-read from a bundle passes them by.
    index_upgrade.add_due(conn, pending - reparse_pending(conn))
    # Seen again unchanged, so the prune that meant to remove it was killed first.
    conn.executemany("UPDATE sessions SET prune_prefix = NULL WHERE path = ?", back)
    if not gone:
        return kept
    # Prune verified these and was killed after the unlink: finish its work.
    conn.executemany(
        "UPDATE sessions SET archived_prefix = turn_count, prune_prefix = NULL"
        " WHERE path = ? AND archived_prefix > 0 AND prune_prefix IS NOT NULL",
        [(p,) for p in gone],
    )
    # The mark of a resumed session is about its prefix, not about what is gone now.
    resumed = {p for (p,) in conn.execute(f"SELECT path FROM sessions WHERE {_LIVE_SUFFIX}")}  # noqa: S608
    indexed = {
        path: None if path in resumed else mark
        for path, mark in conn.execute("SELECT path, archived_at FROM sessions")
    }
    members: dict[str, tuple[SealedMember, ...]] = {}
    wanted: dict[Path, dict[str, str]] = {}  # bundle -> {arcname: sha256}
    unmarked = [p for p in gone if p in indexed and indexed[p] is None]
    if empty_dirs and unmarked:
        raise _unmounted(empty_dirs, len(unmarked))
    for path in gone:
        if path not in indexed:
            continue
        mark = indexed[path]
        if mark is not None and not mark.startswith(UNVERIFIED):
            kept.archived.add(path)
        elif found := sealed_as(path, known[path], sealed):
            members[path] = found
            for m in found:
                wanted.setdefault(m.bundle, {})[m.member.arcname] = m.member.sha256
        elif mark is not None:  # sealed earlier, bundle not readable now
            kept.unverified.add(path)
        elif path in resumed:
            kept.prefix_only.add(path)
    ok = {
        (bundle, name) for bundle, names in wanted.items() for name in verify_members(bundle, names)
    }
    for path, found in members.items():
        if all((m.bundle, m.member.arcname) in ok for m in found):
            kept.newly.add(path)
        else:
            kept.unverified.add(path)
            logger.warning("%s left the disk and its bundle does not verify; rows kept", path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.executemany(
        "UPDATE sessions SET archived_at = ? WHERE path = ?",
        [(now, p) for p in kept.newly]
        + [(UNVERIFIED + now, p) for p in kept.unverified if indexed[p] is None],
    )
    # The next recreation appends after this segment instead of replacing it.
    conn.executemany(
        "UPDATE sessions SET archived_prefix = turn_count WHERE path = ?",
        [(p,) for p in resumed & (kept.newly | kept.unverified)],
    )
    return kept


def drop_live_suffix(conn: sqlite3.Connection, path: str) -> None:
    """Drop the unsealed live segment of a resumed session, and keep its prefix."""
    key, prefix = conn.execute(
        "SELECT key, archived_prefix FROM sessions WHERE path = ?", (path,)
    ).fetchone()
    for table in ("turn_rows", "session_refs"):
        conn.execute(f"DELETE FROM {table} WHERE session_key = ? AND seq >= ?", (key, prefix))  # noqa: S608
    conn.execute(
        "UPDATE sessions SET turn_count = archived_prefix, last_activity = COALESCE("
        "(SELECT max(ts) FROM turn_rows WHERE session_key = key), last_activity) WHERE key = ?",
        (key,),
    )
    _forget_stat(conn, [path])  # moved back, the file is not the one these rows describe


def replaced_since(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Archived sessions also indexed in their other form: ``(old, new)`` paths.

    Codex replaces ``X.jsonl`` by ``X.jsonl.zst``, and back when the session is
    resumed. When the old file was sealed, its row would stay beside the new one,
    and the session id would name two sessions. Only a new file that was read
    without error counts, and only if no turn is missing (a cut-off compression):
    otherwise the archived rows may be the last readable copy. A compressed file
    may also be in a verified bundle; a plain one must be on disk, or two
    archived rows would each replace the other.
    """
    return conn.execute(
        "SELECT old.path, new.path FROM sessions old"
        " JOIN sessions new ON new.session_id = old.session_id AND (new.path = old.path || ?"
        "  OR (old.path = new.path || ? AND new.archived_at IS NULL))"
        " JOIN files ON files.path = new.path"
        " WHERE old.archived_at IS NOT NULL AND files.error IS NULL"
        " AND new.turn_count >= old.turn_count"
        " AND (new.archived_at IS NULL OR new.archived_at NOT LIKE ?)",
        (COMPRESSED_SUFFIX, COMPRESSED_SUFFIX, UNVERIFIED + "%"),
    ).fetchall()


def _sealed_versions(
    path: str, file_id: str | None, sealed: Sealed
) -> list[tuple[SealedMember, ...]]:
    """What the bundles hold for *path*: single members, or pairs for a native agy
    log that was read together with its full companion."""
    versions = [sealed.get(path, ())]
    if file_id is not None and "|" in file_id:
        versions.append(sealed.get(str(full_companion_path(Path(path))), ()))
    # Without the original fingerprint, only a pair sealed together establishes
    # which full companion belongs to the compact log being restored.
    return [members for members in product(*versions) if len({m.bundle for m in members}) == 1]


def _sealed_data(path: str, members: Sequence[SealedMember]) -> bytes | None:
    """Read every verified member, restoring native agy fields from its sealed companion."""
    contents = []
    for entry in members:
        data = dict(iter_verified(entry.bundle, {entry.member.arcname: entry.member.sha256}))
        if entry.member.arcname not in data:
            return None
        contents.append(data[entry.member.arcname])
    if len(contents) == 1:
        return contents[0]
    records = restore_truncated_fields(
        parse_trajectory(Path(path), data=contents[0]), Path(path), full_data=contents[1]
    )
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def _is_sealed_session(
    conn: sqlite3.Connection, path: str, members: Sequence[SealedMember]
) -> bool | None:
    """Whether the row at *path* and *members* are one session, by the rule for a
    changed file on disk: a gptme path can be reused by an unrelated chat.

    None when the member cannot be read: keep the rows, but retry the identity
    check before replacing their fingerprint or reading sealed text into them.
    """
    try:
        data = _sealed_data(path, members)
        if data is None:
            return None
        transcript = read_transcript(Path(path), data=data, mtime_ns=members[0].member.mtime_ns)
    except Exception:  # noqa: BLE001 — as in _index_file: one bad member must not stop the build
        return None
    return session_index._carried_join(conn, Path(path), transcript) is not None


def _unread_before(conn: sqlite3.Connection, path: str) -> set[str] | None:
    """The sha256 of the members that earlier runs could not read for *path*. None
    when the mark names none: ``archive_gone`` set it, for the exact file sealed."""
    (mark,) = conn.execute("SELECT archived_at FROM sessions WHERE path = ?", (path,)).fetchone()
    if mark is None:
        return set()
    _, _, unread = mark.partition(" ")
    return set(unread.split(",")) if unread else None


def fall_back_to_sealed(
    conn: sqlite3.Connection,
    gone: Sequence[str],
    known: dict[str, Fingerprint],
    sealed: Sealed,
) -> list[str]:
    """Point the rows of a file that left the disk at a sealed member that is not
    the exact file indexed, so ``archive_gone`` can verify and keep them.

    Two cases. A copy restored from a bundle has the size and the messages of its
    member, but its own inode and mtime, and indexing it cleared the archived mark. And a
    compressed rollout that was never sealed itself goes back to the path of the
    plain one, which undoes ``replaced_since``.

    The file may have held other turns than were sealed, so the sessions are also
    marked for a re-read: the index must show what the bundle holds, as a rebuild
    would, including both members of a native agy pair. Updates *known* and returns
    the gone paths under their new names.
    """
    paths = []
    restored = set()
    for path in gone:
        target = path
        size, _, stored_id = known[path]
        found = [
            members
            for members in _sealed_versions(path, stored_id, sealed)
            if sum(m.member.size for m in members) == size
        ]
        plain = path.removesuffix(COMPRESSED_SUFFIX)
        if not found and plain not in known and not os.path.lexists(plain):
            target = plain
            found = _sealed_versions(plain, None, sealed)
        if (
            not found
            or sealed_as(path, known[path], sealed)
            # Retry unknown identities only at the same path. An unverified
            # compressed row may hold newer turns than the sealed plain one.
            or not conn.execute(
                "SELECT 1 FROM sessions WHERE path = ?"
                " AND (archived_at IS NULL OR (path = ? AND archived_at LIKE ?))",
                (path, target, UNVERIFIED + "%"),
            ).fetchone()
        ):
            paths.append(path)
            continue
        found.sort(key=lambda members: [m.member.mtime_ns for m in members], reverse=True)
        newest = found[0]
        if target == path:
            same = False
            unread = _unread_before(conn, path)
            for candidate in found:
                sha256 = candidate[0].member.sha256
                match = _is_sealed_session(conn, path, candidate)
                if match:
                    newest, same = candidate, True
                    break
                if unread is not None:
                    unread.add(sha256) if match is None else unread.discard(sha256)
            if not same and unread:
                # A member that could not be read, now or by an earlier run that was
                # given its directory, may still hold this session, and the rows may
                # be the last readable copy. Mark them for keeping, not as a match:
                # the original fingerprint forces a fresh check.
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                conn.execute(
                    "UPDATE sessions SET archived_at = ? WHERE path = ?",
                    (f"{UNVERIFIED}{now} {','.join(sorted(unread))}", path),
                )
                paths.append(path)
                continue
            if not same:
                if unread is not None:
                    conn.execute("UPDATE sessions SET archived_at = NULL WHERE path = ?", (path,))
                paths.append(path)
                continue
        ids = [f"0:{m.member.ino}" for m in newest]  # the device is not recorded, and not compared
        file_id = "|".join(ids)
        token = session_index._stamp_token(
            ":".join(f"{m.member.mtime_ns}:{i}" for m, i in zip(newest, ids))
        )
        size = sum(m.member.size for m in newest)
        conn.execute("UPDATE sessions SET path = ? WHERE path = ?", (target, path))
        conn.execute(
            "UPDATE files SET path = ?, size = ?, mtime_ns = ?, file_id = ? WHERE path = ?",
            (target, size, token, file_id, path),
        )
        del known[path]
        known[target] = (size, token, file_id)
        paths.append(target)
        restored.add(target)
    if restored:
        pending, only = take_reparse_pending(conn)
        if not pending or only is not None:  # None: every session is already due
            only = [*(only or ()), *restored]
        mark_reparse_pending(conn, only)
    return paths


def hand_over(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Give the row at *new* what only the row at *old* knows, before *old* is dropped:
    the context the parser can no longer read, and the ledger fields."""
    _restore_context(conn, new, _live_context(conn, old))
    fields = ", ".join(session_index._JOIN_FIELDS)
    conn.execute(
        f"UPDATE sessions SET ({fields}) = (SELECT {fields} FROM sessions WHERE path = ?)"  # noqa: S608
        " WHERE path = ? AND record_id IS NULL",
        (old, new),
    )


def reparse(
    conn: sqlite3.Connection,
    known: Mapping[str, Fingerprint],
    sealed: Sealed,
    only: Collection[str] | None = None,
) -> int:
    """Re-read carried archived sessions from their bundles, so they follow the
    current parser. A session whose members no longer verify keeps its carried
    rows. Native agy pairs are read together, including their full companion.

    With *only*, just those sessions. Returns the number re-read. Sessions to
    retry later are left marked as pending: no bundle in *sealed* holds them, or
    a member did not verify or did not parse.

    Commits after every bundle, with the sessions still to do in the pending mark.
    Re-reading a large archive takes hours, and a run that is killed part-way must
    neither start over nor forget the rest.
    """
    wanted: dict[Path, dict[str, str]] = {}
    by_member: dict[tuple[Path, str], tuple[str, str, SealedMember]] = {}
    pairs: dict[str, tuple[str, Sequence[SealedMember]]] = {}
    unreadable: set[str] = set()
    for path, archived_at in conn.execute(
        # A continued session spans multiple segments. No single sealed member
        # can replace it; keep its last-good prefix rather than lose history.
        "SELECT path, archived_at FROM sessions WHERE archived_at IS NOT NULL AND archived_prefix = 0"
    ).fetchall():
        if only is not None and path not in only:
            continue
        found = sealed_as(path, known[path], sealed) if path in known else None
        if found and len(found) == 1:
            (entry,) = found
            wanted.setdefault(entry.bundle, {})[entry.member.arcname] = entry.member.sha256
            by_member[(entry.bundle, entry.member.arcname)] = (path, archived_at, entry)
        elif found:
            pairs[path] = (archived_at, found)
        else:
            unreadable.add(path)  # its bundle may be in a directory not named this time
    done = 0
    todo = {path for path, _, _ in by_member.values()} | pairs.keys()

    def reread(path: str, archived_at: str, entry: SealedMember, data: bytes) -> int:
        size, token, file_id = known[path]
        context = _live_context(conn, path)
        errors = conn.execute(
            "SELECT error, refs_error FROM files WHERE path = ?", (path,)
        ).fetchone()
        if session_index._index_file(
            conn,
            Path(path),
            size,
            token,
            file_id=file_id,
            data=data,
            data_mtime_ns=entry.member.mtime_ns,
        ):
            conn.execute("UPDATE sessions SET archived_at = ? WHERE path = ?", (archived_at, path))
            _restore_context(conn, path, context)
            return 1
        # The parser failed and the carried rows stay, so the session is
        # still indexed: drop the error mark and retry on a later run.
        conn.execute("UPDATE files SET error = ?, refs_error = ? WHERE path = ?", (*errors, path))
        unreadable.add(path)
        return 0

    for bundle, expected in wanted.items():
        read: set[str] = set()
        for arcname, data in iter_verified(bundle, expected):
            read.add(arcname)
            path, archived_at, entry = by_member[(bundle, arcname)]
            done += reread(path, archived_at, entry, data)
        unreadable.update(by_member[(bundle, name)][0] for name in set(expected) - read)
        todo.difference_update(by_member[(bundle, name)][0] for name in expected)
        _save_pending(conn, todo | unreadable)
    for path, (archived_at, members) in pairs.items():
        try:
            pair_data = _sealed_data(path, members)
        except Exception:  # noqa: BLE001 — keep carried rows on a parser failure
            pair_data = None
        if pair_data is None:
            unreadable.add(path)
        else:
            done += reread(path, archived_at, members[0], pair_data)
        todo.discard(path)
        _save_pending(conn, todo | unreadable)
    if not wanted and not pairs:
        _save_pending(conn, unreadable)
    return done


def _save_pending(conn: sqlite3.Connection, paths: Collection[str]) -> None:
    if paths:
        mark_reparse_pending(conn, paths)
    else:
        conn.execute("DELETE FROM meta WHERE key = ?", (REPARSE_PENDING,))
    conn.commit()


_RefKey = tuple[object, ...]
_Context = tuple[tuple[object, ...], dict[_RefKey, set[tuple[str, "str | None"]]]]


def _live_context(conn: sqlite3.Connection, path: str) -> _Context:
    """What the parser once read from around the transcript, not from its bytes.

    The session directory (gptme's model) and the working directory (the repo
    of a bare ``gh`` command) are usually gone by the time a bundle is re-read.
    The project of a Claude Code session is worse than missing: without the
    file it falls back to a lossy decoding of the directory name. A gptme
    directory may even hold another session by now, with its own model. So the
    carried project, name and gptme model win over the re-read ones. The kind of
    run and the host are not in the bytes at all.
    """
    key, *fields = conn.execute(
        "SELECT key, model, project, session_name, kind, kind_source, host"
        " FROM sessions WHERE path = ?",
        (path,),
    ).fetchone()
    refs: dict[_RefKey, set[tuple[str, str | None]]] = {}
    for repo, head_repo, *ref in conn.execute(
        "SELECT repo, head_repo, seq, kind, action, number, branch FROM session_refs"
        " WHERE session_key = ? AND repo IS NOT NULL",
        (key,),
    ):
        refs.setdefault(tuple(ref), set()).add((repo, head_repo))
    return tuple(fields), refs


def _restore_context(conn: sqlite3.Connection, path: str, context: _Context) -> None:
    (model, *names), refs = context
    # `names` is project, session_name, kind, kind_source, host, all read from the
    # old row in _live_context. kind, kind_source and host are written back as
    # carried (no COALESCE): the re-read has no value of its own for them.
    conn.execute(
        "UPDATE sessions SET model = CASE harness WHEN 'gptme' THEN COALESCE(?, model)"
        " ELSE COALESCE(model, ?) END, project = COALESCE(?, project),"
        " session_name = COALESCE(?, session_name), kind = ?, kind_source = ?, host = ?"
        " WHERE path = ?",
        (model, model, *names, path),
    )
    for rowid, *ref in conn.execute(
        "SELECT r.rowid, r.seq, r.kind, r.action, r.number, r.branch FROM session_refs r"
        " JOIN sessions s ON s.key = r.session_key WHERE s.path = ? AND r.repo IS NULL",
        (path,),
    ).fetchall():
        known = refs.get(tuple(ref), set())
        if len(known) == 1:
            ((repo, head_repo),) = known
            conn.execute(
                "UPDATE session_refs SET repo = ?, head_repo = COALESCE(head_repo, ?)"
                " WHERE rowid = ?",
                (repo, head_repo, rowid),
            )

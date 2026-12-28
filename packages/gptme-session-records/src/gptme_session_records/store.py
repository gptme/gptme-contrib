"""SessionStore — append-only JSONL persistence for session records."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, TextIO

from .behavior_history import BehaviorHistory
from .grade_history import GradeHistory
from .record import ATTEMPT_KINDS, SessionRecord

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_MONTH_RE = re.compile(r"\d{4}-\d{2}")


def window_start(days: float | None) -> datetime | None:
    """Start of a window of ``days`` ending now; None when it has no start."""
    if days is None:
        return None
    try:
        return datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError:  # longer than the calendar
        return None


def _fsync_directory(path: Path) -> None:
    """Persist directory-entry changes before acknowledging a mutation."""
    if not hasattr(os, "O_DIRECTORY"):
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


#: The largest common file system block (ZFS). Smaller blocks divide it.
_SHARE_BLOCK = 128 * 1024


def _write_sharing_blocks(path: Path, lines: list[str], old: Path) -> None:
    """Write ``lines`` to the new file ``path`` and fsync it.

    A field update changes a few rows near the end of a file of many megabytes.
    Blocks that equal the same block of ``old`` are copied with
    ``copy_file_range``, which ZFS, Btrfs and XFS can do by reference instead of
    writing the data again. ``old`` must not change meanwhile (hold the lock).
    """
    with open(path, "wb") as out, _open_or_none(old) as source:
        offset = 0

        def put(block: bytes) -> None:
            nonlocal offset
            if source is None or not _copy_equal_block(source, out, block, offset):
                out.write(block)
            offset += len(block)

        pending = bytearray()
        for line in lines:
            pending += line.encode("utf-8", errors="surrogateescape")
            while len(pending) >= _SHARE_BLOCK:
                put(bytes(pending[:_SHARE_BLOCK]))
                del pending[:_SHARE_BLOCK]
        out.write(pending)
        out.flush()
        os.fsync(out.fileno())


@contextmanager
def _open_or_none(path: Path) -> Iterator[BinaryIO | None]:
    """``path`` for reading; None if it is missing or blocks cannot be shared."""
    if not hasattr(os, "copy_file_range") or not path.exists():
        yield None
        return
    with open(path, "rb") as f:
        yield f


def _copy_equal_block(source: BinaryIO, out: BinaryIO, block: bytes, offset: int) -> bool:
    """Copy ``block`` from ``source`` if it is there at ``offset``; else do nothing."""
    source.seek(offset)
    if source.read(len(block)) != block:
        return False
    out.flush()  # so the descriptor stands at ``offset``
    try:
        copied = os.copy_file_range(source.fileno(), out.fileno(), len(block), offset, offset)
    except OSError:  # not supported here
        copied = 0
    # After a short copy the whole block is written over it.
    out.seek(offset + len(block) if copied == len(block) else offset)
    return copied == len(block)


def _ensure_trailing_newline(path: Path) -> None:
    """If ``path`` exists and does not end with ``\\n``, append one and fsync.

    JSONL append and archive writes assume a row boundary. ``rewrite()`` and
    ``rotate()`` preserve malformed rows byte-for-byte, including an
    unterminated last row; without this, the next ``append()`` or archive
    write concatenates a valid record onto that tail and ``load_all()``
    skips the combined row.
    """
    if not path.exists():
        return
    with open(path, "r+b") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            return
        f.seek(-1, os.SEEK_END)
        if f.read(1) == b"\n":
            return
        f.write(b"\n")
        f.flush()
        os.fsync(f.fileno())


#: Row field this store writes next to a ``session_id`` it derived itself, so
#: that a reloaded row can be told apart from one whose id a caller assigned.
#: It is a *marker*, not part of the record model: ``_parse_row`` strips it
#: before constructing the record, so it never reaches ``_legacy_fields`` or
#: ``to_dict()`` (#2338).
_DERIVED_ID_FIELD = "session_id_derived"


def _parse_row(line: str, taken_ids: set[str]) -> SessionRecord:
    """Parse one stripped JSONL row the same way on every read path.

    A row without a ``session_id`` would otherwise get a random id from
    ``SessionRecord.__post_init__``, so a caller's loaded copy and the row
    ``rewrite()`` re-reads would never match and the row would be duplicated
    on every rewrite (#2325). Give such a row a **content-derived** id instead.

    The id is derived from the JSON fields on the row (an empty id or timestamp
    omitted), so reads agree across formatting/key-order differences and across
    package versions that add record fields (#2338). The id is then
    **persisted** on the first rewrite: from then on the row carries a real
    ``session_id``, so it matches by id no matter how its content later
    changes. That is what stops a stale outstanding copy from appending a
    duplicate when another writer has changed the same row in between.

    The invented "now" timestamp (when the row had none) is recorded so
    ``_row_json`` keeps it out of the file until a caller sets a real one.

    ``taken_ids`` holds the ids of the rows already read from the same file and
    is updated here. Identical id-less rows are distinct sessions, so a derived
    id (new or already persisted) that is taken gets a number (``noid-…-2``);
    sharing one id would let a subset ``rewrite()`` drop all but one of those
    rows as superseded duplicates.

    Raises the same exceptions as ``SessionRecord.from_dict(json.loads(line))``.
    """
    data = json.loads(line)
    session_id = data.get("session_id") if isinstance(data, dict) else None
    has_timestamp = isinstance(data, dict) and bool(data.get("timestamp"))
    # Strip the store's own marker before the record is built: it is not a
    # record field, and leaving it in would park it in ``_legacy_fields`` and
    # re-emit it from ``to_dict()``.
    id_is_derived = bool(isinstance(data, dict) and data.pop(_DERIVED_ID_FIELD, False))
    record = SessionRecord.from_dict(data)
    if isinstance(data, dict) and not has_timestamp:
        # The "now" timestamp was invented at parse time. Never write it back as
        # if it were recorded data — whatever the row's id shape, and whether or
        # not the derived id has since been persisted (#2338).
        record._store_invented["timestamp"] = record.timestamp
    if id_is_derived and session_id:
        # A persisted id this store derived. Unambiguous: only ``_row_json``
        # writes the marker, so no caller-assigned id can be mistaken for one.
        # Remember it so a later caller-assigned id is treated as a rename of
        # this row rather than a second, duplicate row (#2338).
        record._store_invented[_DERIVED_ID_FIELD] = True
    if isinstance(data, dict) and not session_id:
        record.session_id = _derived_id(data)
        record._store_invented[_DERIVED_ID_FIELD] = True
    if record._store_invented.get(_DERIVED_ID_FIELD):
        base, copy = record.session_id, 1
        while record.session_id in taken_ids:
            copy += 1
            record.session_id = f"{base}-{copy}"
        record._store_invented["session_id"] = record.session_id
    taken_ids.add(record.session_id)
    _remember_stored(record, line)
    return record


def _remember_stored(record: SessionRecord, line: str) -> None:
    """Keep the row this record object last matched, for ``rewrite()``.

    A plain attribute rather than a dataclass field, so ``asdict()`` never
    serializes it.
    """
    setattr(record, "_store_base", line.strip())


def _derived_id(data: dict) -> str:
    """The id for an id-less row, from its fields (see ``_parse_row``)."""
    content = {k: v for k, v in data.items() if v or k not in ("session_id", "timestamp")}
    return f"noid-{_line_digest(json.dumps(content, sort_keys=True))[:12]}"


def _row_key(line: str) -> tuple[str, str] | None:
    """Identify a stored row across updates: its session ID and timestamp.

    An id-less row and the same row after its derived id was saved share a key.
    So do identical id-less rows: the number that tells them apart depends on the
    other rows in the file, and they are always archived together. ``None`` for a
    row without a timestamp, which ``rotate()`` never archives.
    """
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("timestamp"), str):
        return None
    if not data["timestamp"]:
        return None
    id_is_derived = data.pop(_DERIVED_ID_FIELD, False)
    session_id = data.get("session_id")
    if not session_id:
        session_id = _derived_id(data)
    elif id_is_derived:
        session_id = "-".join(str(session_id).split("-")[:2])  # noid-<digest>[-<number>]
    return str(session_id), data["timestamp"]


def _changed_since_load(record: SessionRecord) -> bool:
    """Whether the caller changed ``record`` since the store last read or wrote it."""
    loaded = _parse_row(getattr(record, "_store_base"), set())
    derived_id = record._store_invented.get("session_id")
    if derived_id and loaded._store_invented.get("session_id"):
        # Parsed alone, a numbered copy of an id-less row loses its number.
        loaded.session_id = loaded._store_invented["session_id"] = derived_id
    return _row_json(record) != _row_json(loaded)


def _rewrite_row(record: SessionRecord, disk: SessionRecord, disk_line: str) -> str:
    """The row to write when ``record`` replaces the on-disk row ``disk``.

    If the row changed since ``record`` was loaded, only the fields the caller
    changed are applied to it, so a stale copy cannot undo another writer's
    update. A record the store never saw replaces the row as a whole.
    """
    base: str | None = getattr(record, "_store_base", None)
    if base is None or base == disk_line:
        return _row_json(record)
    loaded = json.loads(_row_json(_parse_row(base, set())))
    ours = json.loads(_row_json(record))
    merged = json.loads(_row_json(disk))
    _apply_changes(merged, loaded, ours)
    return json.dumps(merged, default=str)


def _apply_changes(merged: dict, loaded: dict, ours: dict) -> None:
    """Apply to ``merged`` the keys that differ between ``loaded`` and ``ours``.

    Dicts present on all three sides are merged key by key, so a caller that
    sets ``grades["harm"]`` does not drop a ``grades["alignment"]`` another
    writer added in the meantime.
    """
    for key in loaded.keys() | ours.keys():
        if key not in ours:
            merged.pop(key, None)
        elif key not in loaded or ours[key] != loaded[key]:
            if all(isinstance(side.get(key), dict) for side in (merged, loaded, ours)):
                _apply_changes(merged[key], loaded[key], ours[key])
            else:
                merged[key] = ours[key]


def _line_digest(line: str) -> str:
    """Digest of one stored row, used to recognise a row across rewrites."""
    return hashlib.sha256(line.encode("utf-8", "surrogateescape")).hexdigest()


# A row may skip parsing in ``rewrite()`` only if its *first* key is a non-empty
# string ``session_id`` (how the store itself writes rows). Anything else, such
# as a nested ``session_id``, a falsy non-string id, or a different key order,
# takes the parse path so an id-less row still gets its derived id persisted.
# So does any row with a backslash or a second ``"session_id"`` literal: the last
# duplicate key wins in ``json.loads``, so a later ``null``/``""``/escaped
# (``"tar\\u0067et"``) value changes the row's real id behind the first key.
_FAST_ROW_ID_RE = re.compile(r'\s*\{\s*"session_id"\s*:\s*"[^"\\]+"')


def _row_json(record: SessionRecord) -> str:
    """Serialize a record for the store, omitting a store-invented timestamp.

    The derived ``session_id`` is *kept*, together with a
    ``session_id_derived`` marker: persisting both gives an id-less legacy row a
    stable identity so later rewrites match it by id, while the marker lets a
    later read tell a store-derived id apart from one a caller assigned (#2338).
    """
    if not record._store_invented:
        return record.to_json()
    d = record.to_dict()
    invented_ts = record._store_invented.get("timestamp")
    if invented_ts is not None and d.get("timestamp") == invented_ts:
        d.pop("timestamp", None)
    # The marker describes *this* id. Once a caller renames the row the id is
    # theirs, so the marker must not follow it onto disk.
    if record._store_invented.get(_DERIVED_ID_FIELD) and (
        d.get("session_id") == record._store_invented.get("session_id")
    ):
        d[_DERIVED_ID_FIELD] = True
    else:
        d.pop(_DERIVED_ID_FIELD, None)
    return json.dumps(d, default=str)


def _default_sessions_dir() -> Path:
    """Return the default sessions directory (XDG-compliant).

    Checks ``GPTME_SESSIONS_DIR`` env var first, then falls back to
    ``~/.local/share/gptme-sessions/``.
    """
    env_dir = os.environ.get("GPTME_SESSIONS_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "share" / "gptme-sessions"


class SessionStore:
    """Append-only JSONL store for session records.

    Args:
        sessions_dir: Directory containing the sessions file.
            Defaults to ``~/.local/share/gptme-sessions/`` (or ``GPTME_SESSIONS_DIR``).
        sessions_file: Name of the JSONL file within sessions_dir.
    """

    def __init__(
        self,
        sessions_dir: Path | None = None,
        sessions_file: str = "session-records.jsonl",
    ):
        if sessions_dir is None:
            sessions_dir = _default_sessions_dir()
        self.sessions_dir = sessions_dir
        self.sessions_file = sessions_file
        self.path = sessions_dir / sessions_file
        self._lock_depth = 0

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Cross-process exclusive lock over store mutations.

        ``append()`` and ``rewrite()`` acquire this internally, so any two
        processes mutating the store are serialised.  Callers doing a
        read-modify-write cycle (``load_all()`` → mutate → ``rewrite()``)
        should additionally hold this around the *whole* cycle, or a
        concurrent writer can land between the load and the rewrite and have
        its field updates clobbered by the stale in-memory copy.

        Reentrant within a single ``SessionStore`` instance (flock treats
        separate fds in one process as independent owners, so a naive nested
        acquire would self-deadlock).  Not thread-safe — the store is designed
        for single-threaded CLI processes.

        The lock file is a permanent sentinel next to the store file — never
        delete it.  Deleting it would let a newly arriving process acquire
        LOCK_EX on a fresh inode while a blocked waiter holds LOCK_EX on the
        old inode, breaking mutual exclusion.
        """
        if self._lock_depth > 0:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return

        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with open(lock_path, "a", encoding="utf-8") as lock_file:
            if _fcntl is not None:
                _fcntl.flock(lock_file, _fcntl.LOCK_EX)
            self._lock_depth = 1
            try:
                yield
            finally:
                self._lock_depth = 0
                if _fcntl is not None:
                    _fcntl.flock(lock_file, _fcntl.LOCK_UN)

    def _repair_tail(self) -> bool:
        """Remove a corrupt partial JSON line from the end of the file.

        A process killed mid-write (OOM, timeout, SIGKILL) can leave a
        partial JSON record as the last line.  This method detects and
        truncates it so the next ``append()`` starts from a clean state.

        Callers must hold ``lock()`` — a concurrent writer between the read
        and the ftruncate would make the truncation destructive.

        Returns True if a partial line was detected and removed.
        """
        if not self.path.exists():
            return False

        content = self.path.read_bytes()
        if not content:
            return False

        # File ends with a newline — clean termination, no partial line
        if content.endswith(b"\n"):
            return False

        # Find the last complete line boundary
        last_newline = content.rfind(b"\n")

        if last_newline == -1:
            # Single line, no newline at all.  If it is valid JSON the file
            # was never corrupted; just missing a trailing newline.
            # If not valid, the damage is unrecoverable — leave it alone
            # rather than silently deleting data.
            try:
                json.loads(content.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("Corrupt single-line file %s — not truncating", self.path)
            return False

        partial = content[last_newline + 1 :]
        try:
            json.loads(partial.decode("utf-8"))
            return False  # valid JSON even without trailing newline
        except UnicodeDecodeError:
            # Undecodable bytes in the tail — a torn multibyte sequence from a
            # concurrent write.  Preserve it byte-for-byte; _ensure_trailing_newline
            # (called after _repair_tail in append()) will add the row boundary.
            return False
        except json.JSONDecodeError:
            pass

        # Truncate to the last valid line (including its newline).
        # Only reached for a decodable-but-invalid-JSON partial — a process
        # killed mid-write leaving a garbled record fragment.
        # Use ftruncate (f.truncate) rather than write_bytes so that a process
        # kill between the zero-truncate and the rewrite cannot destroy all
        # prior records.  ftruncate is a single syscall that only shortens the
        # file; it never zeros it first.
        keep_bytes = last_newline + 1
        with open(self.path, "r+b") as f:
            f.truncate(keep_bytes)
            f.flush()
            os.fsync(f.fileno())
        logger.warning(
            "Repaired corrupt tail in %s: removed %d bytes",
            self.path,
            len(content) - keep_bytes,
        )
        return True

    def grade_history(self) -> GradeHistory:
        """The append-only grade history that sits beside the records file."""
        return GradeHistory(self.sessions_dir)

    def behavior_history(self) -> BehaviorHistory:
        """The per-session behavior counters that sit beside the records file."""
        return BehaviorHistory(self.sessions_dir)

    def _flush_grade_events(self, records: list[SessionRecord]) -> None:
        """Move queued grades from ``records`` into the grade history."""
        events = [event for record in records for event in record._grade_events]
        if not events:
            return
        try:
            self.grade_history().append(events)
        except OSError as exc:
            # The record is already stored; a failed history write must not
            # make the caller retry it. The value then reads as ``unknown``.
            logger.warning("grade history not written (%d row(s) lost): %s", len(events), exc)
        for record in records:
            record._grade_events.clear()

    def append(self, record: SessionRecord) -> Path:
        """Append and durably acknowledge one record after file and namespace sync."""
        with self.lock():
            self._repair_tail()
            _ensure_trailing_newline(self.path)
            created = not self.path.exists()
            with open(self.path, "a", encoding="utf-8") as f:
                # ``_row_json`` keeps a store-invented "now" timestamp out of
                # the file, so re-appending a loaded id-less row (e.g. a
                # migration between stores) does not fabricate a creation time.
                row = _row_json(record)
                f.write(row + "\n")
                f.flush()
                os.fsync(f.fileno())
            if created:
                _fsync_directory(self.sessions_dir)
            _remember_stored(record, row)
            setattr(record, "_store_path", self.path)
            self._flush_grade_events([record])
        return self.path

    def archive_paths(self, since: datetime | None = None) -> list[Path]:
        """Rotated archive files for this store, oldest name first.

        Named ``<stem>-archive-*.jsonl`` next to the active file (e.g.
        ``session-records-archive-2026-07.jsonl``).  Archives are append-only:
        ``rotate()`` writes to them and nothing ever rewrites them, which is
        the whole point — the active file stays small enough that a
        read-modify-write cycle is cheap.

        ``since`` leaves out the monthly archives that can only hold older
        records. ``rotate()`` files a record under the month of its own
        timestamp, in that timestamp's UTC offset, hence the day of slack.
        A file whose name is not a month is always included.
        """
        stem = f"{self._archive_stem()}-archive-"
        paths = sorted(self.sessions_dir.glob(f"{stem}*.jsonl"))
        if since is None:
            return paths
        first = (since - timedelta(days=1)).strftime("%Y-%m")
        months = {p: p.stem.removeprefix(stem) for p in paths}
        return [p for p in paths if not _MONTH_RE.fullmatch(months[p]) or months[p] >= first]

    def _archive_stem(self) -> str:
        """Name prefix shared by ``rotate()`` writes and ``archive_paths()`` reads."""
        name = self.path.name
        return name[: -len(".jsonl")] if name.endswith(".jsonl") else self.path.stem

    def _iter_path(self, path: Path) -> Iterator[SessionRecord]:
        """Yield the records of one JSONL file, skipping malformed lines."""
        if not path.exists():
            return
        taken_ids: set[str] = set()
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        # Undecodable bytes (e.g. a torn multibyte tail) arrive as
                        # lone surrogates; treat the row as malformed rather than
                        # let them crash a later print/encode.
                        line.encode("utf-8")
                        record = _parse_row(line, taken_ids)
                    except (json.JSONDecodeError, UnicodeEncodeError, TypeError, AttributeError):
                        continue
                    setattr(record, "_store_path", path)
                    yield record

    def load_all(self, include_archives: bool = False) -> list[SessionRecord]:
        """Load session records from the JSONL store.

        Defaults to the **active file only**.  That default is load-bearing:
        every mutation path is ``load_all()`` → mutate → ``rewrite()``, and
        ``rewrite()`` has upsert semantics, so pulling archived records into
        that list would re-inject the entire history back into the active file
        on the next field update — exactly the write amplification rotation
        exists to remove.

        Pass ``include_archives=True`` for read-only history consumers
        (analytics, blame, LOO). Archived records come first, so the result
        stays roughly chronological.
        """
        return list(self.iter_all(include_archives))

    def iter_all(
        self, include_archives: bool = False, since: datetime | None = None
    ) -> Iterator[SessionRecord]:
        """Like :meth:`load_all`, but yield records one at a time.

        For read-only consumers that only need a few fields of each record.
        A loaded record keeps its stored row for ``rewrite()``, so the full
        history held as a list costs well over a gigabyte on a host with
        ~100k records; streaming keeps one record in memory at a time.

        ``since`` skips archives that are entirely older (see
        :meth:`archive_paths`). It does not filter the records themselves.
        """
        paths = [*self.archive_paths(since), self.path] if include_archives else [self.path]
        for path in paths:
            yield from self._iter_path(path)

    def rewrite(self, records: list[SessionRecord]) -> Path:
        """Atomically rewrite the JSONL store with updated records.

        **Additive (upsert) semantics**: ``records`` is treated as an upsert
        set, *not* a full replacement.  Any record present in the on-disk file
        but absent from ``records`` is silently preserved in place (re-read
        from disk).  There is no way to delete a record via
        this method; to remove records, edit the JSONL file directly.

        Holds the store lock across the re-read → write → replace cycle, so
        concurrent ``append()``/``rewrite()`` calls are serialised: an append
        either lands before the re-read (and is preserved) or blocks until
        the replace completes (and lands in the new file).  The re-read also:
        - Preserves malformed JSONL lines rather than silently dropping them.
        - Picks up records appended between the caller's ``load_all()`` and
          this call.  Callers that *mutate* loaded records should hold
          ``lock()`` around their whole load → mutate → rewrite cycle to
          avoid clobbering a concurrent writer's field updates with a stale
          in-memory copy.

        The temp file name is unique per call (pid + random suffix) and
        fsynced before the atomic replace: a fixed shared temp name would let
        two concurrent rewriters interleave writes on the same inode and
        install a torn file (the mechanism behind truncated mid-file records
        observed 2026-07-14).  Per-call uniqueness also covers the
        unsupported-but-possible case of two threads sharing one store
        instance, where the reentrancy counter races and both could
        otherwise write the same temp.

        ``records`` takes precedence for any session_id present in both, field
        by field: if the row changed on disk after a record was loaded (or
        appended) by this class, only the fields the caller changed since then
        are written over it.

        **File order is preserved.** An updated record is written at the
        position of the next on-disk occurrence of its session_id. Excess
        on-disk occurrences of an upserted id are superseded; excess input
        records are appended after existing rows, in the given order.
        Writing the upsert set first would move every freshly updated row
        (judge grades, harm categories) to the head of the file, so readers
        that scan the tail for the most recent sessions would see stale
        rows instead.

        **Rows archived since they were loaded stay archived.** Without this, a
        ``rotate()`` between a caller's ``load_all()`` and this call would be
        undone. Changes the caller made to such a row are not saved; a warning
        says how many.
        """
        with self.lock():
            records = self._without_archived(records)
            # A row parsed from an id-less row carries a content-derived
            # ``noid-…`` id that ``_row_json`` persists on write, so it matches
            # by id like any other row from the first rewrite onwards (#2338).
            by_id: dict[str, deque[int]] = {}
            for index, record in enumerate(records):
                by_id.setdefault(record.session_id, deque()).append(index)
                # A caller that assigns a real id to a loaded id-less row is
                # renaming it. Index the derived id too, so the on-disk row is
                # replaced in place instead of being kept *and* duplicated by
                # the appended record (#2338).
                invented_id = record._store_invented.get("session_id")
                if invented_id and invented_id != record.session_id:
                    by_id.setdefault(invented_id, deque()).append(index)
            emitted_indices: set[int] = set()
            out_lines: list[str] = []
            taken_ids: set[str] = set()
            # Fast path for small upserts (e.g. single-record grade updates):
            # untouched rows that cannot match any target session_id and are
            # not id-less pass through verbatim without JSON decode/encode.
            # This is not JSON validation: the fallback below also preserves
            # malformed/undecodable rows verbatim rather than dropping them.
            fast_target_ids: tuple[str, ...] = ()
            if 0 < len(by_id) <= 64 and all(
                isinstance(tid, str)
                and tid
                and tid.isascii()
                and '"' not in tid
                and "\\" not in tid
                and not tid.startswith("noid-")
                for tid in by_id
            ):
                fast_target_ids = tuple(by_id)

            if self.path.exists():
                with open(
                    self.path,
                    encoding="utf-8",
                    errors="surrogateescape",
                    newline="",
                ) as f:
                    for raw in f:
                        if (
                            fast_target_ids
                            and _FAST_ROW_ID_RE.match(raw)
                            and "\\" not in raw
                            and raw.count('"session_id"') == 1
                            and '"noid-' not in raw
                            and not any(tid in raw for tid in fast_target_ids)
                        ):
                            if not raw.strip():
                                continue
                            out_lines.append(raw if raw.endswith("\n") else raw + "\n")
                            continue
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            line.encode("utf-8")  # lone surrogates = undecodable bytes
                            rec = _parse_row(line, taken_ids)
                        except (
                            json.JSONDecodeError,
                            UnicodeEncodeError,
                            TypeError,
                            AttributeError,
                        ):
                            # Keep the original bytes, including whitespace and
                            # line ending, rather than the stripped parse input.
                            out_lines.append(raw if raw.endswith("\n") else raw + "\n")
                            continue
                        replacements = by_id.get(rec.session_id)
                        if replacements is None:
                            out_lines.append(_row_json(rec) + "\n")
                        elif replacements:
                            index = replacements.popleft()
                            if index in emitted_indices:
                                # The same record is indexed under its current
                                # and its derived id; emit it only once.
                                continue
                            emitted_indices.add(index)
                            out_lines.append(_rewrite_row(records[index], rec, line) + "\n")
                        # Excess on-disk copies of an upserted id are superseded.

            for index, record in enumerate(records):
                if index not in emitted_indices:
                    out_lines.append(_row_json(record) + "\n")

            tmp_path = self.path.with_name(
                f"{self.path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            )
            try:
                _write_sharing_blocks(tmp_path, out_lines, self.path)
                _ensure_trailing_newline(tmp_path)
                tmp_path.replace(self.path)
                _fsync_directory(self.sessions_dir)
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink()
                    _fsync_directory(self.sessions_dir)
                raise
            # A rename has now landed, so retire its alias: the old derived id is
            # free again and a later row that derives it is a different session.
            for record in records:
                # The caller's view, not the merged row: fields it still has
                # not changed must keep losing to the file.
                _remember_stored(record, _row_json(record))
                setattr(record, "_store_path", self.path)
                if record._store_invented.get("session_id") not in (None, record.session_id):
                    del record._store_invented["session_id"]
                    record._store_invented.pop(_DERIVED_ID_FIELD, None)
            self._flush_grade_events(records)
        return self.path

    def _without_archived(self, records: list[SessionRecord]) -> list[SessionRecord]:
        """Drop records that ``rotate()`` moved out of the active file since they were loaded.

        Callers must hold ``lock()``. Archives are only read when a loaded row is
        missing from the active file, and then only the months it could be in.
        """
        loaded: dict[int, tuple[str, str]] = {}
        for index, record in enumerate(records):
            base: str | None = getattr(record, "_store_base", None)
            if base is not None and getattr(record, "_store_path", None) == self.path:
                key = _row_key(base)
                if key is not None:
                    loaded[index] = key
        if not loaded or not self.archive_paths():
            return records

        missing = set(loaded.values()) - self._row_keys(self.path)
        archived: set[tuple[str, str]] = set()
        # Any cutoff after the timestamp yields its month; the real one is unknown.
        far_future = datetime.max.replace(tzinfo=timezone.utc)
        months = {
            self._archive_month(json.dumps({"timestamp": timestamp}), far_future)
            for _, timestamp in missing
        }
        for month in months - {None}:
            path = self.sessions_dir / f"{self._archive_stem()}-archive-{month}.jsonl"
            archived |= missing & self._row_keys(path)
        if not archived:
            return records

        gone = {index for index, key in loaded.items() if key in archived}
        unsaved = sum(_changed_since_load(records[index]) for index in gone)
        if unsaved:
            logger.warning(
                "%d changed record(s) were archived before they could be saved; "
                "their changes were not written",
                unsaved,
            )
        return [record for index, record in enumerate(records) if index not in gone]

    @staticmethod
    def _row_keys(path: Path) -> set[tuple[str, str]]:
        """The ``_row_key`` of every readable row in one JSONL file."""
        if not path.exists():
            return set()
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            keys = {_row_key(line.strip()) for line in f}
        return {key for key in keys if key is not None}

    def rotate(self, keep_days: int = 30, now: datetime | None = None) -> dict[str, int]:
        """Move records older than ``keep_days`` out of the active file.

        Why this exists: every per-session field update (grade write-back,
        ``stamp_attempt_kind``, alignment, bandit stamp) is a full
        ``rewrite()`` of the active file.  With an unbounded ledger that is a
        multi-megabyte read **and** write per update, several times per
        session — measured at 90-150 GB/day of logical writes against a
        ledger that only grows ~2 KB per session.  Rotation caps the cost of
        a rewrite at ``keep_days`` worth of records.

        **Move, never delete.**  Archives are appended and fsynced *before*
        the active file is replaced, so a crash at any point leaves records
        duplicated (recoverable) rather than lost. Re-running is safe: exact
        JSONL lines already present in the target archive are not appended
        twice. Distinct rows are preserved even when they share a
        ``session_id``.

        Records with a missing or unparseable ``timestamp`` are **kept
        active** — guessing an age for them risks archiving something a
        mutation path still needs.  Malformed JSONL lines are likewise
        preserved in place.

        Returns counts: ``archived``, ``kept``, ``skipped_duplicate``.
        """
        if keep_days < 0:
            raise ValueError("keep_days must be >= 0")
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=keep_days)

        with self.lock():
            if not self.path.exists():
                return {"archived": 0, "kept": 0, "skipped_duplicate": 0}

            keep_lines: list[str] = []
            by_month: dict[str, list[str]] = {}
            with open(
                self.path,
                encoding="utf-8",
                errors="surrogateescape",
                newline="",
            ) as f:
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        line.encode("utf-8")  # lone surrogates = undecodable bytes
                    except UnicodeEncodeError:
                        # Preserve corrupt rows byte-for-byte in the active file.
                        keep_lines.append(raw)
                        continue
                    month = self._archive_month(line, cutoff)
                    if month is None:
                        keep_lines.append(raw)
                        continue
                    by_month.setdefault(month, []).append(line)

            if not by_month:
                return {"archived": 0, "kept": len(keep_lines), "skipped_duplicate": 0}

            archived = 0
            skipped = 0
            for month, entries in sorted(by_month.items()):
                archive_path = self.sessions_dir / f"{self._archive_stem()}-archive-{month}.jsonl"
                archive_created = not archive_path.exists()
                existing = self._archive_line_hashes(archive_path)
                # Append first, fsync, and only then drop from the active file.
                # Do not add this batch's hashes to ``existing``: duplicate
                # active rows are distinct historical records and must survive.
                _ensure_trailing_newline(archive_path)
                with open(archive_path, "a", encoding="utf-8", errors="surrogateescape") as af:
                    for raw in entries:
                        line_hash = hashlib.sha256(raw.encode(errors="surrogateescape")).digest()
                        if line_hash in existing:
                            skipped += 1
                            continue
                        af.write(raw + "\n")
                        archived += 1
                    af.flush()
                    os.fsync(af.fileno())
                if archive_created:
                    _fsync_directory(self.sessions_dir)

            tmp_path = self.path.with_name(
                f"{self.path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            )
            try:
                with open(
                    tmp_path,
                    "w",
                    encoding="utf-8",
                    errors="surrogateescape",
                    newline="",
                ) as f:
                    f.writelines(keep_lines)
                    f.flush()
                    os.fsync(f.fileno())
                _ensure_trailing_newline(tmp_path)
                tmp_path.replace(self.path)
                _fsync_directory(self.sessions_dir)
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink()
                    _fsync_directory(self.sessions_dir)
                raise

        logger.info(
            "rotated session store: archived=%d kept=%d skipped_duplicate=%d (keep_days=%d)",
            archived,
            len(keep_lines),
            skipped,
            keep_days,
        )
        return {"archived": archived, "kept": len(keep_lines), "skipped_duplicate": skipped}

    @staticmethod
    def _archive_month(raw: str, cutoff: datetime) -> str | None:
        """Return the ``YYYY-MM`` archive bucket for a raw line, or None to keep it.

        Keeps anything it cannot confidently age out: malformed JSON, a
        missing/unparseable timestamp, or a timestamp at-or-after the cutoff.
        """
        try:
            ts = json.loads(raw).get("timestamp")
        except (json.JSONDecodeError, TypeError, AttributeError):
            return None
        if not isinstance(ts, str) or not ts:
            return None
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed >= cutoff:
            return None
        return parsed.strftime("%Y-%m")

    @staticmethod
    def _archive_line_hashes(archive_path: Path) -> set[bytes]:
        """Hashes of raw records already archived, for crash-safe idempotency.

        A ``session_id`` is not a unique row identity: stores can legitimately
        contain duplicate IDs, and an updated record can reuse an archived ID.
        Hashing the raw JSONL text skips only an exact copy left active after a
        crash between archive fsync and active-file replacement.
        """
        hashes: set[bytes] = set()
        if not archive_path.exists():
            return hashes
        with open(archive_path, encoding="utf-8", errors="surrogateescape") as f:
            for raw in f:
                raw = raw.strip()
                if raw:
                    hashes.add(hashlib.sha256(raw.encode(errors="surrogateescape")).digest())
        return hashes

    def stamp_attempt_kind(self, session_id: str, attempt_kind: str) -> bool:
        """Stamp the eval attempt classification onto an already-written record.

        The session runner can only classify the attempt *after* the record has
        been appended: the infra-failure guards need the final exit code, token
        count and ``failure_reason``, all of which post_session() itself
        produces.  So the classification is a second pass over the store rather
        than a field set at record-creation time.

        Writing it once here is the point — every read-side consumer would
        otherwise re-derive infra-ness from duration/token heuristics, and each
        new consumer is another chance to forget and silently report
        contaminated numbers.

        Returns ``True`` when a record was stamped, ``False`` when no record
        with ``session_id`` exists (the runner may be recording a session whose
        post_session() call failed).  Raises ``ValueError`` on an unknown kind:
        a typo would persist as an unread value forever.
        """
        if attempt_kind not in ATTEMPT_KINDS:
            raise ValueError(
                f"unknown attempt_kind {attempt_kind!r}; expected one of {sorted(ATTEMPT_KINDS)}"
            )
        if not session_id:
            raise ValueError("session_id is required to stamp attempt_kind")

        with self.lock():
            records = self.load_all()
            targets = [r for r in records if r.session_id == session_id]
            if not targets:
                return False
            # Historical four-hex IDs can name different runs. Keep readable
            # history intact instead of broadcasting a mutation across them.
            legacy_label = len(session_id) == 4 and all(
                char in "0123456789abcdef" for char in session_id.lower()
            )
            if legacy_label and len({r.timestamp for r in targets}) > 1:
                raise ValueError(f"ambiguous legacy session_id {session_id!r}")
            for target in targets:
                target.attempt_kind = attempt_kind
            # Rewrite the full list so all duplicate rows for this session_id
            # are stamped, not just the most recent one.
            self.rewrite(records)
        return True

    def query(
        self,
        model: str | None = None,
        run_type: str | None = None,
        category: str | None = None,
        harness: str | None = None,
        outcome: str | None = None,
        since_days: float | None = None,
        project: str | None = None,
        include_archives: bool = True,
    ) -> list[SessionRecord]:
        """Filter session records by criteria.

        Queries are read-only history consumers, so they include archives by
        default. Mutation paths must pass ``include_archives=False`` to keep
        archived records out of active-file rewrites.
        """
        since = window_start(since_days)

        def matches(r: SessionRecord) -> bool:
            if model and r.model_normalized != model and r.model != model:
                return False
            if run_type and r.run_type != run_type:
                return False
            if category and r.category != category:
                return False
            if harness and r.harness != harness:
                return False
            if outcome and r.outcome != outcome:
                return False
            if project and not (r.project and project in r.project):
                return False
            if since_days is None:
                return True
            try:
                ts = datetime.fromisoformat(r.timestamp.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                return False
            return since is None or ts >= since.timestamp()

        # Filter while streaming: a one-day query must not hold the whole history.
        return [r for r in self.iter_all(include_archives, since) if matches(r)]

    def stats(
        self,
        records: list[SessionRecord] | None = None,
    ) -> dict:
        """Compute summary statistics from session records."""
        if records is None:
            records = self.load_all(include_archives=True)
        if not records:
            return {"total": 0}

        total = len(records)
        productive = sum(1 for r in records if r.outcome == "productive")
        noop = sum(1 for r in records if r.outcome == "noop")
        violated_policy = sum(1 for r in records if r.outcome == "violated_policy")

        # Model breakdown (uses normalized names for grouping)
        model_stats: dict[str, dict[str, int]] = {}
        for r in records:
            m = r.model_normalized or "null"
            if m not in model_stats:
                model_stats[m] = {"total": 0, "productive": 0}
            model_stats[m]["total"] += 1
            if r.outcome == "productive":
                model_stats[m]["productive"] += 1

        # Run-type breakdown
        run_type_stats: dict[str, dict[str, int]] = {}
        for r in records:
            rt = r.run_type or "null"
            if rt not in run_type_stats:
                run_type_stats[rt] = {"total": 0, "productive": 0}
            run_type_stats[rt]["total"] += 1
            if r.outcome == "productive":
                run_type_stats[rt]["productive"] += 1

        # Model × run-type cross-tab (normalized model for grouping)
        cross_tab: dict[str, dict[str, int]] = {}
        for r in records:
            key = f"{r.model_normalized or 'null'}×{r.run_type or 'null'}"
            if key not in cross_tab:
                cross_tab[key] = {"total": 0, "productive": 0}
            cross_tab[key]["total"] += 1
            if r.outcome == "productive":
                cross_tab[key]["productive"] += 1

        # Harness breakdown
        harness_stats: dict[str, dict[str, int]] = {}
        for r in records:
            h = r.harness or "null"
            if h not in harness_stats:
                harness_stats[h] = {"total": 0, "productive": 0}
            harness_stats[h]["total"] += 1
            if r.outcome == "productive":
                harness_stats[h]["productive"] += 1

        # Harness × model cross-tab (normalized model for grouping)
        harness_model_tab: dict[str, dict[str, int]] = {}
        for r in records:
            key = f"{r.harness or 'null'}×{r.model_normalized or 'null'}"
            if key not in harness_model_tab:
                harness_model_tab[key] = {"total": 0, "productive": 0}
            harness_model_tab[key]["total"] += 1
            if r.outcome == "productive":
                harness_model_tab[key]["productive"] += 1

        # Project breakdown
        project_stats: dict[str, dict[str, int]] = {}
        for r in records:
            proj = r.project
            if not proj:
                continue
            # Use last path component for display
            proj_short = proj.rstrip("/").rsplit("/", 1)[-1] if "/" in proj else proj
            if proj_short not in project_stats:
                project_stats[proj_short] = {"total": 0, "productive": 0}
            project_stats[proj_short]["total"] += 1
            if r.outcome == "productive":
                project_stats[proj_short]["productive"] += 1

        # Duration stats
        durations = [r.duration_seconds for r in records if r.duration_seconds > 0]
        duration_stats: dict[str, float | int] = {}
        if durations:
            duration_stats = {
                "count": len(durations),
                "avg": sum(durations) / len(durations),
                "min": min(durations),
                "max": max(durations),
                "total_hours": sum(durations) / 3600,
            }

        def _rate(s: dict[str, int]) -> dict:
            return {**s, "rate": s["productive"] / s["total"] if s["total"] > 0 else 0}

        result: dict = {
            "total": total,
            "productive": productive,
            "noop": noop,
            "violated_policy": violated_policy,
            "success_rate": productive / total if total > 0 else 0,
            "duration": duration_stats,
            "by_model": {m: _rate(s) for m, s in sorted(model_stats.items())},
            "by_run_type": {rt: _rate(s) for rt, s in sorted(run_type_stats.items())},
            "by_model_run_type": {k: _rate(s) for k, s in sorted(cross_tab.items())},
            "by_harness": {h: _rate(s) for h, s in sorted(harness_stats.items())},
            "by_harness_model": {k: _rate(s) for k, s in sorted(harness_model_tab.items())},
        }
        if project_stats:
            result["by_project"] = {p: _rate(s) for p, s in sorted(project_stats.items())}
        return result


def format_stats(stats: dict, out: TextIO = sys.stdout) -> None:
    """Pretty-print session statistics."""
    total = stats.get("total", 0)
    if total == 0:
        out.write("No session records found.\n")
        return

    rate = stats.get("success_rate", 0)
    violated = stats.get("violated_policy", 0)
    out.write(f"Sessions: {total} total, {stats['productive']} productive ")
    out.write(f"({rate:.0%} success rate)\n")
    if violated:
        out.write(f"  Policy violations: {violated} session(s)\n")

    dur = stats.get("duration", {})
    if dur:
        avg_min = dur["avg"] / 60
        total_hrs = dur["total_hours"]
        out.write(
            f"Duration: {dur['count']} with data, avg {avg_min:.0f}m, total {total_hrs:.1f}h\n"
        )
    out.write("\n")

    # Dynamically compute column width for model names
    model_width = 12
    if stats.get("by_model"):
        model_width = max(model_width, max(len(m) for m in stats["by_model"]))

    if stats.get("by_model"):
        out.write("By model:\n")
        for model, ms in stats["by_model"].items():
            out.write(
                f"  {model:<{model_width}}  "
                f"{ms['productive']:3d}/{ms['total']:3d}  ({ms['rate']:.0%})\n"
            )
        out.write("\n")

    if stats.get("by_run_type"):
        out.write("By run type:\n")
        for rt, rs in stats["by_run_type"].items():
            out.write(f"  {rt:12s}  {rs['productive']:3d}/{rs['total']:3d}  ({rs['rate']:.0%})\n")
        out.write("\n")

    if stats.get("by_harness"):
        out.write("By harness:\n")
        for harness, hs in stats["by_harness"].items():
            out.write(
                f"  {harness:12s}  {hs['productive']:3d}/{hs['total']:3d}  ({hs['rate']:.0%})\n"
            )
        out.write("\n")

    if stats.get("by_project"):
        out.write("By project:\n")
        proj_width = max(12, max(len(p) for p in stats["by_project"]))
        for proj, ps in stats["by_project"].items():
            out.write(
                f"  {proj:<{proj_width}}  "
                f"{ps['productive']:3d}/{ps['total']:3d}  ({ps['rate']:.0%})\n"
            )
        out.write("\n")

    # Only show cross-tabs when both dimensions have 2+ distinct values
    if stats.get("by_model_run_type"):
        models = {k.split("×")[0] for k in stats["by_model_run_type"]}
        run_types = {k.split("×")[1] for k in stats["by_model_run_type"]}
        if len(models) >= 2 and len(run_types) >= 2:
            cross_width = max(25, max(len(k) for k in stats["by_model_run_type"]))
            out.write("By model × run type:\n")
            for key, cs in stats["by_model_run_type"].items():
                out.write(
                    f"  {key:<{cross_width}}  "
                    f"{cs['productive']:3d}/{cs['total']:3d}  ({cs['rate']:.0%})\n"
                )
            out.write("\n")

    if stats.get("by_harness_model"):
        harnesses = {k.split("×")[0] for k in stats["by_harness_model"]}
        models_hm = {k.split("×")[1] for k in stats["by_harness_model"]}
        if len(harnesses) >= 2 and len(models_hm) >= 2:
            hm_width = max(30, max(len(k) for k in stats["by_harness_model"]))
            out.write("By harness × model:\n")
            for key, cs in stats["by_harness_model"].items():
                out.write(
                    f"  {key:<{hm_width}}  "
                    f"{cs['productive']:3d}/{cs['total']:3d}  ({cs['rate']:.0%})\n"
                )
            out.write("\n")


def compute_run_analytics(records: list[SessionRecord]) -> dict:
    """Compute run analytics: duration distribution, NOOP rate, trends."""
    if not records:
        return {"total": 0}

    total = len(records)

    # Duration distribution buckets
    buckets = {"<1m": 0, "1-5m": 0, "5-15m": 0, "15-30m": 0, "30m+": 0, "unknown": 0}
    for r in records:
        d = r.duration_seconds
        if d <= 0:
            buckets["unknown"] += 1
        elif d < 60:
            buckets["<1m"] += 1
        elif d < 300:
            buckets["1-5m"] += 1
        elif d < 900:
            buckets["5-15m"] += 1
        elif d < 1800:
            buckets["15-30m"] += 1
        else:
            buckets["30m+"] += 1

    # NOOP rate by run_type
    noop_by_type: dict[str, dict[str, int]] = {}
    for r in records:
        rt = r.run_type or "null"
        if rt not in noop_by_type:
            noop_by_type[rt] = {"total": 0, "noop": 0}
        noop_by_type[rt]["total"] += 1
        if r.outcome == "noop":
            noop_by_type[rt]["noop"] += 1

    # NOOP rate by work source: the dispatcher that started the session
    # (dispatch_cause.kind, e.g. a fanout tick, a monitoring slot, an event).
    noop_by_source: dict[str, dict[str, int]] = {}
    for r in records:
        cause = r.dispatch_cause or {}
        src = str(cause.get("kind") or "unknown")
        entry = noop_by_source.setdefault(src, {"total": 0, "noop": 0})
        entry["total"] += 1
        if r.outcome == "noop":
            entry["noop"] += 1
    # NOOP rate by launch binding: a session launched against a named work item
    # (dispatch_cause.bound_item, e.g. task:/msg:/explore:) versus one launched
    # with none. The bound/unbound split separates "the noop-producing lane
    # stopped launching" from "the gate improved the launched sessions".
    noop_by_bound: dict[str, dict[str, int]] = {}
    for r in records:
        cause = r.dispatch_cause or {}
        bound = "bound" if cause.get("bound_item") else "unbound"
        entry = noop_by_bound.setdefault(bound, {"total": 0, "noop": 0})
        entry["total"] += 1
        if r.outcome == "noop":
            entry["noop"] += 1
    noop_total = sum(1 for r in records if r.outcome == "noop")

    # Short run breakdown (<2min with duration data)
    short_runs: dict[str, int] = {}
    for r in records:
        if 0 < r.duration_seconds < 120:
            rt = r.run_type or "null"
            short_runs[rt] = short_runs.get(rt, 0) + 1

    # Daily run count
    daily_counts: dict[str, int] = {}
    for r in records:
        try:
            day = r.timestamp[:10]
            daily_counts[day] = daily_counts.get(day, 0) + 1
        except (ValueError, TypeError):
            continue

    # Model × outcome cross-tab (normalized model for grouping)
    model_outcome: dict[str, dict[str, int]] = {}
    for r in records:
        m = r.model_normalized or "null"
        if m not in model_outcome:
            model_outcome[m] = {"total": 0, "productive": 0, "noop": 0}
        model_outcome[m]["total"] += 1
        if r.outcome == "productive":
            model_outcome[m]["productive"] += 1
        elif r.outcome == "noop":
            model_outcome[m]["noop"] += 1

    return {
        "total": total,
        "duration_distribution": buckets,
        "noop_by_run_type": {
            rt: {
                **v,
                "rate": v["noop"] / v["total"] if v["total"] > 0 else 0,
            }
            for rt, v in sorted(noop_by_type.items())
        },
        "noop_share": noop_total / total,
        "noop_by_dispatch_source": {
            src: {
                **v,
                "rate": v["noop"] / v["total"] if v["total"] > 0 else 0,
            }
            for src, v in sorted(noop_by_source.items())
        },
        "noop_by_bound": {
            bound: {
                **v,
                "rate": v["noop"] / v["total"] if v["total"] > 0 else 0,
            }
            for bound, v in sorted(noop_by_bound.items())
        },
        "short_runs": short_runs,
        "daily_counts": dict(sorted(daily_counts.items())),
        "model_outcome": {
            m: {
                **v,
                "rate": v["productive"] / v["total"] if v["total"] > 0 else 0,
            }
            for m, v in sorted(model_outcome.items())
        },
    }


def format_run_analytics(analytics: dict, out: TextIO = sys.stdout) -> None:
    """Pretty-print run analytics."""
    total = analytics.get("total", 0)
    if total == 0:
        out.write("No session records found.\n")
        return

    out.write(f"Run Analytics ({total} sessions)\n")
    out.write("=" * 50 + "\n\n")

    # Duration distribution
    dist = analytics.get("duration_distribution", {})
    if dist:
        out.write("Duration distribution:\n")
        for bucket, count in dist.items():
            bar = "#" * min(count, 40)
            pct = count / total * 100
            out.write(f"  {bucket:>7s}  {count:3d}  ({pct:4.1f}%)  {bar}\n")
        out.write("\n")

    if "noop_share" in analytics:
        noops = sum(v["noop"] for v in analytics.get("noop_by_dispatch_source", {}).values())
        out.write(f"NOOP share: {noops}/{total} ({analytics['noop_share']:.0%})\n\n")

    cs = analytics.get("class_share")
    if cs:
        share = "n/a" if cs["share"] is None else f"{cs['share']:.0%}"
        out.write(
            f"Non-worthwhile share ({', '.join(cs['classes'])}): "
            f"{cs['non_worthwhile']}/{cs['classified']} ({share}), "
            f"coverage {cs['classified']}/{cs['total']} ({cs['coverage']:.0%})\n\n"
        )

    # NOOP rate by run type
    noop = analytics.get("noop_by_run_type", {})
    if noop:
        out.write("NOOP rate by run type:\n")
        for rt, v in noop.items():
            out.write(f"  {rt:15s}  {v['noop']:3d}/{v['total']:3d}  ({v['rate']:.0%})\n")
        out.write("\n")

    by_source = analytics.get("noop_by_dispatch_source", {})
    if by_source:
        out.write("NOOP rate by dispatch source:\n")
        for src, v in by_source.items():
            out.write(f"  {src:15s}  {v['noop']:3d}/{v['total']:3d}  ({v['rate']:.0%})\n")
        out.write("\n")

    by_bound = analytics.get("noop_by_bound", {})
    if by_bound:
        out.write("NOOP rate by launch binding:\n")
        for bound, v in by_bound.items():
            out.write(f"  {bound:15s}  {v['noop']:3d}/{v['total']:3d}  ({v['rate']:.0%})\n")
        out.write("\n")

    # Short runs
    short = analytics.get("short_runs", {})
    if short:
        out.write("Short runs (<2min) by type:\n")
        for rt, count in sorted(short.items(), key=lambda x: -x[1]):
            out.write(f"  {rt:15s}  {count:3d}\n")
        out.write("\n")

    # Daily counts
    daily = analytics.get("daily_counts", {})
    if daily:
        out.write("Daily run counts:\n")
        for day, count in daily.items():
            bar = "#" * min(count, 40)
            out.write(f"  {day}  {count:3d}  {bar}\n")
        out.write("\n")

    # Model × outcome
    model = analytics.get("model_outcome", {})
    if model:
        out.write("Model × outcome:\n")
        for m, v in model.items():
            out.write(
                f"  {m:12s}  {v['productive']:3d} productive, "
                f"{v['noop']:3d} noop  ({v['rate']:.0%} success)\n"
            )

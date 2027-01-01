"""SQLite/FTS5 index over normalized session transcripts.

The index is a cache. The trajectories stay the source of truth and every row
is derived from :func:`~gptme_sessions.transcript.read_transcript`. Not every
row can be rebuilt, though. ``gptme-sessions index`` reads only transcripts on
disk, so once ``prune`` has removed a transcript its rows live only here:
deleting the file loses them, even when a bundle still holds the bytes, and
after ``prune --receipt`` there may be no local copy at all. ``--rebuild`` and
a version change carry those rows across (see :mod:`.archived_rows`).

A turn is cited as ``<session_id>:<seq>``, where ``seq`` is the turn's position
in the normalized transcript. Trajectories are append-only in normal use, so a
citation keeps pointing at the same turn as the session grows.

Session text can contain anything an agent saw, so the database is created
0600 and is never placed inside a git work tree.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from . import archived_rows, continued_rows, index_stage, index_upgrade, lineage, stored_turns
from . import launch_index
from .archive import ArchiveError, empty_dirs, load_sealed
from .compressed import DecompressorUnavailable, other_form
from .github_refs import ACTION_RANK, extract_transcript_refs, parse_ref
from .index_stats import BuildStats
from .config import ConfigError, config_path, load_config
from .discovery import (
    discover_cc_sessions,
    discover_codex_sessions,
    discover_copilot_sessions,
    discover_gptme_extra_sessions,
    discover_gptme_sessions,
    discover_agy_sessions,
    discover_grok_sessions,
    discover_harness_sessions,
    discover_pi_sessions,
)
from .search import (
    SearchResult,
    Snippet,
    _extract_summary,
    _message_text,
    citable_session_id,
)
from .source_stat import (  # noqa: F401  (some are used through this module)
    _only_device_changed,
    _source_fingerprint,
    _source_identity,
    _stamp_token,
    source_fingerprint,
)
from .transcript import NormalizedMessage, SessionTranscript, read_transcript

logger = logging.getLogger(__name__)


class IndexRecord(Protocol):
    """Ledger fields copied onto an indexed session.

    Structural only: ``SessionRecord`` satisfies this, and the index must not
    import the ledger type (gptme/gptme-contrib#3328).
    """

    trajectory_path: str | None
    session_id: str
    category: str | None
    outcome: str
    duration_seconds: int
    token_count: int | None
    cost_usd: float | None
    deliverables: list[str]


# Bump whenever the schema, the text rendering or the transcript normalization
# changes what a stored turn looks like: an index built by another version is
# rebuilt instead of being mixed.
# 9: file mtime of timestamp-free Grok captures moved from started_at to recency_at.
# 10: record refs_error separately on files; rebuild recovers transcripts previously dropped on ref-extraction errors.
# 11: render nested tool-input strings verbatim instead of JSON-escaping them.
# 13: rows number SessionTranscript.turns, so a reply that showed nothing is not a turn.
# 14: parent, kind of run and host on sessions; Claude Code subagents and gptme evals are indexed.
# 15: messages that reached Claude Code mid-turn are turns.
# 16: Copilot messages have their text, so its prompts and replies are turns.
# 18: an image in a Claude Code tool result is named, not stored as base64 (17: #4174).
# 19: retain the archived prefix when a pruned UUID session continues.
# 20: refs of commands with a heredoc body, and no shell variable stored as a repo.
# 21: turn_meta side table keeps _ranked_turns off the full-text turn_rows pages.
# 22: launches table (direct launch ledgers) and parent_reason 'launch'.
INDEX_VERSION = 22
# Add an entry to index_upgrade.UPGRADES with every bump.
# Oldest version the read commands (search, read, sql, schema, refs) still serve
# while a rebuild is due or running. They select the columns that 14 added. 15
# and 16 renumbered turns, so a call scoped to ``sources``, whose caller compares ``seq``
# with the current transcript reader, still needs the current version.
# Raise this when a bump changes a column or table the readers select from.
MIN_READABLE_VERSION = 14
STAGE_SUFFIX = ".new"  # a rebuild is built here and swapped in when complete

INDEX_ENV = "GPTME_SESSIONS_INDEX"
COMMIT_EVERY = 100  # files per transaction
MAX_SNIPPETS = 3
SNIPPET_CHARS = 400
SQL_TIMEOUT_SECONDS = 20.0
SQL_MAX_VALUE_BYTES = 16 * 1024 * 1024

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sessions (
    key INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_name TEXT,
    project TEXT,
    model TEXT,
    started_at TEXT,
    last_activity TEXT,
    -- Date for recency filters: started_at, else the transcript's file mtime
    -- proxy (formats without message timestamps). Never shown as a start time.
    recency_at TEXT,
    path TEXT NOT NULL UNIQUE,
    turn_count INTEGER NOT NULL,
    record_id TEXT,
    category TEXT,
    outcome TEXT,
    duration_seconds INTEGER,
    token_count INTEGER,
    cost_usd REAL,
    deliverables TEXT,
    -- Set when the transcript left the disk but a verified sealed bundle holds
    -- it: the rows stay, so search and read keep working.
    archived_at TEXT,
    -- Immutable turns preceding the live file of a resumed, pruned session.
    archived_prefix INTEGER NOT NULL DEFAULT 0,
    -- Durable intent while prune is between its verified plan and unlink.
    prune_prefix INTEGER,
    -- Who started it, for a subagent or a fork; reason is 'subagent' or 'fork'.
    parent_session_id TEXT,
    parent_reason TEXT,
    -- work, eval, test or unknown; kind_source says how that is known.
    kind TEXT NOT NULL DEFAULT 'unknown',
    kind_source TEXT NOT NULL DEFAULT 'inferred',
    -- NULL when the transcript is not in one of this host's own log directories.
    host TEXT
);
CREATE INDEX sessions_by_id ON sessions(session_id);
CREATE INDEX sessions_by_record ON sessions(record_id);
CREATE INDEX sessions_by_recency ON sessions(recency_at);
CREATE INDEX sessions_by_parent ON sessions(parent_session_id);
CREATE TABLE files (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    error TEXT,
    file_id TEXT,
    refs_error TEXT
);
CREATE TABLE turn_rows (
    id INTEGER PRIMARY KEY,
    session_key INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    ts TEXT,
    role TEXT NOT NULL,
    tool_name TEXT,
    is_error INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL
);
CREATE UNIQUE INDEX turn_rows_by_seq ON turn_rows(session_key, seq);
CREATE VIEW turns AS
    SELECT t.id AS id, s.session_id AS session_id, t.seq AS seq, t.ts AS ts,
           t.role AS role, t.tool_name AS tool_name, t.is_error AS is_error,
           t.text AS text,
           (CASE WHEN (SELECT count(*) FROM sessions other
                       WHERE other.session_id = s.session_id) = 1
                 THEN s.session_id ELSE s.path END) || ':' || t.seq AS citation
    FROM turn_rows t JOIN sessions s ON s.key = t.session_key;
CREATE VIRTUAL TABLE turns_fts USING fts5(
    text, content='turn_rows', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER turn_rows_ai AFTER INSERT ON turn_rows BEGIN
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER turn_rows_ad AFTER DELETE ON turn_rows BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TABLE session_refs (
    session_key INTEGER NOT NULL,
    repo TEXT,
    number INTEGER,
    branch TEXT,
    head_repo TEXT,
    kind TEXT NOT NULL,
    action TEXT NOT NULL,
    ok INTEGER,
    seq INTEGER NOT NULL,
    ts TEXT
);
CREATE INDEX session_refs_by_ref ON session_refs(repo, number);
CREATE INDEX session_refs_by_branch ON session_refs(repo, branch);
CREATE INDEX session_refs_by_session ON session_refs(session_key);
"""

# What `schema` documents; the remaining objects are FTS and bookkeeping internals.
PUBLIC_TABLES = ("sessions", "turns", "turns_fts", "session_refs", "launches")


class SessionIndexError(Exception):
    """The index cannot be used as asked; the message says what to do."""


class IndexMissing(SessionIndexError):
    """No usable index exists yet."""


# ---------------------------------------------------------------------------
# Location and permissions
# ---------------------------------------------------------------------------


def default_index_path() -> Path:
    """Index location: ``$GPTME_SESSIONS_INDEX``, else the local data dir.

    Deliberately not the session-records directory: that one is often pointed
    (or symlinked) into an agent's git workspace, where transcripts must not go.
    """
    env = os.environ.get(INDEX_ENV)
    if env:
        return Path(env).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "gptme-sessions-index" / "index.db"


def _check_location(path: Path) -> None:
    resolved = path.resolve()
    for parent in resolved.parents:
        if (parent / ".git").exists():
            raise SessionIndexError(
                f"refusing to put the session index inside a git work tree ({parent}); "
                f"set {INDEX_ENV} to a local, unsynced path"
            )


def _create_private(path: Path) -> None:
    """Create (or tighten) the database file so only the owner can read it."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    # SQLite gives the -wal and -shm files the mode of the main database.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


@contextmanager
def _writer_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SessionIndexError("another index run is already in progress") from exc
        yield
    finally:
        os.close(fd)


def _remove_db(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm", ""):  # a stray one would corrupt the next file
        path.with_name(path.name + suffix).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------


def _stored_version(conn: sqlite3.Connection) -> int | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    except sqlite3.DatabaseError:
        return None
    if not row:
        return None
    try:
        return int(row[0])
    except (ValueError, TypeError):
        # A torn ``meta`` page can leave a garbled payload; treat it like a
        # missing version so the WAL retry in ``_probe_index`` gets its turn.
        return None


def _read_index_identity(uri: str) -> tuple[int | None, set[str]]:
    with closing(sqlite3.connect(uri, uri=True)) as probe:
        version = _stored_version(probe)
        tables = {
            row[0] for row in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    return version, tables


def _has_live_wal(path: Path) -> bool:
    """True if *path* is a WAL-mode database with a non-empty ``-wal`` next to it."""
    wal = path.with_name(path.name + "-wal")
    if not path.is_file():
        return False  # a directory or device is never ours; let the caller refuse it
    with path.open("rb") as fh:
        header = fh.read(20)
    # Header byte 19 is the read format version; 2 means WAL.
    if not (header.startswith(b"SQLite format 3\0") and header[19:20] == b"\x02"):
        return False
    return wal.exists() and wal.stat().st_size > 0


def _probe_index(path: Path) -> tuple[int | None, set[str]]:
    """``(version, tables)`` of an existing file, without modifying anything beside it.

    ``immutable=1`` keeps SQLite from creating or touching sidecars of a file
    that may not be ours, but it ignores the WAL. A run killed during a checkpoint
    leaves a main file that is only consistent together with its WAL, so when the
    immutable read fails on a WAL-mode database with a live WAL, retry on
    hard links in a scratch directory. SQLite then builds its ``-shm`` there
    and the original files are never opened.
    """
    resolved = path.resolve()
    try:
        version, tables = _read_index_identity(f"{resolved.as_uri()}?mode=ro&immutable=1")
    except sqlite3.DatabaseError:
        if not _has_live_wal(path):
            raise
    else:
        # A torn page under ``meta`` makes ``_stored_version`` report None instead
        # of raising, so an unreadable version also sends us to the WAL.
        if version is not None or not _has_live_wal(path):
            return version, tables
    with tempfile.TemporaryDirectory(dir=resolved.parent, prefix=_probe_prefix(path)) as scratch:
        (Path(scratch) / _PROBE_MARKER).touch()
        copy = Path(scratch) / path.name
        for suffix in ("", "-wal"):
            src = resolved.with_name(resolved.name + suffix)
            dst = copy.with_name(copy.name + suffix)
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
        return _read_index_identity(f"{copy.as_uri()}?mode=ro")


def _probe_prefix(path: Path) -> str:
    return f".{path.name}.probe-"


# Written first into every scratch directory. The sweep deletes only directories
# that carry it, so a user's own ``.index.db.probe-backup`` copy is never mistaken
# for one of ours on the strength of its name and contents alone.
_PROBE_MARKER = ".gptme-sessions-probe"


def _sweep_stale_probes(path: Path) -> None:
    """Remove scratch directories left by a probe that was killed mid-run.

    They hold links to (or copies of) the index and its WAL, so they would keep
    cached transcript text on disk after the index itself is deleted. The caller
    holds the writer lock, so no live probe of ours can be among them.
    """
    prefix = _probe_prefix(path)
    ours = {path.name + suffix for suffix in ("", "-wal", "-shm")}
    # Literal prefix match: the index name may contain glob metacharacters. A
    # directory is only ours if it carries the probe marker and holds nothing but
    # the probe's own files. An empty one is a run killed before it wrote the
    # marker; removing it deletes no data.
    try:
        siblings = list(path.resolve().parent.iterdir())
    except OSError:
        return  # a write-only index directory can't be listed; the sweep is best-effort
    for stale in siblings:
        if not (stale.name.startswith(prefix) and stale.is_dir() and not stale.is_symlink()):
            continue
        try:
            children = list(stale.iterdir())
        except OSError:
            continue  # unreadable (e.g. a root-owned 0700 probe): best-effort sweep
        if not children:
            with suppress(OSError):
                stale.rmdir()
        elif any(child.name == _PROBE_MARKER for child in children) and all(
            child.is_file() and (child.name in ours or child.name == _PROBE_MARKER)
            for child in children
        ):
            shutil.rmtree(stale, ignore_errors=True)


def _open_writer(path: Path, rebuild: bool) -> sqlite3.Connection:
    return _open_writer_counting(path, rebuild)[0]


def _existing_version(path: Path) -> int | None:
    """Version of the index at *path*; refuses a file that is not a session index.

    Inspect read-only before chmod, WAL setup or deletion. Even --rebuild only
    discards a recognizable index, never an arbitrary file at a misconfigured
    path. An unrecognizable corrupt index must be moved aside by its owner,
    since we cannot distinguish it from unrelated data.
    """
    try:
        version, tables = _probe_index(path)
        recognized = (
            version is not None
            and {"meta", "sessions", "files", "turn_rows", "turns_fts"} <= tables
        )
    except OSError as exc:
        # Unreadable path, or no room for the probe's scratch copy: the file may
        # well be our index, so don't tell the user to discard it.
        raise SessionIndexError(
            f"could not inspect the existing session index at {path}: {exc}; "
            f"free disk space or fix its permissions, or set {INDEX_ENV} to a new path"
        ) from exc
    except (sqlite3.DatabaseError, ValueError, TypeError):
        recognized = False
    if not recognized:
        raise SessionIndexError(
            f"refusing to overwrite a file that is not a recognizable session index: {path}; "
            f"set {INDEX_ENV} to a new path or move this file aside yourself"
        )
    return version


def _open_writer_counting(
    path: Path, rebuild: bool, sealing: bool = False, empty_dirs: Sequence[Path] = ()
) -> tuple[sqlite3.Connection, int]:
    """Open the index for writing in place; caller holds the writer lock.

    Also returns how many sessions with no transcript were carried into a fresh index.
    A rebuild or version change discards the old index first; :func:`build_index`
    builds those beside it instead (:func:`.index_stage.open_build_writer`).
    """
    version = None
    _sweep_stale_probes(path)
    carry = path.with_name(path.name + archived_rows.CARRY_SUFFIX)
    if carry.exists() and not path.exists():
        carry.rename(path)  # an earlier run stopped between parking and rebuilding
    if path.exists():
        version = _existing_version(path)
        if rebuild or version != INDEX_VERSION:
            if not archived_rows.park(path, carry, sealing=sealing, empty_dirs=empty_dirs):
                # A carry left by an earlier run duplicates this index; importing
                # it into the fresh one would revive sessions dropped since.
                archived_rows.drop_stale_carry(path, carry)
                _remove_db(path)
            version = None
    return _connect_writer(path, version is None, carry)


def _connect_writer(
    path: Path, fresh: bool, carry: Path, *, stage: bool = False
) -> tuple[sqlite3.Connection, int]:
    _create_private(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-65536")
        if fresh:
            full_schema = _SCHEMA + "\n" + ";\n".join(index_upgrade.TURN_META_STATEMENTS) + ";\n"
            conn.executescript(f"BEGIN;{full_schema}COMMIT;")  # never half a schema on disk
            launch_index.ensure_table(conn)
            conn.execute("INSERT INTO meta VALUES ('version', ?)", (str(INDEX_VERSION),))
            conn.commit()
            # Keep the recognition schema in the main file, even if a later
            # indexing batch crashes before SQLite checkpoints its WAL.
            conn.execute("PRAGMA wal_checkpoint(FULL)")
        if stage:
            index_stage.write_once(conn)
        carried = archived_rows.carry_over(conn, carry) if carry.exists() else 0
        return conn, carried
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise SessionIndexError(f"could not initialize the session index at {path}: {exc}") from exc


def open_reader(path: Path | None = None, *, allow_older: bool = False) -> sqlite3.Connection:
    """Open the index read-only. Raises :class:`IndexMissing` if unusable.

    With ``allow_older`` an index built by a version back to
    :data:`MIN_READABLE_VERSION` is served too, so the read commands keep
    working until a rebuild replaces it (see :func:`stale_index_note`).
    """
    path = path or default_index_path()
    if not path.is_file():
        raise IndexMissing(f"no session index at {path}; run 'gptme-sessions index' first")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    version = _stored_version(conn)
    if version == INDEX_VERSION or (
        allow_older and version is not None and MIN_READABLE_VERSION <= version < INDEX_VERSION
    ):
        return conn
    conn.close()
    if version is None:
        raise IndexMissing(f"the session index at {path} is unreadable; run 'gptme-sessions index'")
    raise IndexMissing(
        f"the session index at {path} was built by version {version}, this is {INDEX_VERSION}; "
        "run 'gptme-sessions index' to rebuild it"
    )


def stale_index_note(path: Path | None = None) -> str | None:
    """A one-line note when the index is from an older version that is still served."""
    path = path or default_index_path()
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            version = _stored_version(conn)
    except (OSError, sqlite3.Error):
        return None
    if version is None or not MIN_READABLE_VERSION <= version < INDEX_VERSION:
        return None
    return (
        f"note: the session index is from version {version}, this is {INDEX_VERSION}; "
        "answering from it until 'gptme-sessions index' has rebuilt it; turn numbers may change then"
    )


def indexed_fingerprints(path: Path | None = None) -> dict[str, tuple[int, int]]:
    """``{source path: (size, metadata_token)}`` for successfully indexed sources.

    Compare with :func:`source_fingerprint` to tell which sources the index
    snapshot covers, which changed since the last build, and which are missing.
    Sources whose file identity changed (including atomic rewrites with the
    same size and timestamp) are omitted so callers schedule a rebuild without
    changing the public fingerprint tuple. Missing sources are omitted too, and
    those that still wait for a version upgrade (:func:`.index_upgrade.outdated`).
    Raises :class:`IndexMissing` if the index is unusable.
    """
    with closing(open_reader(path)) as conn:
        fingerprints = {}
        outdated = index_upgrade.outdated(conn)
        for source, size, mtime_ns, file_id in conn.execute(
            "SELECT path, size, mtime_ns, file_id FROM files WHERE error IS NULL"
        ):
            try:
                if source not in outdated and _source_identity(Path(source)) == file_id:
                    fingerprints[source] = (size, mtime_ns)
            except OSError:
                continue
        return fingerprints


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def render_turn(msg: NormalizedMessage) -> str:
    """The stored text of one turn: content, then tool arguments if any."""
    text = _message_text(msg)
    # Lone surrogates cannot be stored as UTF-8; NUL truncates text in SQL functions.
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "�")


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

_DISCOVERERS: dict[str, Callable[[date, date], list[Path]]] = {
    "gptme": lambda start, end: discover_gptme_sessions(start, end),
    "claude-code": lambda start, end: discover_cc_sessions(start, end),
    "claude-code-subagents": lambda start, end: lineage.discover_cc_subagents(start),
    "codex": lambda start, end: discover_codex_sessions(start, end),
    "copilot": lambda start, end: discover_copilot_sessions(start, end),
    "pi": lambda start, end: discover_pi_sessions(start, end),
    "agy": lambda start, end: discover_agy_sessions(start, end),
    "grok": lambda start, end: discover_grok_sessions(start, end),
    "gptme-extra": lambda start, end: discover_gptme_extra_sessions(start, end),
}


# ``--root`` harness names that differ from their ``_DISCOVERERS`` key.
_ROOT_DISCOVERER_KEYS = {"copilot-cli": "copilot"}


def discover_paths(
    days: int | None = None,
    roots: Mapping[str, Sequence[Path]] | None = None,
    *,
    include_evals: bool = False,
) -> list[Path]:
    """Trajectory files of every discoverable session, sorted and deduplicated.

    *roots* (from ``--root HARNESS=PATH``) replace that harness's default and
    env-configured roots, as in ``discover``/``sync``; other harnesses keep
    their defaults. Custom gptme roots also replace ``GPTME_EXTRA_LOGS_DIRS``.
    *include_evals* adds gptme's eval runs, which discovery otherwise leaves out.
    Claude Code subagents are listed as sessions of their own.
    """
    end = date.max if days is None else date.today() + timedelta(days=1)
    start = date.min if days is None else date.today() - timedelta(days=days)
    roots = roots or {}
    replaced = {_ROOT_DISCOVERER_KEYS.get(h, h) for h in roots}
    if "gptme" in replaced:
        replaced.add("gptme-extra")
    if "claude-code" in replaced:
        replaced.add("claude-code-subagents")
    found: set[Path] = set()
    sources = [
        discover(start, end) for key, discover in _DISCOVERERS.items() if key not in replaced
    ]
    sources += [
        discover_harness_sessions(h, start, end, list(r), include_evals=include_evals)
        for h, r in roots.items()
    ]
    if "claude-code" in roots:
        sources.append(lineage.discover_cc_subagents(start, roots["claude-code"]))
    if include_evals and "gptme" not in replaced:
        sources.append(discover_harness_sessions("gptme", start, end, include_evals=True))
    for paths in sources:
        for path in paths:
            jsonl = path / "conversation.jsonl" if path.is_dir() else path
            if jsonl.is_file():
                found.add(jsonl.resolve())
    return sorted(found)


# Ledger-derived columns of ``sessions``, written only by ``_join_records``.
_JOIN_FIELDS = (
    "record_id",
    "category",
    "outcome",
    "duration_seconds",
    "token_count",
    "cost_usd",
    "deliverables",
)


def _check_configured_roots(gone: Sequence[str] | None = None) -> None:
    """Refuse to go on while a configured root is away: its sessions would look deleted.

    With *gone*, the indexed files that left the disk, only roots that held one
    of them count. A caller with its own *paths* depends on no other root.
    """
    try:
        missing = load_config().missing
    except ConfigError as exc:
        if gone is not None:
            return
        raise SessionIndexError(str(exc)) from exc
    if gone is not None:
        missing = [
            root
            for root in missing
            if any(p.startswith(os.path.join(os.path.realpath(root), "")) for p in gone)
        ]
    if missing:
        raise SessionIndexError(
            f"configured directory missing or empty: {', '.join(map(str, missing))}. "
            f"No session was dropped. Mount it, or remove it from {config_path()}"
        )


def _carried_join(
    conn: sqlite3.Connection, path: Path, transcript: SessionTranscript, *, verified: bool = False
) -> tuple[Any, ...] | None:
    """Ledger columns of the row at *path*, if *transcript* is the same session.

    A path does not identify a session: gptme names conversations by date and
    title, so a deleted one can be replaced by an unrelated one at the same
    path. The two share no message timestamp, while an append, undo or edit
    keeps at least one. Without timestamps on both sides, the session id decides.

    *verified* bytes are the ones the row was read from, so nothing is compared:
    a new parser may write every timestamp differently.
    """
    row = conn.execute(
        f"SELECT key, session_id, harness, {', '.join(_JOIN_FIELDS)}"  # noqa: S608
        " FROM sessions WHERE path = ?",
        (str(path),),
    ).fetchone()
    if row is None:
        return None
    key, session_id, harness, *joined = row
    if verified:
        return tuple(joined)
    before = {
        ts
        for (ts,) in conn.execute(
            "SELECT DISTINCT ts FROM turn_rows WHERE session_key = ? AND ts IS NOT NULL", (key,)
        )
    }
    after = {m.timestamp for m in transcript.messages if m.timestamp}
    if before and after:
        same = not before.isdisjoint(after)
    else:
        same = (session_id, harness) == (citable_session_id(transcript, path), transcript.harness)
    return tuple(joined) if same else None


# Failures to read a file at all, such as missing permission. They can go away
# without any change to the file, so its stored size and mtime say nothing.
_NOT_THE_FILES_FAULT = (OSError, MemoryError, DecompressorUnavailable)
_RETRY_PREFIX = "could not read: "


def _index_file(
    conn: sqlite3.Connection,
    path: Path,
    size: int,
    mtime_ns: int,
    repo_cache: dict[str, str | None] | None = None,
    file_id: str | None = None,
    *,
    data: bytes | None = None,
    data_mtime_ns: int | None = None,
    same_file: bool = False,
) -> bool:
    """(Re)index one trajectory. Returns False when it could not be parsed.

    ``file_id`` comes from :func:`_source_identity`, taken by the caller before
    the read along with (size, mtime_ns), so a rewrite during the read shows up
    as a change on the next build. ``data`` is the sealed copy of the bytes the
    row at ``path`` was read from, checked by the caller. ``same_file`` says the
    file is still the one the row was read from, so only the parser changed.
    """
    error = None
    refs_error = None
    transcript = None
    refs = []
    try:
        transcript = (
            read_transcript(path)
            if data is None
            else read_transcript(path, data=data, mtime_ns=data_mtime_ns)
        )
        rendered = [(seq, m, render_turn(m)) for seq, m in enumerate(transcript.turns)]
    except Exception as exc:  # noqa: BLE001 — one bad trajectory must not stop the build
        error = f"{type(exc).__name__}: {exc}"[:200]
        if isinstance(exc, _NOT_THE_FILES_FAULT):
            error = _RETRY_PREFIX + error
        logger.debug("cannot index %s: %s", path, exc)

    if transcript is not None and error is None:
        try:
            refs = extract_transcript_refs(transcript, repo_cache=repo_cache)
        except Exception as exc:  # noqa: BLE001 — ref extraction is optional enrichment
            refs_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.debug("cannot extract refs for %s: %s", path, exc)

    # Keep the last-good row (and its ledger join) when this re-read fails.
    # A record-less build then still has something to copy onto the next
    # successful INSERT. Only replace the row after a successful parse.
    if transcript is not None and error is None:
        continued = (
            continued_rows.prepare(conn, path, transcript, rendered) if data is None else None
        )
        joined = _carried_join(conn, path, transcript, verified=same_file or data is not None)
        if continued is None and joined is None and archived_rows.is_archived(conn, path):
            # An unrelated session now sits at the path of an archived one. The
            # rows may be the only index of a transcript that left the disk, and
            # the path cannot hold both: keep them, and leave this file unread.
            logger.warning("%s is not the archived session indexed there; left unindexed", path)
            return False
        offset = 0
        if continued is not None:
            key, offset, skip = continued
            rendered = rendered[skip:]
            refs = [r for r in refs if r.seq >= skip]
            offset -= skip
        rows: list[stored_turns.TurnRow] = [
            (seq + offset, m.timestamp, m.role, m.tool_name, int(m.is_error), text)
            for seq, m, text in rendered
        ]
        if continued is None:
            reused, stored = stored_turns.reusable(conn, str(path), rows)
            rows = rows[stored:]
            stored_turns.delete_session(conn, str(path), keep_turns=reused is not None)
            cur = conn.execute(
                "INSERT INTO sessions (key, session_id, harness, session_name, project, model,"
                " started_at, last_activity, recency_at, path, turn_count,"
                " parent_session_id, parent_reason)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reused,
                    citable_session_id(transcript, path),
                    transcript.harness,
                    transcript.session_name,
                    transcript.project,
                    transcript.model,
                    transcript.started_at,
                    transcript.last_activity,
                    transcript.started_at or transcript.file_modified_at,
                    str(path),
                    len(rendered),
                    transcript.parent_session_id,
                    transcript.parent_reason,
                ),
            )
            assert cur.lastrowid is not None
            key = cur.lastrowid
            if joined:
                conn.execute(
                    f"UPDATE sessions SET {', '.join(f'{f} = ?' for f in _JOIN_FIELDS)}"  # noqa: S608
                    " WHERE key = ?",
                    (*joined, key),
                )
        stored_turns.insert(conn, key, rows)
        if refs:
            conn.executemany(
                "INSERT INTO session_refs"
                " (session_key, repo, number, branch, head_repo, kind, action, ok, seq, ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        key,
                        r.repo,
                        r.number,
                        r.branch,
                        r.head_repo,
                        r.kind,
                        r.action,
                        r.ok,
                        r.seq + offset,
                        r.ts,
                    )
                    for r in refs
                ],
            )
    if error and archived_rows.is_archived(conn, path):
        return False  # the stored fingerprint is what finds the archived session's bundle
    # Failures are remembered too, so a broken file is retried only when it changes
    # (see _RETRY_PREFIX for the ones that are always retried).
    conn.execute(
        "INSERT OR REPLACE INTO files (path, size, mtime_ns, error, file_id, refs_error)"
        " VALUES (?,?,?,?,?,?)",
        (str(path), size, mtime_ns, error, file_id, refs_error),
    )
    return error is None


def _join_records(conn: sqlite3.Connection, records: Iterable[IndexRecord]) -> None:
    """Copy session-record fields onto indexed sessions, matched by trajectory.

    ``records`` is consumed once and may be a stream: only the joined fields of
    indexed sessions are kept, never the records themselves. The stream is
    authoritative for the sessions it names: a session it does not name clears
    its joined fields.

    An empty stream is a no-op, not a clear. A reader-only install and a
    ``--sessions-dir`` with no ledger both yield an empty iterator, and the CLI
    cannot distinguish them from a deliberate clear; clearing requires an
    explicit non-empty record set (or a rebuild, which drops the joins anyway).
    Callers with no ledger should pass ``records=None`` to ``build_index``.
    """
    fields = _JOIN_FIELDS
    key_by_path = {p: k for p, k in conn.execute("SELECT path, key FROM sessions")}
    wanted: dict[int, tuple[Any, ...]] = {}
    resolved: dict[str, str] = {}
    exact: set[int] = set()
    seen = False
    for rec in records:
        if not rec.trajectory_path:
            continue
        seen = True
        raw = rec.trajectory_path
        if raw not in resolved:
            resolved[raw] = raw if raw in key_by_path else os.path.realpath(raw)
        key = key_by_path.get(resolved[raw])
        if key is not None:
            exact.add(key)
        else:  # Codex compressed the rollout since, or only the sealed plain one is left
            key = key_by_path.get(other_form(resolved[raw]))
            if key in exact:
                continue
        if key is not None:
            wanted[key] = (
                rec.session_id,
                rec.category,
                rec.outcome,
                rec.duration_seconds,
                rec.token_count,
                rec.cost_usd,
                json.dumps(rec.deliverables) if rec.deliverables else None,
            )
    if not seen:
        return
    columns = ", ".join(fields)
    current = {
        row[0]: row[1:]
        for row in conn.execute(f"SELECT key, {columns} FROM sessions")  # noqa: S608
    }
    empty = (None,) * len(fields)
    updates = [
        (*wanted.get(key, empty), key)
        for key, values in current.items()
        if values != wanted.get(key, empty)
    ]
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.executemany(f"UPDATE sessions SET {assignments} WHERE key = ?", updates)  # noqa: S608


def build_index(
    path: Path | None = None,
    *,
    rebuild: bool = False,
    days: int | None = None,
    paths: list[Path] | None = None,
    roots: Mapping[str, Sequence[Path]] | None = None,
    records: Iterable[IndexRecord] | None = None,
    archives: Sequence[Path] | None = None,
    launch_ledgers: Sequence[Path] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> BuildStats:
    """Bring the index up to date with the trajectories on disk.

    Only files whose size, mtime or inode changed are re-read, and files that
    could not be read last time. Sessions whose
    trajectory no longer exists are dropped, so the result equals a rebuild given
    the same ``records``. With ``records=None``, or a stream that yields no
    records, an incremental run or in-place version upgrade keeps existing ledger
    fields, while a rebuild (including a version change that requires one) leaves
    them empty.

    ``launch_ledgers`` replace this host's own launch ledger as the source of the ``launches``
    table, which is rebuilt from them on every run.

    ``archives`` lists directories of sealed bundles (``seal --out``). A session
    whose transcript is gone but whose exact bytes sit in a verified bundle is
    marked ``archived_at`` and keeps its rows, across rebuilds too. If the
    bundle cannot be verified the rows stay, marked ``unverified:<timestamp>``,
    so later builds keep them even without ``archives`` and the first build that
    can read the bundle verifies them. A session that was never sealed is
    dropped as before, and so is the unsealed live segment of a resumed one,
    whose archived prefix stays.
    """
    began = time.monotonic()
    try:
        launch_ledgers = launch_index.ledger_paths(launch_ledgers)
    except OSError as exc:
        raise SessionIndexError(str(exc)) from exc
    # Use the same target for validation, locking, deletion and creation.
    path = (path or default_index_path()).resolve()
    _check_location(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    stats = BuildStats()
    with _writer_lock(path), ExitStack() as stack:
        # Read the manifests under the lock: ``prune --receipt --apply`` retires
        # a manifest and unlinks its bundle while holding it, so a snapshot taken
        # earlier can name a bundle that no longer exists.
        try:
            sealed = load_sealed(archives or ())
        except ArchiveError as exc:
            raise SessionIndexError(str(exc)) from exc
        unmounted = empty_dirs(archives or ())
        found = (
            discover_paths(days, roots, include_evals=True)
            if paths is None
            else sorted({p.resolve() for p in paths})
        )
        if paths is None:
            # After discovery, so that a disk that disappeared during it is noticed,
            # and before opening the index, because a rebuild replaces the old one.
            _check_configured_roots()
        conn, carried, owed, publish = index_stage.open_build_writer(
            path, rebuild, sealed, sealing=bool(archives), empty_dirs=unmounted
        )
        stack.callback(conn.close)
        known = {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute("SELECT path, size, mtime_ns, file_id FROM files")
        }
        errors = dict(conn.execute("SELECT path, error FROM files WHERE error IS NOT NULL"))
        retry = {p for p, error in errors.items() if error.startswith(_RETRY_PREFIX)}
        gone = [p for p in known if not os.path.lexists(p)]
        if gone:
            _check_configured_roots(gone)
        gone = archived_rows.fall_back_to_sealed(conn, gone, known, sealed)
        kept = archived_rows.archive_gone(conn, gone, known, sealed, empty_dirs=unmounted)
        for known_path in gone:
            if known_path in kept:
                continue
            if known_path in kept.prefix_only:
                archived_rows.drop_live_suffix(conn, known_path)
                continue
            stored_turns.delete_session(conn, known_path)
            conn.execute("DELETE FROM files WHERE path = ?", (known_path,))
            stats.removed += 1
        stats.archived, stats.unverified = len(kept.newly), len(kept.unverified)
        due = index_upgrade.hand_to_reparse(conn, index_upgrade.due(conn))
        found += sorted({*owed, *map(Path, due)}.difference(found))
        stats.discovered = len(found)
        # A version bump on a plain ``index`` run carries the archived rows
        # without a bundle to re-read them from, and the next ``--archive`` run
        # no longer sees a carry. Remember it, so the parser change still
        # reaches them.
        pending_reparse, only = archived_rows.take_reparse_pending(conn)
        if carried:
            only = None  # a new carry: every archived row needs the re-read
        if sealed and (carried or pending_reparse):
            # A bundle that does not verify right now keeps its own sessions
            # pending, for the build that can read it; the others are done.
            stats.reparsed = archived_rows.reparse(conn, known, sealed, only)
        elif carried or pending_reparse:
            archived_rows.mark_reparse_pending(conn, only)
            conn.commit()
        pending, commit_every = 0, index_stage.commit_every(conn)
        for i, source in enumerate(found):
            try:
                # Stat before reading: a write during the read looks like a
                # change next time instead of being missed.
                size, mtime_ns = _source_fingerprint(source)
            except OSError:
                stats.failed += 1
                continue
            try:
                file_id: str | None = _source_identity(source)
            except OSError:
                file_id = None
            stored = known.get(str(source))
            again = str(source) in retry or str(source) in due
            same_file = stored == (size, mtime_ns, file_id)
            if same_file and not again:
                stats.unchanged += 1
            else:
                if stored and file_id and not again and _only_device_changed(source, stored):
                    conn.execute(
                        "UPDATE files SET mtime_ns = ?, file_id = ? WHERE path = ?",
                        (mtime_ns, file_id, str(source)),
                    )
                    stats.unchanged += 1
                elif _index_file(
                    conn,
                    source,
                    size,
                    mtime_ns,
                    file_id=file_id,
                    # After a failure the fingerprint is that file's, the row an older one's.
                    same_file=same_file and str(source) not in errors,
                ):
                    stats.indexed += 1
                    if str(source) in due:
                        index_upgrade.done(conn, str(source))
                else:
                    stats.failed += 1
                pending += 1
                if pending >= commit_every:
                    conn.commit()
                    pending = 0
            if progress:
                progress(i + 1, len(found))
        for replaced, current in archived_rows.replaced_since(conn):
            archived_rows.hand_over(conn, replaced, current)
            stored_turns.delete_session(conn, replaced)
            conn.execute("DELETE FROM files WHERE path = ?", (replaced,))
            stats.removed += 1
            stats.archived -= replaced in kept.newly
            stats.unverified -= replaced in kept.unverified
        launch_index.clear_links(conn)
        lineage.label_sessions(conn)
        launch_index.sync(conn, launch_ledgers, stats)
        if records is not None:
            _join_records(conn, records)
        index_upgrade.finish(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        publish()
    stats.seconds = time.monotonic() - began
    return stats


def content_digest(conn: sqlite3.Connection) -> str:
    """Hash of the logical contents, independent of surrogate keys."""
    digest = hashlib.sha256()
    for query in (
        "SELECT session_id, harness, session_name, project, model, started_at, last_activity,"
        " recency_at, path, turn_count, record_id, category, outcome, duration_seconds, token_count,"
        " cost_usd, deliverables, parent_session_id, parent_reason, kind, kind_source, host"
        " FROM sessions ORDER BY path",
        "SELECT s.path, t.seq, t.ts, t.role, t.tool_name, t.is_error, t.text FROM turn_rows t"
        " JOIN sessions s ON s.key = t.session_key ORDER BY s.path, t.seq",
        "SELECT s.path, r.seq, r.repo, r.number, r.branch, r.head_repo, r.kind, r.action, r.ok, r.ts"
        " FROM session_refs r JOIN sessions s ON s.key = r.session_key"
        " ORDER BY s.path, r.seq, r.repo, r.number, r.branch, r.action",
        *launch_index.digest_queries(conn),
    ):
        for row in conn.execute(query):
            digest.update(repr(row).encode())
    return digest.hexdigest()


def updated_at(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'updated_at'").fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

_QUERY_PART_RE = re.compile(r'"([^"]+)"|(\S+)')


def query_terms(query: str) -> list[str]:
    """Split a query into words and "quoted phrases", as quoted FTS5 strings.

    Quoting each part keeps punctuation, FTS operators and identifiers such as
    ``copy-on-write`` or ``foo(bar)`` from being parsed as FTS5 syntax.
    """
    terms = []
    for phrase, word in _QUERY_PART_RE.findall(query):
        part = (phrase or word).replace('"', " ")
        if any(ch.isalnum() for ch in part):
            terms.append(f'"{part}"')
    return terms


@dataclass
class IndexSearch:
    results: list[SearchResult] = field(default_factory=list)
    partial: bool = False  # no turn matched every term; ranked by any-term match
    updated_at: str | None = None
    source_fingerprints: dict[str, tuple[int, int]] = field(default_factory=dict)
    coverage: lineage.Coverage | None = None  # None for a search scoped to given sources


# The caller owns authorization (logs root, harness, symlinks, test exclusions).
# Values bind that allowlist to the indexed source generation. None preserves
# the CLI's unscoped snapshot behavior; an empty mapping permits no sources.
SourceScope = Mapping[Path, tuple[int, int]]


def _prepare_scope(conn: sqlite3.Connection, sources: SourceScope) -> None:
    """Use a temp relation, not one SQL parameter per allowed transcript."""
    conn.execute(
        "CREATE TEMP TABLE allowed_sources"
        " (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, file_id TEXT)"
    )
    rows = []
    outdated = index_upgrade.outdated(conn)
    for source, expected in sources.items():
        source = Path(source)
        canonical = source.resolve()
        if source != canonical:
            raise SessionIndexError("source scope requires exact canonical absolute paths")
        if len(expected) != 2 or any(type(value) is not int or value < 0 for value in expected):
            raise SessionIndexError("invalid source fingerprint")
        try:
            file_id = _source_identity(source)
            if str(source) in outdated or _source_fingerprint(source) != expected:
                continue
        except OSError:
            continue
        if conn.execute(
            "SELECT 1 FROM sessions WHERE path = ? AND archived_prefix > 0", (str(source),)
        ).fetchone():
            # Cached combined coordinates cannot address this live suffix's
            # normalized transcript. Let scoped callers use their native scan.
            raise SessionIndexError(
                "continued archived session requires native source fallback: " + str(source)
            )
        rows.append((str(source), *expected, file_id))
    conn.executemany("INSERT INTO allowed_sources VALUES (?, ?, ?, ?)", rows)


def _scope_fingerprint(conn: sqlite3.Connection, source: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT f.size, f.mtime_ns, f.file_id FROM files f JOIN allowed_sources a"
        " ON a.path = f.path AND a.size = f.size AND a.mtime_ns = f.mtime_ns"
        " AND a.file_id = f.file_id"
        " WHERE f.path = ? AND f.error IS NULL",
        (source,),
    ).fetchone()
    if row is None:
        raise SessionIndexError("stale indexed source; rebuild the index and search again")
    expected = (row[0], row[1])
    try:
        if Path(source).resolve() != Path(source):
            raise SessionIndexError("stale source path changed; search again")
        file_id = _source_identity(Path(source))
        current = _source_fingerprint(Path(source))
    except OSError as exc:
        raise SessionIndexError("stale indexed source; search again") from exc
    if current != expected or file_id != row[2]:
        raise SessionIndexError("stale indexed source; search again")
    return expected


def _since(days: int | None) -> str | None:
    return None if days is None else (date.today() - timedelta(days=days)).isoformat()


def _ranked_turns(
    conn: sqlite3.Connection,
    match: str,
    harness: str | None,
    days: int | None,
    role: str | None,
    file_path: str | None,
    max_results: int,
    scoped: bool = False,
    exclude_roles: tuple[str, ...] = (),
    runs: tuple[str, list[Any]] | None = None,
) -> list[tuple[Any, ...]]:
    """The best turns of the best sessions, ranked by each session's best turn.

    Sessions are picked over all matching turns, so one long session with many
    hits cannot crowd the others out.
    """
    where = ["turns_fts MATCH ?"]
    params: list[Any] = [match]
    if scoped:
        where.append(
            "EXISTS (SELECT 1 FROM allowed_sources a JOIN files f ON f.path = a.path"
            " AND f.size = a.size AND f.mtime_ns = a.mtime_ns AND f.file_id = a.file_id"
            " WHERE a.path = s.path AND f.error IS NULL)"
        )
    if exclude_roles:
        where.append("t.role NOT IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(exclude_roles))
    if runs:
        where.append(runs[0])
        params.extend(runs[1])
    if harness:
        where.append("s.harness = ?")
        params.append(harness)
    if role:
        where.append("t.role = ?")
        params.append(role)
    if days is not None:
        where.append("s.recency_at >= ?")
        params.append(_since(days))
    touched = ""
    if file_path:
        touched = (
            " AND EXISTS (SELECT 1 FROM turn_rows f WHERE f.session_key = r.key"
            " AND instr(lower(f.text), lower(?))"
            " AND f.role NOT IN (SELECT value FROM json_each(?)))"
        )
        params.extend((file_path, json.dumps(exclude_roles)))
    turn_table = "turn_meta" if index_upgrade.has_turn_meta(conn) else "turn_rows"
    sql = f"""
        WITH m AS MATERIALIZED (
            SELECT s.key AS key, s.path AS path, t.id AS id, t.seq AS seq, t.role AS role,
                   bm25(turns_fts) AS rank
            FROM turns_fts JOIN {turn_table} t ON t.id = turns_fts.rowid
            JOIN sessions s ON s.key = t.session_key
            WHERE {" AND ".join(where)}
        ), r AS (
            SELECT *, row_number() OVER w AS n, count(*) OVER (PARTITION BY key) AS hits,
                   min(rank) OVER (PARTITION BY key) AS best
            FROM m WINDOW w AS (PARTITION BY key ORDER BY rank, seq)
        ), top AS (
            SELECT key FROM r WHERE n = 1{touched} ORDER BY best, path LIMIT ?
        )
        SELECT s.key, s.session_id, s.harness, s.path, s.started_at, r.seq, r.role, r.id, r.hits,
               (SELECT count(*) FROM sessions o WHERE o.session_id = s.session_id),
               s.kind, s.parent_session_id
        FROM top JOIN r ON r.key = top.key JOIN sessions s ON s.key = top.key
        WHERE r.n <= ? ORDER BY r.best, r.path, r.n
    """  # noqa: S608 — fixed fragments, bound values
    return conn.execute(sql, (*params, max_results, MAX_SNIPPETS)).fetchall()


def _snippet(conn: sqlite3.Connection, match: str, turn_id: int) -> str:
    row = conn.execute(
        "SELECT snippet(turns_fts, 0, '', '', '…', 48) FROM turns_fts"
        " WHERE turns_fts MATCH ? AND rowid = ?",
        (match, turn_id),
    ).fetchone()
    text = " ".join((row[0] if row else "").split())
    return text if len(text) <= SNIPPET_CHARS else text[:SNIPPET_CHARS] + "…"


def _summary(
    conn: sqlite3.Connection,
    session_key: int,
    exclude_roles: tuple[str, ...] = (),
) -> str | None:
    rows = conn.execute(
        "SELECT role, substr(text, 1, 2000) FROM turn_rows WHERE session_key = ?"
        " AND role IN ('user', 'assistant') AND tool_name IS NULL"
        " AND role NOT IN (SELECT value FROM json_each(?)) ORDER BY seq LIMIT 10",
        (session_key, json.dumps(exclude_roles)),
    )
    return _extract_summary([NormalizedMessage(role=r, content=t) for r, t in rows])


def search_index(
    query: str,
    *,
    path: Path | None = None,
    harness: str | None = None,
    days: int | None = None,
    max_results: int = 10,
    role: str | None = None,
    file_path: str | None = None,
    sources: SourceScope | None = None,
    exclude_roles: tuple[str, ...] = (),
    kinds: Sequence[str] | None = None,
    subagents: bool = True,
    allow_older: bool = False,
) -> IndexSearch:
    """Ranked full-text search, best sessions first.

    Every term must occur in the same turn; when nothing does, falls back to
    any-term matching and says so through ``partial``. ``sources`` is an optional
    canonical-path allowlist with expected (size, metadata_token) receipts; only
    unchanged indexed sources participate, before ranking/LIMIT. Scoped results
    always cite exact source paths and include their snapshot fingerprints.
    The caller owns root/harness authorization; metadata checks are best-effort
    mutation detection, not an atomic snapshot of source files and SQLite.

    ``kinds`` defaults to every kind of run but evals, and ``subagents=False``
    leaves subagents out; ``coverage`` says what that took in. A search over
    ``sources`` covers all of them unless ``kinds`` is given.

    ``allow_older`` serves an index from an older readable version too (never
    with ``sources``). Its turn numbers change at the rebuild, so a caller that
    sets it should say so (see :func:`stale_index_note`); the default refuses.
    """
    terms = query_terms(query)
    with closing(open_reader(path, allow_older=allow_older and sources is None)) as conn:
        # Ranking and follow-up lookups must see the same rows while a writer
        # replaces sessions (SQLite may reuse their integer keys).
        conn.execute("BEGIN")
        out = IndexSearch(updated_at=updated_at(conn))
        if sources is not None:
            _prepare_scope(conn, sources)
            runs = lineage.run_filter(lineage.KINDS if kinds is None else kinds, subagents)
        else:
            runs = lineage.run_filter(kinds, subagents)
            out.coverage = lineage.coverage(
                conn, kinds, subagents, harness=harness, since=_since(days)
            )
        if not terms:
            return out
        match = " ".join(terms)
        rows = _ranked_turns(
            conn,
            match,
            harness,
            days,
            role,
            file_path,
            max_results,
            sources is not None,
            exclude_roles,
            runs,
        )
        if not rows and len(terms) > 1:
            match = " OR ".join(terms)
            rows = _ranked_turns(
                conn,
                match,
                harness,
                days,
                role,
                file_path,
                max_results,
                sources is not None,
                exclude_roles,
                runs,
            )
            out.partial = bool(rows)
        grouped: dict[int, SearchResult] = {}
        for key, session_id, h, p, started_at, seq, turn_role, turn_id, hits, same_id, *run in rows:
            result = grouped.get(key)
            if result is None:
                started = None
                if started_at:
                    try:
                        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                    except ValueError:
                        pass
                result = grouped[key] = SearchResult(
                    session_id=session_id,
                    harness=h,
                    path=p,
                    hit_count=hits,
                    started_at=started,
                    summary=_summary(conn, key, exclude_roles),
                    kind=run[0],
                    parent_session_id=run[1],
                )
            # Copies of a session share its id; only the path tells them apart.
            cited = session_id if sources is None and same_id == 1 else p
            result.snippets.append(
                Snippet(
                    role=turn_role,
                    text=_snippet(conn, match, turn_id),
                    citation=f"{cited}:{seq}",
                )
            )
        out.results = list(grouped.values())
        if sources is not None:
            out.source_fingerprints = {
                result.path: _scope_fingerprint(conn, result.path) for result in out.results
            }
        return out


# ---------------------------------------------------------------------------
# Reading turns
# ---------------------------------------------------------------------------


@dataclass
class Turn:
    citation: str
    seq: int
    ts: str | None
    role: str
    tool_name: str | None
    is_error: bool
    text: str
    total_chars: int
    offset: int = 0  # characters of the turn skipped before ``text``


def parse_citation(ref: str) -> tuple[str, int | None]:
    """Split ``<session_id>:<seq>``; a bare session id has no ``seq``."""
    head, sep, tail = ref.rpartition(":")
    if sep and head and tail.isascii() and tail.isdigit():
        return head, int(tail)
    return ref, None


def _resolve_session(conn: sqlite3.Connection, ref: str) -> tuple[int, str, int]:
    columns = "SELECT key, session_id, turn_count, path FROM sessions WHERE "
    escaped = ref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    for where, value in (
        ("session_id = ?", ref),
        ("path = ?", ref),
        ("record_id = ?", ref),
        ("session_id LIKE ? ESCAPE '\\'", escaped + "%"),
    ):
        rows = conn.execute(f"{columns}{where} ORDER BY path LIMIT 6", (value,)).fetchall()  # noqa: S608
        if len(rows) == 1:
            return rows[0][0], rows[0][1], rows[0][2]
        if rows:
            options = "\n".join(f"  {r[1]}  {r[3]}" for r in rows[:5])
            more = "\n  …" if len(rows) > 5 else ""
            raise SessionIndexError(
                f"{ref!r} matches more than one session; use the path:\n{options}{more}"
            )
    raise SessionIndexError(f"no indexed session matches {ref!r}")


def read_turns(
    ref: str,
    *,
    around: int | None = None,
    window: int = 3,
    max_chars: int = 2000,
    offset: int = 0,
    find: str | None = None,
    path: Path | None = None,
    sources: SourceScope | None = None,
    exclude_roles: tuple[str, ...] = (),
    allow_older: bool = False,
) -> tuple[str, int, list[Turn]]:
    """Verbatim turns around ``seq``: (session_id, session turn count, turns).

    ``offset`` skips characters in the turn at ``around``, to page through one
    that is longer than ``max_chars``; ``find`` picks the offset so that the
    first case-insensitive occurrence of a string is shown. With ``sources``,
    only exact canonical source paths are resolved, fingerprints are checked in
    the same SQLite snapshot as turns and against the live source before/after
    fetching, and stale receipts fail instead of silently changing coordinates.
    ``exclude_roles`` omits roles without renumbering seq; an excluded center
    turn is refused. Unscoped CLI reads retain their cached-snapshot behavior.
    ``allow_older`` serves an older readable index (never with ``sources``); the
    turn numbers then change at the rebuild, as for :func:`search_index`.
    """
    session_ref, cited = parse_citation(ref)
    if sources is not None and Path(ref) in sources:
        session_ref, cited = ref, None
    with closing(open_reader(path, allow_older=allow_older and sources is None)) as conn:
        conn.execute("BEGIN")
        if sources is not None:
            # Scoped callers must cite the exact source, never an id/prefix that
            # could resolve to a different root after another copy is indexed.
            if Path(session_ref) not in sources:
                raise SessionIndexError(
                    "citation is outside the source scope; use an exact source path"
                )
            _prepare_scope(conn, {Path(session_ref): sources[Path(session_ref)]})
            _scope_fingerprint(conn, session_ref)
            row = conn.execute(
                "SELECT key, session_id, turn_count FROM sessions WHERE path = ?",
                (session_ref,),
            ).fetchone()
            if row is None:
                raise SessionIndexError("no indexed session in source scope")
            key, session_id, total = row
        else:
            try:
                key, session_id, total = _resolve_session(conn, session_ref)
            except SessionIndexError:
                # A session id may itself end in ":<digits>".
                if cited is None:
                    raise
                key, session_id, total = _resolve_session(conn, ref)
                cited = None
        center = around if around is not None else cited
        if center is None:
            center = 0
        if not 0 <= center < total:
            raise SessionIndexError(
                f"{session_id} has turns 0..{total - 1}; there is no turn {center}"
            )
        if exclude_roles:
            row = conn.execute(
                "SELECT role FROM turn_rows WHERE session_key = ? AND seq = ?",
                (key, center),
            ).fetchone()
            if row is not None and row[0] in exclude_roles:
                raise SessionIndexError("cited turn has an excluded role")
        if find:
            # lower() maps only ASCII in SQLite, so positions match the stored text.
            hit = conn.execute(
                "SELECT instr(lower(text), lower(?)) FROM turn_rows"
                " WHERE session_key = ? AND seq = ?",
                (find, key, center),
            ).fetchone()
            if not hit or not hit[0]:
                raise SessionIndexError(f"{session_id}:{center} does not contain {find!r}")
            offset = max(0, hit[0] - 1 - max_chars // 4)
        citation_ref = conn.execute(
            "SELECT CASE WHEN (SELECT count(*) FROM sessions WHERE session_id = ?) = 1"
            " THEN session_id ELSE path END FROM sessions WHERE key = ?",
            (session_id, key),
        ).fetchone()[0]
        if sources is not None:
            citation_ref = session_ref
        rows = conn.execute(
            "SELECT seq, ts, role, tool_name, is_error,"
            " substr(text, CASE WHEN seq = ? THEN ? ELSE 1 END, ?), length(text)"
            " FROM turn_rows WHERE session_key = ? AND seq BETWEEN ? AND ?"
            " AND role NOT IN (SELECT value FROM json_each(?)) ORDER BY seq",
            (
                center,
                offset + 1,
                max_chars,
                key,
                center - window,
                center + window,
                json.dumps(exclude_roles),
            ),
        ).fetchall()
        if sources is not None:
            _scope_fingerprint(conn, session_ref)
    turns = [
        Turn(
            f"{citation_ref}:{seq}",
            seq,
            ts,
            role,
            tool,
            bool(err),
            text,
            chars,
            offset if seq == center else 0,
        )
        for seq, ts, role, tool, err, text, chars in rows
    ]
    return session_id, total, turns


# ---------------------------------------------------------------------------
# Read-only SQL
# ---------------------------------------------------------------------------

_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_RECURSIVE,
}
# fts5 reads PRAGMA data_version itself; the others only describe the schema.
_ALLOWED_PRAGMAS = {"data_version", "table_info", "table_xinfo", "index_list", "index_info"}
_DENIED_FUNCTIONS = {"load_extension", "fts3_tokenizer", "readfile", "writefile", "edit"}


def _authorize(action: int, arg1: Any, arg2: Any, _db: Any, _source: Any) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        denied = (arg2 or "").lower() in _DENIED_FUNCTIONS
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        # A value for table_info is the table name; data_version takes none.
        name = (arg1 or "").lower()
        if name in _ALLOWED_PRAGMAS and (name != "data_version" or arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def clip(value: Any, limit: int) -> Any:
    """Shorten a long value for display, saying how long it was."""
    if isinstance(value, bytes):
        value = value[:limit].hex() if len(value) > limit else value.hex()
    if isinstance(value, str) and len(value) > limit:
        return f"{value[:limit]}… [{len(value)} chars]"
    return value


def run_sql(
    query: str,
    *,
    path: Path | None = None,
    limit: int = 100,
    max_chars: int | None = None,
    timeout: float = SQL_TIMEOUT_SECONDS,
    allow_older: bool = False,
) -> tuple[list[str], list[tuple[Any, ...]], bool]:
    """Run one read-only statement: (columns, rows, truncated).

    ``max_chars`` shortens long values as rows arrive, so a wide result is
    never held in memory whole. ``allow_older`` serves an older readable index,
    whose ``turns.citation`` numbers change at the rebuild.
    """
    with closing(open_reader(path, allow_older=allow_older)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if hasattr(conn, "setlimit"):  # Python 3.11+
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, SQL_MAX_VALUE_BYTES)
        deadline = time.monotonic() + timeout
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        conn.set_authorizer(_authorize)
        try:
            cur = conn.execute(query)
            rows: list[tuple[Any, ...]] = []
            truncated = False
            for row in cur:
                if len(rows) >= limit:
                    truncated = True
                    break
                rows.append(tuple(clip(v, max_chars) for v in row) if max_chars else row)
        except (sqlite3.Error, sqlite3.Warning) as exc:
            if "interrupted" in str(exc):
                raise SessionIndexError(f"query stopped after {timeout:g}s; narrow it") from exc
            if "not authorized" in str(exc) or "prohibited" in str(exc):
                raise SessionIndexError(f"only read-only queries are allowed ({exc})") from exc
            hint = ""
            if "fts5: syntax error" in str(exc) or "MATCH" in query.upper():
                hint = ' (in MATCH, double-quote terms with punctuation: \'"gptme.ai" OR "a-b"\')'
            raise SessionIndexError(f"SQL error: {exc}{hint}") from exc
        columns = [c[0] for c in cur.description or []]
        return columns, rows, truncated


def describe(
    path: Path | None = None, samples: int = 2, *, allow_older: bool = False
) -> list[dict[str, Any]]:
    """Tables, columns, row counts and sample rows, for writing queries."""
    out: list[dict[str, Any]] = []
    with closing(open_reader(path, allow_older=allow_older)) as conn:
        for name in PUBLIC_TABLES:
            columns = [
                {"name": row[1], "type": row[2] or ""}
                for row in conn.execute(f"PRAGMA table_info({name})")
            ]
            if not columns:  # absent from a readable older index
                continue
            entry: dict[str, Any] = {"table": name, "columns": columns}
            # The FTS table mirrors turns; counting or sampling it says nothing new.
            if name != "turns_fts":
                source = "turn_rows" if name == "turns" else name
                entry["rows"] = conn.execute(f"SELECT count(*) FROM {source}").fetchone()[0]  # noqa: S608
                cur = conn.execute(f"SELECT * FROM {name} LIMIT ?", (samples,))  # noqa: S608
                names = [c[0] for c in cur.description]
                entry["samples"] = [dict(zip(names, row)) for row in cur]
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# GitHub refs reverse lookup (refs_for / refs_of)
# ---------------------------------------------------------------------------


def resume_hint(
    harness: str,
    session_id: str,
    project: str | None = None,
    session_name: str | None = None,
) -> str | None:
    """Human-operated resume command hint for a session, or None if unsupported."""
    h = (harness or "").lower()
    if h == "claude-code":
        prefix = f"cd {shlex.quote(project)} && " if project else ""
        return f"{prefix}claude --resume {shlex.quote(session_id)}"
    if h == "codex":
        return f"codex resume {shlex.quote(session_id)}"
    if h == "gptme":
        name = session_name or session_id
        return f"gptme --name {shlex.quote(name)}"
    return None


@dataclass
class RefSessionHit:
    """One session that touched a GitHub PR/issue."""

    session_id: str
    harness: str
    strongest_action: str
    action_counts: dict[str, int]
    first_citation: str
    last_citation: str
    first_ts: str | None
    last_ts: str | None
    outcome: str | None
    cost_usd: float | None
    resume: str | None
    project: str | None = None
    path: str | None = None
    kind: str | None = None
    parent_session_id: str | None = None


@dataclass
class RefsForResult:
    """Result of ``refs_for`` including unresolved-repo coverage count."""

    ref: str
    sessions: list[RefSessionHit]
    unresolved_count: int
    head_branch: str | None = None


@dataclass
class SessionRefHit:
    """One GitHub ref touched by a given session (reverse of ``RefSessionHit``)."""

    ref: str | None  # "owner/repo#N", "owner/repo@branch", or "#N (unresolved)"
    repo: str | None
    number: int | None
    branch: str | None
    kind: str
    strongest_action: str
    action_counts: dict[str, int]
    first_citation: str
    last_citation: str
    first_ts: str | None
    last_ts: str | None


def _session_citation_prefix(
    conn: sqlite3.Connection, session_key: int, session_id: str, path: str
) -> str:
    cnt = conn.execute(
        "SELECT count(*) FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()[0]
    return session_id if cnt == 1 else path


def refs_for(
    ref: str,
    *,
    path: Path | None = None,
    since: str | None = None,
    min_action: str | None = None,
    head_branch: str | None = None,
    head_repo: str | None = None,
    kinds: Sequence[str] | None = None,
    subagents: bool = True,
    allow_older: bool = False,
) -> RefsForResult:
    """Find all indexed sessions that touched *ref* (``owner/repo#N`` or GitHub URL).

    Matches on ``(repo, number)`` regardless of ``kind``. Also maps ``pushed``
    branch rows to the PR using any branch recorded on ``created``/``checked_out``
    rows for that ref (or *head_branch* and *head_repo* supplied by ``--gh``).
    Fork pushes match the head repository, never arbitrary same-named branches.
    ``kinds`` and ``subagents`` choose the runs, as in :func:`search_index`, and
    so does ``allow_older``: its citations are renumbered at the rebuild.
    """
    parsed = parse_ref(ref)
    if parsed is None:
        raise SessionIndexError(
            f"invalid GitHub ref {ref!r} (expected owner/repo#N or a GitHub PR/issue URL)"
        )
    min_rank = 0
    if min_action is not None:
        if min_action not in ACTION_RANK:
            valid = ", ".join(ACTION_RANK)
            raise SessionIndexError(f"unknown action {min_action!r} (valid: {valid})")
        min_rank = ACTION_RANK[min_action]

    with closing(open_reader(path, allow_older=allow_older)) as conn:
        # Only explicit head provenance may associate a push with this PR.
        # Checkout output names a local branch, not its remote repository.
        branch_repos: set[tuple[str, str]] = set()
        if head_branch:
            branch_repos.add(((head_repo or parsed.repo).lower(), head_branch))
        for br, repo in conn.execute(
            "SELECT DISTINCT branch, head_repo FROM session_refs"
            " WHERE repo = ? AND number = ? AND branch IS NOT NULL AND head_repo IS NOT NULL",
            (parsed.repo, parsed.number),
        ):
            if br:
                branch_repos.add((repo, br))
        branches = {br for _, br in branch_repos}

        # Match the head repository AND branch; branch names alone collide across forks.
        params: list[Any] = [parsed.repo, parsed.number]
        where = "(r.repo = ? AND r.number = ?)"
        for repo, br in sorted(branch_repos):
            where = f"({where} OR (r.repo = ? AND r.action = 'pushed' AND r.branch = ?))"
            params.extend([repo, br])
        if since:
            where = f"({where}) AND julianday(COALESCE(r.ts, s.recency_at)) >= julianday(?)"
            params.append(since)
        runs, run_params = lineage.run_filter(kinds, subagents)
        where = f"({where}) AND {runs}"
        params.extend(run_params)

        rows = conn.execute(
            "SELECT s.key, s.session_id, s.harness, s.session_name, s.project, s.path,"
            " s.outcome, s.cost_usd, r.action, r.seq, r.ts, s.kind, s.parent_session_id,"
            " s.parent_reason"
            " FROM session_refs r JOIN sessions s ON s.key = r.session_key"
            f" WHERE {where}"  # noqa: S608
            " ORDER BY s.key, r.seq",
            params,
        ).fetchall()

        unresolved_count = conn.execute(
            "SELECT count(*) FROM session_refs WHERE repo IS NULL AND number = ?",
            (parsed.number,),
        ).fetchone()[0]

        grouped: dict[int, list[tuple[Any, ...]]] = {}
        for row in rows:
            grouped.setdefault(row[0], []).append(row)

        hits: list[RefSessionHit] = []
        for skey, srows in grouped.items():
            _, sid, harness, sname, project, spath, outcome, cost_usd = srows[0][:8]
            kind, parent, reason = srows[0][11:]
            # Claude Code resumes sessions, not their subagents.
            to_resume = parent if harness == "claude-code" and reason == "subagent" else sid
            counts: dict[str, int] = {}
            strongest = "referenced"
            best_rank = -1
            seqs: list[int] = []
            timestamps: list[str] = []
            for r in srows:
                act, seq, ts = r[8], r[9], r[10]
                counts[act] = counts.get(act, 0) + 1
                rank = ACTION_RANK.get(act, 0)
                if rank > best_rank:
                    best_rank = rank
                    strongest = act
                seqs.append(seq)
                if ts:
                    timestamps.append(ts)
            if best_rank < min_rank:
                continue
            prefix = _session_citation_prefix(conn, skey, sid, spath)
            hits.append(
                RefSessionHit(
                    session_id=sid,
                    harness=harness,
                    strongest_action=strongest,
                    action_counts=counts,
                    first_citation=f"{prefix}:{min(seqs)}",
                    last_citation=f"{prefix}:{max(seqs)}",
                    first_ts=min(timestamps) if timestamps else None,
                    last_ts=max(timestamps) if timestamps else None,
                    outcome=outcome,
                    cost_usd=cost_usd,
                    resume=resume_hint(harness, to_resume, project, sname),
                    project=project,
                    path=spath,
                    kind=kind,
                    parent_session_id=parent,
                )
            )

        hits.sort(
            key=lambda h: (
                -ACTION_RANK.get(h.strongest_action, 0),
                h.last_ts or "",
                h.session_id,
            ),
        )
        return RefsForResult(
            ref=parsed.canonical,
            sessions=hits,
            unresolved_count=unresolved_count,
            head_branch=sorted(branches)[0] if branches else None,
        )


def refs_of(
    session: str,
    *,
    path: Path | None = None,
    min_action: str | None = None,
    since: str | None = None,
    allow_older: bool = False,
) -> list[SessionRefHit]:
    """Return every GitHub ref touched by *session* (session_id or path).

    ``allow_older`` serves an older readable index; its citations are renumbered
    at the rebuild, as for :func:`search_index`.
    """
    min_rank = 0
    if min_action is not None:
        if min_action not in ACTION_RANK:
            valid = ", ".join(ACTION_RANK)
            raise SessionIndexError(f"unknown action {min_action!r} (valid: {valid})")
        min_rank = ACTION_RANK[min_action]

    with closing(open_reader(path, allow_older=allow_older)) as conn:
        skey, sid, _ = _resolve_session(conn, session)
        spath = conn.execute("SELECT path FROM sessions WHERE key = ?", (skey,)).fetchone()[0]
        prefix = _session_citation_prefix(conn, skey, sid, spath)

        query = (
            "SELECT repo, number, branch, kind, action, seq, ts"
            " FROM session_refs WHERE session_key = ?"
        )
        params: list[Any] = [skey]
        if since is not None:
            query += " AND julianday(ts) >= julianday(?)"
            params.append(since)
        rows = conn.execute(query + " ORDER BY seq", params).fetchall()

        grouped: dict[tuple[str | None, int | None, str | None], list[tuple[Any, ...]]] = {}
        for row in rows:
            key = (row[0], row[1], None if row[1] is not None else row[2])
            grouped.setdefault(key, []).append(row)

        hits: list[SessionRefHit] = []
        for (repo, number, branch), rrows in grouped.items():
            counts: dict[str, int] = {}
            strongest = "referenced"
            best_rank = -1
            seqs: list[int] = []
            timestamps: list[str] = []
            kind = rrows[0][3]
            for r in rrows:
                act, seq, ts = r[4], r[5], r[6]
                counts[act] = counts.get(act, 0) + 1
                rank = ACTION_RANK.get(act, 0)
                if rank > best_rank:
                    best_rank = rank
                    strongest = act
                seqs.append(seq)
                if ts:
                    timestamps.append(ts)
            if best_rank < min_rank:
                continue
            if number is not None:
                label = f"{repo}#{number}" if repo else f"#{number} (unresolved)"
            else:
                label = f"{repo}@{branch}" if repo else f"@{branch} (unresolved)"
            hits.append(
                SessionRefHit(
                    ref=label,
                    repo=repo,
                    number=number,
                    branch=branch,
                    kind=kind,
                    strongest_action=strongest,
                    action_counts=counts,
                    first_citation=f"{prefix}:{min(seqs)}",
                    last_citation=f"{prefix}:{max(seqs)}",
                    first_ts=min(timestamps) if timestamps else None,
                    last_ts=max(timestamps) if timestamps else None,
                )
            )
        hits.sort(key=lambda h: (-ACTION_RANK.get(h.strongest_action, 0), h.ref or ""))
        return hits

"""SQLite/FTS5 index over normalized session transcripts.

The index is a cache. The trajectories stay the source of truth, every row is
derived from :func:`~gptme_sessions.transcript.read_transcript`, and deleting
the file loses nothing that ``gptme-sessions index`` cannot rebuild.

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
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .agy import native_full_companion
from .discovery import (
    discover_cc_sessions,
    discover_codex_sessions,
    discover_copilot_sessions,
    discover_gptme_sessions,
    discover_agy_sessions,
    discover_pi_sessions,
)
from .github_refs import (
    ACTED_ACTIONS,
    ACTIONS,
    action_rank,
    extract_github_refs,
    parse_ref,
)
from .record import SessionRecord
from .search import SearchResult, Snippet, _extract_summary, citable_session_id
from .transcript import NormalizedMessage, read_transcript

logger = logging.getLogger(__name__)

# Bump whenever the schema, the text rendering or the transcript normalization
# changes what a stored turn looks like: an index built by another version is
# rebuilt instead of being mixed.
INDEX_VERSION = 4  # Add session_refs table for GitHub PR/issue/branch reverse lookup.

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
    path TEXT NOT NULL UNIQUE,
    turn_count INTEGER NOT NULL,
    record_id TEXT,
    category TEXT,
    outcome TEXT,
    duration_seconds INTEGER,
    token_count INTEGER,
    cost_usd REAL,
    deliverables TEXT
);
CREATE INDEX sessions_by_id ON sessions(session_id);
CREATE INDEX sessions_by_record ON sessions(record_id);
CREATE INDEX sessions_by_start ON sessions(started_at);
CREATE TABLE files (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    error TEXT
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
PUBLIC_TABLES = ("sessions", "turns", "turns_fts", "session_refs")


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
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------


def _stored_version(conn: sqlite3.Connection) -> int | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    except sqlite3.DatabaseError:
        return None
    return int(row[0]) if row else None


def _open_writer(path: Path, rebuild: bool) -> sqlite3.Connection:
    """Open the index for writing; caller holds the writer lock.

    Inspect existing files read-only before chmod, WAL setup or deletion. Even
    --rebuild only discards a recognizable index, never an arbitrary file at a
    misconfigured path. An unrecognizable corrupt index must be moved aside by
    its owner, since we cannot distinguish it from unrelated data.
    """
    version = None
    if path.exists():
        try:
            # immutable also prevents SQLite from touching unrelated sidecars.
            with closing(
                sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
            ) as probe:
                version = _stored_version(probe)
                tables = {
                    row[0]
                    for row in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                }
            recognized = (
                version is not None
                and {"meta", "sessions", "files", "turn_rows", "turns_fts"} <= tables
            )
        except (sqlite3.DatabaseError, ValueError, TypeError):
            recognized = False
        if not recognized:
            raise SessionIndexError(
                f"refusing to overwrite a file that is not a recognizable session index: {path}; "
                f"set {INDEX_ENV} to a new path or move this file aside yourself"
            )
        if rebuild or version != INDEX_VERSION:
            _remove_db(path)
            version = None
    _create_private(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-65536")
        if version is None:
            conn.executescript(_SCHEMA)
            conn.execute("INSERT INTO meta VALUES ('version', ?)", (str(INDEX_VERSION),))
            conn.commit()
            # Keep the recognition schema in the main file, even if a later
            # indexing batch crashes before SQLite checkpoints its WAL.
            conn.execute("PRAGMA wal_checkpoint(FULL)")
        return conn
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise SessionIndexError(f"could not initialize the session index at {path}: {exc}") from exc


def open_reader(path: Path | None = None) -> sqlite3.Connection:
    """Open the index read-only. Raises :class:`IndexMissing` if unusable."""
    path = path or default_index_path()
    if not path.is_file():
        raise IndexMissing(f"no session index at {path}; run 'gptme-sessions index' first")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    if _stored_version(conn) != INDEX_VERSION:
        conn.close()
        raise IndexMissing(
            "the session index is unreadable or from another version; run 'gptme-sessions index'"
        )
    return conn


def indexed_fingerprints(path: Path | None = None) -> dict[str, tuple[int, int]]:
    """``{source path: (size, mtime_ns)}`` of every source indexed without error.

    Compare with :func:`source_fingerprint` to tell which sources the index
    snapshot covers, which changed since the last build, and which are missing.
    Raises :class:`IndexMissing` if the index is unusable.
    """
    with closing(open_reader(path)) as conn:
        return {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT path, size, mtime_ns FROM files WHERE error IS NULL")
        }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{1000,}={0,2}")


def _render_input(tool_input: dict[str, Any]) -> str:
    """Tool arguments as text, with string values verbatim (not JSON-escaped)."""
    lines = []
    for name, value in tool_input.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        lines.append(f"{name}: {text}")
    return "\n".join(lines)


def render_turn(msg: NormalizedMessage) -> str:
    """The stored text of one turn: content, then tool arguments if any."""
    parts = [msg.content] if msg.content else []
    if msg.tool_input:
        parts.append(_render_input(msg.tool_input))
    text = "\n".join(parts)
    # Embedded images are unsearchable and can dwarf the rest of the session.
    text = _BASE64_RUN_RE.sub(lambda m: f"[{len(m.group())} base64 chars omitted]", text)
    # Lone surrogates cannot be stored as UTF-8; NUL truncates text in SQL functions.
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "�")


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

_DISCOVERERS: dict[str, Callable[[date, date], list[Path]]] = {
    "gptme": lambda start, end: discover_gptme_sessions(start, end),
    "claude-code": lambda start, end: discover_cc_sessions(start, end),
    "codex": lambda start, end: discover_codex_sessions(start, end),
    "copilot": lambda start, end: discover_copilot_sessions(start, end),
    "pi": lambda start, end: discover_pi_sessions(start, end),
    "agy": lambda start, end: discover_agy_sessions(start, end),
}


def source_fingerprint(source: Path) -> tuple[int, int]:
    """Return the live indexed fingerprint, including native log companions.

    Call only after authorizing the source path; companion detection may inspect
    the source. Filesystem errors propagate to the caller.
    """
    return _source_fingerprint(source)


def _source_fingerprint(source: Path) -> tuple[int, int]:
    """Size and mtime that change whenever the indexed content can change.

    A native agy log is read together with its full companion, so a rewrite of
    the companion alone must invalidate the indexed transcript.
    """
    st = source.stat()
    size, mtime_ns = st.st_size, st.st_mtime_ns
    companion = native_full_companion(source)
    if companion is not None:
        try:
            cst = companion.stat()
        except OSError:
            return size, mtime_ns
        size += cst.st_size
        # Preserve both timestamps independently in the existing INTEGER slot.
        # max() hides same-size changes to an older companion.
        stamp = f"{mtime_ns}:{cst.st_mtime_ns}".encode()
        mtime_ns = int.from_bytes(hashlib.blake2b(stamp, digest_size=8).digest(), "big") >> 1
    return size, mtime_ns


def discover_paths(days: int | None = None) -> list[Path]:
    """Trajectory files of every discoverable session, sorted and deduplicated."""
    end = date.max if days is None else date.today() + timedelta(days=1)
    start = date.min if days is None else date.today() - timedelta(days=days)
    found: set[Path] = set()
    for discover in _DISCOVERERS.values():
        for path in discover(start, end):
            jsonl = path / "conversation.jsonl" if path.is_dir() else path
            if jsonl.is_file():
                found.add(jsonl.resolve())
    return sorted(found)


@dataclass
class BuildStats:
    discovered: int = 0
    indexed: int = 0
    unchanged: int = 0
    failed: int = 0
    removed: int = 0
    seconds: float = 0.0


def _delete_session(conn: sqlite3.Connection, path: str) -> None:
    row = conn.execute("SELECT key FROM sessions WHERE path = ?", (path,)).fetchone()
    if row:
        conn.execute("DELETE FROM session_refs WHERE session_key = ?", row)
        conn.execute("DELETE FROM turn_rows WHERE session_key = ?", row)
        conn.execute("DELETE FROM sessions WHERE key = ?", row)


def _index_file(
    conn: sqlite3.Connection,
    path: Path,
    size: int,
    mtime_ns: int,
    repo_cache: dict[str, str | None] | None = None,
) -> bool:
    """(Re)index one trajectory. Returns False when it could not be parsed."""
    error = None
    transcript = None
    try:
        transcript = read_transcript(path)
        rendered = [(seq, m, render_turn(m)) for seq, m in enumerate(transcript.messages)]
    except Exception as exc:  # noqa: BLE001 — one bad trajectory must not stop the build
        error = f"{type(exc).__name__}: {exc}"[:200]
        logger.debug("cannot index %s: %s", path, exc)

    _delete_session(conn, str(path))
    if transcript is not None and error is None:
        cur = conn.execute(
            "INSERT INTO sessions (session_id, harness, session_name, project, model,"
            " started_at, last_activity, path, turn_count) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                citable_session_id(transcript, path),
                transcript.harness,
                transcript.session_name,
                transcript.project,
                transcript.model,
                transcript.started_at,
                transcript.last_activity,
                str(path),
                len(rendered),
            ),
        )
        conn.executemany(
            "INSERT INTO turn_rows (session_key, seq, ts, role, tool_name, is_error, text)"
            " VALUES (?,?,?,?,?,?,?)",
            [
                (cur.lastrowid, seq, m.timestamp, m.role, m.tool_name, int(m.is_error), text)
                for seq, m, text in rendered
            ],
        )
        ref_events = extract_github_refs(
            transcript.messages,
            project=transcript.project,
            repo_cache=repo_cache,
        )
        if ref_events:
            conn.executemany(
                "INSERT INTO session_refs (session_key, repo, number, branch, kind, action, ok,"
                " seq, ts) VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (
                        cur.lastrowid,
                        ev.repo,
                        ev.number,
                        ev.branch,
                        ev.kind,
                        ev.action,
                        ev.ok,
                        ev.seq,
                        ev.ts,
                    )
                    for ev in ref_events
                ],
            )
    # Failures are remembered too, so a broken file is retried only when it changes.
    conn.execute(
        "INSERT OR REPLACE INTO files (path, size, mtime_ns, error) VALUES (?,?,?,?)",
        (str(path), size, mtime_ns, error),
    )
    return error is None


def _join_records(conn: sqlite3.Connection, records: Iterable[SessionRecord]) -> None:
    """Copy session-record fields onto indexed sessions, matched by trajectory.

    ``records`` is consumed once and may be a stream: only the joined fields of
    indexed sessions are kept, never the records themselves.
    """
    fields = (
        "record_id",
        "category",
        "outcome",
        "duration_seconds",
        "token_count",
        "cost_usd",
        "deliverables",
    )
    key_by_path = {p: k for p, k in conn.execute("SELECT path, key FROM sessions")}
    wanted: dict[int, tuple[Any, ...]] = {}
    resolved: dict[str, str] = {}
    for rec in records:
        if not rec.trajectory_path:
            continue
        raw = rec.trajectory_path
        if raw not in resolved:
            resolved[raw] = raw if raw in key_by_path else os.path.realpath(raw)
        key = key_by_path.get(resolved[raw])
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
    records: Iterable[SessionRecord] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> BuildStats:
    """Bring the index up to date with the trajectories on disk.

    Only files whose size or mtime changed are re-read. Sessions whose
    trajectory no longer exists are dropped, so the result equals a rebuild.
    """
    began = time.monotonic()
    # Use the same target for validation, locking, deletion and creation.
    path = (path or default_index_path()).resolve()
    _check_location(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    stats = BuildStats()
    with _writer_lock(path), closing(_open_writer(path, rebuild)) as conn:
        repo_cache: dict[str, str | None] = {}
        found = discover_paths(days) if paths is None else sorted({p.resolve() for p in paths})
        stats.discovered = len(found)
        known = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT path, size, mtime_ns FROM files")
        }
        for known_path in known:
            if not os.path.lexists(known_path):
                _delete_session(conn, known_path)
                conn.execute("DELETE FROM files WHERE path = ?", (known_path,))
                stats.removed += 1
        pending = 0
        for i, source in enumerate(found):
            try:
                # Stat before reading: a write during the read looks like a
                # change next time instead of being missed.
                size, mtime_ns = _source_fingerprint(source)
            except OSError:
                stats.failed += 1
                continue
            if known.get(str(source)) == (size, mtime_ns):
                stats.unchanged += 1
            else:
                if _index_file(conn, source, size, mtime_ns, repo_cache=repo_cache):
                    stats.indexed += 1
                else:
                    stats.failed += 1
                pending += 1
                if pending >= COMMIT_EVERY:
                    conn.commit()
                    pending = 0
            if progress:
                progress(i + 1, len(found))
        _join_records(conn, () if records is None else records)
        conn.execute(
            "INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    stats.seconds = time.monotonic() - began
    return stats


def content_digest(conn: sqlite3.Connection) -> str:
    """Hash of the logical contents, independent of surrogate keys."""
    digest = hashlib.sha256()
    for query in (
        "SELECT session_id, harness, session_name, project, model, started_at, last_activity,"
        " path, turn_count, record_id, category, outcome, duration_seconds, token_count,"
        " cost_usd, deliverables FROM sessions ORDER BY path",
        "SELECT s.path, t.seq, t.ts, t.role, t.tool_name, t.is_error, t.text FROM turn_rows t"
        " JOIN sessions s ON s.key = t.session_key ORDER BY s.path, t.seq",
        "SELECT s.path, r.repo, r.number, r.branch, r.kind, r.action, r.ok, r.seq, r.ts"
        " FROM session_refs r JOIN sessions s ON s.key = r.session_key"
        " ORDER BY s.path, r.seq, r.action, coalesce(r.repo, ''), coalesce(r.number, -1),"
        " coalesce(r.branch, '')",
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


# The caller owns authorization (logs root, harness, symlinks, test exclusions).
# Values bind that allowlist to the indexed source generation. None preserves
# the CLI's unscoped snapshot behavior; an empty mapping permits no sources.
SourceScope = Mapping[Path, tuple[int, int]]


def _prepare_scope(conn: sqlite3.Connection, sources: SourceScope) -> None:
    """Use a temp relation, not one SQL parameter per allowed transcript."""
    conn.execute(
        "CREATE TEMP TABLE allowed_sources (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER)"
    )
    rows = []
    for source, expected in sources.items():
        source = Path(source)
        canonical = source.resolve()
        if source != canonical:
            raise SessionIndexError("source scope requires exact canonical absolute paths")
        if len(expected) != 2 or any(type(value) is not int or value < 0 for value in expected):
            raise SessionIndexError("invalid source fingerprint")
        try:
            if _source_fingerprint(source) != expected:
                continue
        except OSError:
            continue
        rows.append((str(source), *expected))
    conn.executemany("INSERT INTO allowed_sources VALUES (?, ?, ?)", rows)


def _scope_fingerprint(conn: sqlite3.Connection, source: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT f.size, f.mtime_ns FROM files f JOIN allowed_sources a"
        " ON a.path = f.path AND a.size = f.size AND a.mtime_ns = f.mtime_ns"
        " WHERE f.path = ? AND f.error IS NULL",
        (source,),
    ).fetchone()
    if row is None:
        raise SessionIndexError("stale indexed source; rebuild the index and search again")
    expected = (row[0], row[1])
    try:
        if Path(source).resolve() != Path(source):
            raise SessionIndexError("stale source path changed; search again")
        current = _source_fingerprint(Path(source))
    except OSError as exc:
        raise SessionIndexError("stale indexed source; search again") from exc
    if current != expected:
        raise SessionIndexError("stale indexed source; search again")
    return expected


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
            " AND f.size = a.size AND f.mtime_ns = a.mtime_ns"
            " WHERE a.path = s.path AND f.error IS NULL)"
        )
    if exclude_roles:
        where.append("t.role NOT IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(exclude_roles))
    if harness:
        where.append("s.harness = ?")
        params.append(harness)
    if role:
        where.append("t.role = ?")
        params.append(role)
    if days is not None:
        where.append("s.started_at >= ?")
        params.append((date.today() - timedelta(days=days)).isoformat())
    touched = ""
    if file_path:
        touched = (
            " AND EXISTS (SELECT 1 FROM turn_rows f WHERE f.session_key = r.key"
            " AND instr(lower(f.text), lower(?))"
            " AND f.role NOT IN (SELECT value FROM json_each(?)))"
        )
        params.extend((file_path, json.dumps(exclude_roles)))
    sql = f"""
        WITH m AS MATERIALIZED (
            SELECT s.key AS key, s.path AS path, t.id AS id, t.seq AS seq, t.role AS role,
                   bm25(turns_fts) AS rank
            FROM turns_fts JOIN turn_rows t ON t.id = turns_fts.rowid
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
               (SELECT count(*) FROM sessions o WHERE o.session_id = s.session_id)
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
) -> IndexSearch:
    """Ranked full-text search, best sessions first.

    Every term must occur in the same turn; when nothing does, falls back to
    any-term matching and says so through ``partial``. ``sources`` is an optional
    canonical-path allowlist with expected (size, mtime_ns) fingerprints; only
    unchanged indexed sources participate, before ranking/LIMIT. Scoped results
    always cite exact source paths and include their snapshot fingerprints.
    The caller owns root/harness authorization; metadata checks are best-effort
    mutation detection, not an atomic snapshot of source files and SQLite.
    """
    terms = query_terms(query)
    with closing(open_reader(path)) as conn:
        # Ranking and follow-up lookups must see the same rows while a writer
        # replaces sessions (SQLite may reuse their integer keys).
        conn.execute("BEGIN")
        out = IndexSearch(updated_at=updated_at(conn))
        if sources is not None:
            _prepare_scope(conn, sources)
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
            )
            out.partial = bool(rows)
        grouped: dict[int, SearchResult] = {}
        for key, session_id, h, p, started_at, seq, turn_role, turn_id, hits, same_id in rows:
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
    """
    session_ref, cited = parse_citation(ref)
    if sources is not None and Path(ref) in sources:
        session_ref, cited = ref, None
    with closing(open_reader(path)) as conn:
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
) -> tuple[list[str], list[tuple[Any, ...]], bool]:
    """Run one read-only statement: (columns, rows, truncated).

    ``max_chars`` shortens long values as rows arrive, so a wide result is
    never held in memory whole.
    """
    with closing(open_reader(path)) as conn:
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


def describe(path: Path | None = None, samples: int = 2) -> list[dict[str, Any]]:
    """Tables, columns, row counts and sample rows, for writing queries."""
    out: list[dict[str, Any]] = []
    with closing(open_reader(path)) as conn:
        for name in PUBLIC_TABLES:
            columns = [
                {"name": row[1], "type": row[2] or ""}
                for row in conn.execute(f"PRAGMA table_info({name})")
            ]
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


@dataclass
class RefSessionSummary:
    """Aggregated refs summary for one session touching a target PR/issue."""

    session_id: str
    harness: str
    strongest_action: str
    action_counts: dict[str, int]
    first_citation: str
    last_citation: str
    first_ts: str | None = None
    last_ts: str | None = None
    outcome: str | None = None
    cost_usd: float | None = None
    resume_hint: str | None = None
    session_name: str | None = None
    project: str | None = None


@dataclass
class RefsForResult:
    """Result of :func:`refs_for`."""

    ref: str
    repo: str
    number: int
    kind: str
    branches: list[str]
    sessions: list[RefSessionSummary]
    unresolved_matching_number: int
    unresolved_total: int


@dataclass
class RefTargetSummary:
    """Aggregated summary of one PR/issue/branch touched by a session."""

    repo: str | None
    number: int | None
    branch: str | None
    kind: str
    strongest_action: str
    action_counts: dict[str, int]
    first_citation: str
    last_citation: str
    first_ts: str | None = None
    last_ts: str | None = None


@dataclass
class RefsOfResult:
    """Result of :func:`refs_of`."""

    session_id: str
    harness: str
    refs: list[RefTargetSummary]
    unresolved_count: int


def _resume_hint(
    harness: str,
    session_id: str,
    session_name: str | None,
    project: str | None,
) -> str | None:
    if harness == "claude-code":
        if project:
            return f"cd {project} && claude --resume {session_id}"
        return f"claude --resume {session_id}"
    if harness == "codex":
        return f"codex resume {session_id}"
    if harness == "gptme":
        return f"gptme --name {session_name or session_id}"
    return None


def _parse_since_cutoff(since: str) -> str:
    """Parse ``since`` like ``7d``, ``2h``, ``30m``, or ISO date/timestamp to UTC ISO."""
    s = since.strip()
    m = re.fullmatch(r"(\d+)([dhm])", s, re.IGNORECASE)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        delta = (
            timedelta(days=val)
            if unit == "d"
            else timedelta(hours=val)
            if unit == "h"
            else timedelta(minutes=val)
        )
        return (datetime.now(timezone.utc) - delta).isoformat()
    try:
        if len(s) == 10:
            d = date.fromisoformat(s)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).isoformat()
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError as exc:
        raise SessionIndexError(
            f"invalid --since value {since!r}; use e.g. '7d', '2h', or '2026-12-01'"
        ) from exc


def _action_allowed(action: str, min_action: str | None) -> bool:
    if not min_action:
        return True
    norm = min_action.strip().lower()
    if norm == "acted":
        return action in ACTED_ACTIONS
    if norm not in ACTIONS:
        raise SessionIndexError(
            f"unknown --min-action {min_action!r}; choose 'acted' or one of {', '.join(ACTIONS)}"
        )
    return action_rank(action) <= action_rank(norm)


def _fetch_pr_head_branch(repo: str, number: int) -> str | None:
    """Fetch a PR's head branch via one ``gh pr view`` call (only under ``--gh``)."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "headRefName",
                "-q",
                ".headRefName",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    branch = proc.stdout.strip()
    return branch or None


def _citable_id_map(conn: sqlite3.Connection, session_keys: Iterable[int]) -> dict[int, str]:
    """Map session_key -> citable session_id (or path if session_id collides)."""
    keys = sorted(set(session_keys))
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT s.key, CASE WHEN (SELECT count(*) FROM sessions o WHERE o.session_id = s.session_id) = 1"  # noqa: S608
        f" THEN s.session_id ELSE s.path END FROM sessions s WHERE s.key IN ({placeholders})",
        keys,
    ).fetchall()
    return {int(k): str(cid) for k, cid in rows}


def refs_for(
    ref: str,
    *,
    since: str | None = None,
    min_action: str | None = None,
    use_gh: bool = False,
    path: Path | None = None,
) -> RefsForResult:
    """Return sessions that touched ``ref`` (``owner/repo#N`` or GitHub URL)."""
    parsed = parse_ref(ref)
    if parsed is None:
        raise SessionIndexError(
            f"invalid GitHub ref {ref!r}; expected owner/repo#N or a GitHub PR/issue URL"
        )
    cutoff = _parse_since_cutoff(since) if since else None
    if min_action:
        _action_allowed("viewed", min_action)  # validate eagerly

    with closing(open_reader(path)) as conn:
        branches = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT branch FROM session_refs"
                " WHERE repo = ? AND number = ? AND branch IS NOT NULL",
                (parsed.repo, parsed.number),
            )
        ]
        if not branches and use_gh:
            gh_branch = _fetch_pr_head_branch(parsed.repo, parsed.number)
            if gh_branch:
                branches.append(gh_branch)

        sql = (
            "SELECT r.session_key, r.action, r.seq, r.ts,"
            " s.session_id, s.harness, s.session_name, s.project,"
            " s.started_at, s.last_activity, s.outcome, s.cost_usd"
            " FROM session_refs r JOIN sessions s ON s.key = r.session_key"
            " WHERE (r.repo = ? AND r.number = ?)"
        )
        params: list[Any] = [parsed.repo, parsed.number]
        if branches:
            b_placeholders = ",".join("?" for _ in branches)
            sql += f" OR (r.repo = ? AND r.action = 'pushed' AND r.branch IN ({b_placeholders}))"
            params.extend([parsed.repo, *branches])
        sql += " ORDER BY r.session_key, r.seq"

        rows = conn.execute(sql, params).fetchall()
        unresolved_matching = int(
            conn.execute(
                "SELECT count(*) FROM session_refs WHERE repo IS NULL AND number = ?",
                (parsed.number,),
            ).fetchone()[0]
        )
        unresolved_total = int(
            conn.execute("SELECT count(*) FROM session_refs WHERE repo IS NULL").fetchone()[0]
        )

        # Group by session_key after filtering by since / min_action.
        by_session: dict[int, list[tuple[Any, ...]]] = {}
        for row in rows:
            action = str(row[1])
            if not _action_allowed(action, min_action):
                continue
            row_ts = row[3] or row[9] or row[8]
            if cutoff and row_ts and str(row_ts) < cutoff:
                continue
            by_session.setdefault(int(row[0]), []).append(row)

        cid_map = _citable_id_map(conn, by_session.keys())
        summaries: list[RefSessionSummary] = []
        for skey, srows in by_session.items():
            cid = cid_map.get(skey, str(srows[0][4]))
            counts: dict[str, int] = {}
            for r in srows:
                act = str(r[1])
                counts[act] = counts.get(act, 0) + 1
            strongest = min(counts.keys(), key=action_rank)
            first_seq = min(int(r[2]) for r in srows)
            last_seq = max(int(r[2]) for r in srows)
            tss = [str(r[3]) for r in srows if r[3]]
            first_ts = min(tss) if tss else (srows[0][8] or None)
            last_ts = max(tss) if tss else (srows[0][9] or srows[0][8] or None)
            harness = str(srows[0][5])
            session_id = str(srows[0][4])
            session_name = srows[0][6]
            project = srows[0][7]
            summaries.append(
                RefSessionSummary(
                    session_id=session_id,
                    harness=harness,
                    strongest_action=strongest,
                    action_counts=counts,
                    first_citation=f"{cid}:{first_seq}",
                    last_citation=f"{cid}:{last_seq}",
                    first_ts=first_ts,
                    last_ts=last_ts,
                    outcome=srows[0][10],
                    cost_usd=srows[0][11],
                    resume_hint=_resume_hint(harness, session_id, session_name, project),
                    session_name=session_name,
                    project=project,
                )
            )

        summaries.sort(
            key=lambda s: (
                action_rank(s.strongest_action),
                -(len(s.action_counts)),
                s.last_ts or "",
            )
        )
        return RefsForResult(
            ref=parsed.canonical,
            repo=parsed.repo,
            number=parsed.number,
            kind=parsed.kind,
            branches=branches,
            sessions=summaries,
            unresolved_matching_number=unresolved_matching,
            unresolved_total=unresolved_total,
        )


def refs_of(
    session_ref: str,
    *,
    min_action: str | None = None,
    path: Path | None = None,
) -> RefsOfResult:
    """Return all GitHub refs touched by one session."""
    if min_action:
        _action_allowed("viewed", min_action)

    with closing(open_reader(path)) as conn:
        skey, session_id, _ = _resolve_session(conn, session_ref)
        harness = str(
            conn.execute("SELECT harness FROM sessions WHERE key = ?", (skey,)).fetchone()[0]
        )
        cid = _citable_id_map(conn, [skey]).get(skey, session_id)
        rows = conn.execute(
            "SELECT repo, number, branch, kind, action, seq, ts"
            " FROM session_refs WHERE session_key = ? ORDER BY seq",
            (skey,),
        ).fetchall()

        grouped: dict[tuple[str | None, int | None, str | None], list[tuple[Any, ...]]] = {}
        unresolved = 0
        for row in rows:
            repo, num, branch, kind, action, seq, ts = row
            if not _action_allowed(str(action), min_action):
                continue
            if repo is None:
                unresolved += 1
            key = (repo, num, None if num is not None else branch)
            grouped.setdefault(key, []).append(row)

        targets: list[RefTargetSummary] = []
        for (repo, num, branch), grows in grouped.items():
            counts: dict[str, int] = {}
            for r in grows:
                act = str(r[4])
                counts[act] = counts.get(act, 0) + 1
            strongest = min(counts.keys(), key=action_rank)
            first_seq = min(int(r[5]) for r in grows)
            last_seq = max(int(r[5]) for r in grows)
            tss = [str(r[6]) for r in grows if r[6]]
            kind_vals = {str(r[3]) for r in grows if r[3] != "unknown"}
            kind = next(iter(kind_vals)) if len(kind_vals) == 1 else str(grows[0][3])
            targets.append(
                RefTargetSummary(
                    repo=repo,
                    number=num,
                    branch=branch,
                    kind=kind,
                    strongest_action=strongest,
                    action_counts=counts,
                    first_citation=f"{cid}:{first_seq}",
                    last_citation=f"{cid}:{last_seq}",
                    first_ts=min(tss) if tss else None,
                    last_ts=max(tss) if tss else None,
                )
            )

        targets.sort(key=lambda t: (action_rank(t.strongest_action), t.repo or "", t.number or 0))
        return RefsOfResult(
            session_id=session_id,
            harness=harness,
            refs=targets,
            unresolved_count=unresolved,
        )

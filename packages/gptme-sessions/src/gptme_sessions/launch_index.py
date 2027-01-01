"""Launch ledgers in the session index.

A ledger (see :mod:`.launch`) holds what the launching process saw: who started
which harness, on which host, and how it ended. This module loads those rows into
the ``launches`` table and ties each launch to the transcript it started, when the
evidence names one. A launch never becomes a session: with no transcript it stays a
launch row whose ``state`` says why.

Everything here is recomputed on every build from the ledgers and the ``sessions``
rows, so a ledger and a transcript can arrive in either order and a rebuild gives
the same answer as an incremental run.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import discovery, lineage
from .config import configured_hosts, configured_launch_ledgers
from .launch import LAUNCH_SCHEMA_VERSION, default_ledger_path, read_launch_events

LAUNCH_REASON = "launch"  # ``sessions.parent_reason`` of a session whose parent is a launch caller

LAUNCHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS launches (
    host TEXT NOT NULL,
    launch_id TEXT NOT NULL,
    caller_harness TEXT,
    caller_session_id TEXT,
    child_harness TEXT,
    child_session_id TEXT,
    persistence_off INTEGER,
    started_at TEXT,
    ended_at TEXT,
    exit_code INTEGER,
    status TEXT,
    error TEXT,
    -- Why there is or is not a transcript: see STATES.
    state TEXT NOT NULL,
    -- The session this launch started, only when exactly one transcript matches.
    child_key INTEGER,
    PRIMARY KEY (host, launch_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS launches_by_child ON launches(child_key);
"""
_STATEMENTS = tuple(part.strip() for part in LAUNCHES_SCHEMA.split(";\n") if part.strip())

STATES = (
    "failed",  # the command could not be started
    "linked",  # one indexed transcript is the child
    "ambiguous",  # several indexed transcripts match the child id
    "running",  # a start row and no end row: running, or the wrapper died
    "no-transcript",  # persistence was off
    "unresolved",  # ended, and the child id was never known
    "pending",  # ended; the host's transcripts come from a configured root not yet seen
    "unmatched",  # ended, child id known, no indexed transcript has it
)

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LAUNCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_END_STATUSES = frozenset({"ok", "nonzero", "signaled", "interrupted", "failed"})


@dataclass(frozen=True)
class _Identity:
    """What the start and the end row of one launch must agree on."""

    caller_harness: str | None
    caller_session_id: str | None
    child_harness: str | None
    child_session_id: str | None
    persistence_off: bool | None


@dataclass
class Launch:
    host: str
    launch_id: str
    identity: _Identity
    started_at: datetime | None = None
    ended_at: datetime | None = None
    exit_code: int | None = None
    status: str | None = None
    error: str | None = None


@dataclass
class LaunchLoad:
    launches: dict[tuple[str, str], Launch]
    skipped_rows: int = 0  # not a valid event of this schema
    rejected: int = 0  # launches whose rows contradict each other


def _text(value: object, pattern: re.Pattern[str]) -> str | None | bool:
    """*value* if it is an allowed string, None if absent, False if present but not allowed."""
    if value is None or value == "":  # the wrapper records an explicit empty option as ""
        return None
    if isinstance(value, str) and pattern.match(value):
        return value
    return False


def _moment(value: object) -> datetime | None | bool:
    if not isinstance(value, str):
        return False
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(timezone.utc) if moment.tzinfo else False
    except (ValueError, OverflowError):
        return False


def _event(
    raw: Mapping[str, Any],
) -> tuple[str, str, str, _Identity, datetime, dict[str, Any]] | None:
    """Validate one ledger row; only these typed fields are ever read from it.

    Returns ``(kind, host, launch_id, identity, ts, end fields)``, or None.
    """
    version = raw.get("schema_version")
    if (
        type(version) is not int
        or version != LAUNCH_SCHEMA_VERSION
        or raw.get("event")
        not in (
            "start",
            "end",
        )
    ):
        return None
    launch_id, host = raw.get("launch_id"), raw.get("host")
    if not (
        isinstance(launch_id, str)
        and _LAUNCH_ID_RE.match(launch_id)
        and isinstance(host, str)
        and _HOST_RE.match(host)
    ):
        return None
    caller_harness = _text(raw.get("caller_harness"), _HARNESS_RE)
    child_harness = _text(raw.get("child_harness"), _HARNESS_RE)
    caller_sid = _text(raw.get("caller_session_id"), _ID_RE)
    child_sid = _text(raw.get("child_session_id"), _ID_RE)
    persistence = raw.get("persistence_off")
    ts = _moment(raw.get("ts"))
    if (
        False in (caller_harness, child_harness, caller_sid, child_sid)
        or ts is False
        or not (persistence is None or isinstance(persistence, bool))
    ):
        return None
    assert isinstance(ts, datetime)
    end: dict[str, Any] = {}
    if raw["event"] == "end":
        code, status, error = raw.get("exit_code"), raw.get("status"), raw.get("error")
        if (
            not isinstance(status, str)
            or status not in _END_STATUSES
            or not (code is None or (type(code) is int and -(2**63) <= code < 2**63))
            or not (error is None or (isinstance(error, str) and len(error) <= 64))
        ):
            return None
        end = {"exit_code": code, "status": status, "error": error}
    identity = _Identity(
        caller_harness,  # type: ignore[arg-type]
        caller_sid,  # type: ignore[arg-type]
        child_harness,  # type: ignore[arg-type]
        child_sid,  # type: ignore[arg-type]
        persistence,
    )
    return raw["event"], host, launch_id, identity, ts, end


def ledger_paths(ledgers: Sequence[Path] | None) -> list[Path]:
    """Validate named inputs before a build can change the index.

    Only the implicit local ledger is optional: a host may never have launched
    anything. Configured ledgers add to it; explicit paths replace both for this run.
    """
    paths = [
        path.expanduser() for path in (configured_launch_ledgers() if ledgers is None else ledgers)
    ]
    for path in paths:
        if not path.is_file():
            raise OSError(f"launch ledger is not a file: {path}")
    return [default_ledger_path(), *paths] if ledgers is None else paths


def prepare(ledgers: Sequence[Path] | None) -> LaunchLoad:
    """Read all ledger inputs before the build can modify the index."""
    paths = ledger_paths(ledgers)
    return load_launches(paths, optional=default_ledger_path() if ledgers is None else None)


def load_launches(ledgers: Iterable[Path], *, optional: Path | None = None) -> LaunchLoad:
    """Read and fold the ledgers into one :class:`Launch` per ``(host, launch_id)``.

    The same row in two ledgers (a synced copy) changes nothing. A launch whose rows
    disagree on who started what, or on how it ended, is dropped: choosing one by
    order would make the answer depend on which ledger was read first.
    """
    seen: set[Path] = set()
    grouped: dict[tuple[str, str], list[tuple[str, _Identity, datetime, dict[str, Any]]]] = (
        defaultdict(list)
    )
    out = LaunchLoad({})
    for ledger in ledgers:
        try:
            resolved = ledger.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            ledger_rows = read_launch_events(resolved, missing_ok=False)
        except (OSError, UnicodeDecodeError) as exc:
            if isinstance(exc, FileNotFoundError) and ledger == optional:
                continue
            raise OSError(f"cannot read launch ledger {ledger}: {exc}") from exc
        for raw in ledger_rows:
            event = _event(raw)
            if event is None:
                out.skipped_rows += 1
                continue
            kind, host, launch_id, identity, ts, end = event
            grouped[(host, launch_id)].append((kind, identity, ts, end))

    for key, rows in grouped.items():
        identities = {identity for _, identity, _, _ in rows}
        ends = {tuple(end.values()) for kind, _, _, end in rows if kind == "end"}
        if len(identities) > 1 or len(ends) > 1:
            out.rejected += 1
            continue
        launch = Launch(key[0], key[1], next(iter(identities)))
        starts = [ts for kind, _, ts, _ in rows if kind == "start"]
        stops = [(ts, end) for kind, _, ts, end in rows if kind == "end"]
        launch.started_at = min(starts) if starts else None
        if stops:
            launch.ended_at = max(ts for ts, _ in stops)
            launch.exit_code, launch.status, launch.error = stops[0][1].values()
        out.launches[key] = launch
    return out


def ensure_table(conn: sqlite3.Connection) -> None:
    """Create ``launches`` where an older index lacks it. Caller commits."""
    for statement in _STATEMENTS:  # no executescript: it would end the caller's transaction
        conn.execute(statement)


def has_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'launches'"
        ).fetchone()
        is not None
    )


def clear_links(conn: sqlite3.Connection) -> None:
    """Forget the parents that launches gave: run before :func:`lineage.label_sessions`.

    A native parent (``subagent``, ``fork``) always comes from the transcript, so a row
    marked ``launch`` holds nothing that is not rederived by :func:`link`.
    """
    conn.execute(
        "UPDATE sessions SET parent_session_id = NULL, parent_reason = NULL"
        " WHERE parent_reason = ?",
        (LAUNCH_REASON,),
    )


def reload(conn: sqlite3.Connection, loaded: LaunchLoad) -> None:
    """Replace the ``launches`` rows with the prepared inputs. Caller commits."""
    conn.execute("DELETE FROM launches")
    conn.executemany(
        "INSERT INTO launches (host, launch_id, caller_harness, caller_session_id,"
        " child_harness, child_session_id, persistence_off, started_at, ended_at, exit_code,"
        " status, error, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unresolved')",
        [
            (
                lc.host,
                lc.launch_id,
                lc.identity.caller_harness,
                lc.identity.caller_session_id,
                lc.identity.child_harness,
                lc.identity.child_session_id,
                None if lc.identity.persistence_off is None else int(lc.identity.persistence_off),
                lc.started_at.isoformat() if lc.started_at else None,
                lc.ended_at.isoformat() if lc.ended_at else None,
                lc.exit_code,
                lc.status,
                lc.error,
            )
            for lc in loaded.launches.values()
        ],
    )


def link(conn: sqlite3.Connection) -> None:
    """Set each launch's transcript and state, and the launch parent of that session.

    Run after :func:`lineage.label_sessions`, which gives sessions their host. A
    session that already has a native parent keeps it. A transcript is matched on host,
    harness and the verified child id only; time and directory are never used, so two
    launches in parallel cannot be swapped. A match that is not unique stays unlinked.
    """
    by_identity: dict[tuple[str, str | None, str], set[int]] = defaultdict(set)
    codex_threads: dict[str, set[str]] = defaultdict(set)
    for key, sid, harness, host in conn.execute(
        "SELECT key, session_id, harness, host FROM sessions"
    ):
        aliases = {sid}
        if harness == "gptme":  # gptme prefixes a day to a name
            aliases.add(discovery._strip_date_prefix(sid))
        elif harness == "codex":
            codex_threads[sid[-36:]].add(sid)
            if len(sid) >= 36:
                aliases.add(sid[-36:])
        for alias in aliases:
            by_identity[harness, host, alias].add(key)
    remote = set(configured_hosts().values()) - {lineage.host_name()}

    rows = conn.execute(
        "SELECT host, launch_id, caller_harness, caller_session_id, child_harness,"
        " child_session_id, persistence_off, ended_at, status FROM launches"
    ).fetchall()
    states: list[tuple[str, int | None, str, str]] = []
    children: dict[int, set[tuple[str | None, str | None]]] = defaultdict(set)
    for host, lid, c_harness, c_sid, harness, child_sid, persistence_off, ended, status in rows:
        found: set[int] = set()
        if status != "failed" and not persistence_off and harness and child_sid:
            found = by_identity.get((harness, host, child_sid), set())
        child_key = next(iter(found)) if len(found) == 1 else None
        ambiguous = len(found) > 1
        if child_key is not None:
            children[child_key].add((c_harness, c_sid))
        if status == "failed":
            state = "failed"
        elif ended is None:
            state = "running"
        elif child_key is not None:
            state = "linked"
        elif ambiguous:
            state = "ambiguous"
        elif persistence_off:
            state = "no-transcript"
        elif not child_sid:
            state = "unresolved"
        elif host in remote:
            state = "pending"
        else:
            state = "unmatched"
        states.append((state, child_key, host, lid))
    conn.executemany(
        "UPDATE launches SET state = ?, child_key = ? WHERE host = ? AND launch_id = ?", states
    )

    updates = []
    for child_key, callers in children.items():
        # Two launches that name this session with different callers: no parent.
        if len(callers) != 1:
            continue
        c_harness, c_sid = next(iter(callers))
        if not c_sid:
            continue
        if c_harness == "codex" and len(codex_threads.get(c_sid[-36:], ())) == 1:
            c_sid = next(iter(codex_threads[c_sid[-36:]]))
        updates.append((c_sid, LAUNCH_REASON, child_key))
    # A caller id equal to the session's own would make a loop.
    conn.executemany(
        "UPDATE sessions SET parent_session_id = ?, parent_reason = ?"
        " WHERE key = ? AND parent_reason IS NULL AND session_id IS NOT ?",
        [(c_sid, reason, key, c_sid) for c_sid, reason, key in updates],
    )


_DIGEST_QUERY = (
    "SELECT l.host, l.launch_id, l.caller_harness, l.caller_session_id, l.child_harness,"
    " l.child_session_id, l.persistence_off, l.started_at, l.ended_at, l.exit_code,"
    " l.status, l.error, l.state, s.path FROM launches l"
    " LEFT JOIN sessions s ON s.key = l.child_key ORDER BY l.host, l.launch_id"
)


def digest_queries(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The launch part of ``content_digest``; none for an older index without the table."""
    return (_DIGEST_QUERY,) if has_table(conn) else ()


def sync(conn: sqlite3.Connection, loaded: LaunchLoad, stats: Any) -> None:
    """Store the prepared launches and link them after sessions have their host.

    Fills ``stats.launches`` and ``stats.launches_skipped``. Caller commits.
    """
    reload(conn, loaded)
    link(conn)
    stats.launches = len(loaded.launches)
    stats.launches_skipped = loaded.skipped_rows + loaded.rejected


def list_launches(
    conn: sqlite3.Connection,
    *,
    states: Sequence[str] = (),
    since: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Launches, newest first, with the transcript each started when known."""
    where, params = ["1"], []
    if states:
        where.append(f"l.state IN ({','.join('?' * len(states))})")
        params += list(states)
    if since:
        where.append("julianday(l.started_at) >= julianday(?)")
        params.append(since)
    cur = conn.execute(
        "SELECT l.host, l.launch_id, l.state, l.started_at, l.ended_at, l.exit_code,"  # noqa: S608
        " l.status, l.error, l.persistence_off, l.caller_harness, l.caller_session_id,"
        " l.child_harness, l.child_session_id, s.session_id, s.path"
        " FROM launches l LEFT JOIN sessions s ON s.key = l.child_key"
        f" WHERE {' AND '.join(where)}"
        " ORDER BY l.started_at DESC, l.host, l.launch_id LIMIT ?",
        (*params, limit),
    )
    names = (
        "host launch_id state started_at ended_at exit_code status error persistence_off"
        " caller_harness caller_session_id child_harness child_session_id"
        " transcript_session_id transcript_path"
    ).split()
    out = []
    for row in cur:
        item = dict(zip(names, row))
        if item["persistence_off"] is not None:
            item["persistence_off"] = bool(item["persistence_off"])
        out.append(item)
    return out

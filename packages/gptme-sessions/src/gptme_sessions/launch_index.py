"""Launch ledgers in the session index.

A ledger (see :mod:`.launch`) holds what the launching process saw: who started
which harness, on which host, and how it ended. This module loads those rows into
the ``launches`` table, which holds only what the ledgers say. A launch never becomes
a session.

The transcript a launch started, and the ``state`` that says why there is none, are
worked out from the ``sessions`` rows when launches are listed and are never stored. A
build commits in batches and SQLite reuses the key of a deleted session, so a stored
link could name another child's transcript. It also means that a ledger and a
transcript can arrive in either order.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import stat
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import discovery, lineage
from .config import configured_hosts, configured_launch_ledgers
from .launch import LAUNCH_SCHEMA_VERSION, default_ledger_path, read_launch_events

logger = logging.getLogger(__name__)

SINCE_VERSION = 23  # the INDEX_VERSION that added the launches table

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
    PRIMARY KEY (host, launch_id)
) WITHOUT ROWID
"""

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
# A gptme name has up to 128 characters, and its session id a date before that.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,138}$")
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
    missing: int = 0  # configured ledgers that do not exist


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
            or (status == "failed") != (code is None)
            or (status == "ok" and code != 0)
            or (status == "nonzero" and code == 0)
            or not (
                error is None
                or (isinstance(error, str) and len(error) <= 64 and error.isprintable())
            )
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


def prepare(ledgers: Sequence[Path] | None) -> LaunchLoad:
    """Read all ledger inputs before the build can modify the index.

    Configured ledgers add to the local one; explicit paths replace both for this run.
    An explicit path must exist. The local ledger may be absent, because a host may never
    have launched anything, and so may a configured one, because its host may not have
    synced yet: that is logged and counted. Any other problem stops the build.
    """
    configured = ledgers is None
    paths: list[Path] = []
    missing = 0
    for path in configured_launch_ledgers() if ledgers is None else ledgers:
        path = path.expanduser()
        try:
            mode = path.stat().st_mode
        except FileNotFoundError as exc:
            if not configured:
                raise OSError(f"launch ledger does not exist: {path}") from exc
            logger.warning("Configured launch ledger does not exist, skipped: %s", path)
            missing += 1
            continue
        except OSError as exc:
            raise OSError(f"cannot read launch ledger {path}: {exc}") from exc
        if not stat.S_ISREG(mode):
            raise OSError(f"launch ledger is not a file: {path}")
        paths.append(path)
    local = default_ledger_path() if configured else None
    loaded = load_launches([local, *paths] if local else paths, optional=local)
    loaded.missing = missing
    return loaded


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

    def invalid_row() -> None:
        out.skipped_rows += 1

    for ledger in ledgers:
        try:
            resolved = ledger.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            ledger_rows = read_launch_events(resolved, missing_ok=False, on_invalid=invalid_row)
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
    conn.execute(LAUNCHES_SCHEMA)


def has_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'launches'"
        ).fetchone()
        is not None
    )


def sync(conn: sqlite3.Connection, loaded: LaunchLoad, stats: Any) -> None:
    """Replace the ``launches`` rows with the prepared inputs.

    Fills ``stats.launches`` and ``stats.launches_skipped``. Caller commits.
    """
    ensure_table(conn)  # derived data: a missing table can be recreated from the ledgers
    conn.execute("DELETE FROM launches")
    conn.executemany(
        "INSERT INTO launches (host, launch_id, caller_harness, caller_session_id,"
        " child_harness, child_session_id, persistence_off, started_at, ended_at, exit_code,"
        " status, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
    stats.launches = len(loaded.launches)
    stats.launches_skipped = loaded.skipped_rows + loaded.rejected + loaded.missing


_DIGEST_QUERY = (
    "SELECT l.host, l.launch_id, l.caller_harness, l.caller_session_id, l.child_harness,"
    " l.child_session_id, l.persistence_off, l.started_at, l.ended_at, l.exit_code,"
    " l.status, l.error FROM launches l ORDER BY l.host, l.launch_id"
)


def digest_queries(conn: sqlite3.Connection) -> tuple[str, ...]:
    """The launch part of ``content_digest``; none for an older index without the table."""
    return (_DIGEST_QUERY,) if has_table(conn) else ()


def _names(session_id: str) -> set[str]:
    """The names a launcher may know a session by, whatever its harness."""
    # gptme prefixes a day to a name; a Codex rollout name ends in the thread id.
    return {session_id, discovery._strip_date_prefix(session_id), session_id[-36:]}


def _is_child(session_id: str, harness: str, name: str) -> bool:
    if session_id == name:
        return True
    if harness == "gptme":
        return discovery._strip_date_prefix(session_id) == name
    return harness == "codex" and len(session_id) >= 36 and session_id[-36:] == name


def _transcripts(
    conn: sqlite3.Connection, children: set[tuple[str, str, str]]
) -> dict[tuple[str, str, str], list[tuple[str, str]]]:
    """``(session_id, path)`` of every session that is one of *children*.

    A child is ``(host, harness, session id)``. Time and directory are never used, so
    two launches in parallel cannot be swapped.
    """
    found: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
    wanted = {name for _, _, name in children}
    if not wanted:
        return found
    # Ids alone come from an index; the rows of all sessions would take seconds to read.
    ids = [sid for (sid,) in conn.execute("SELECT DISTINCT session_id FROM sessions")]
    for candidate in ids:
        for name in _names(candidate) & wanted:
            for harness, host, path in conn.execute(
                "SELECT harness, host, path FROM sessions WHERE session_id = ?", (candidate,)
            ):
                if (host, harness, name) in children and _is_child(candidate, harness, name):
                    found[host, harness, name].append((candidate, path))
    return found


def _child(launch: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """The transcript to look for; None if the launch cannot have one or did not name it."""
    if launch["status"] == "failed" or launch["persistence_off"]:
        return None
    if not (launch["child_harness"] and launch["child_session_id"]):
        return None
    return launch["host"], launch["child_harness"], launch["child_session_id"]


def _state(launch: Mapping[str, Any], matches: int, remote: set[str]) -> str:
    if launch["status"] == "failed":
        return "failed"
    if launch["ended_at"] is None:
        return "running"
    if matches:
        return "linked" if matches == 1 else "ambiguous"
    if launch["persistence_off"]:
        return "no-transcript"
    if not launch["child_session_id"]:
        return "unresolved"
    return "pending" if launch["host"] in remote else "unmatched"


def list_launches(
    conn: sqlite3.Connection,
    *,
    states: Sequence[str] = (),
    since: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Launches, newest first, with the transcript each started when exactly one matches."""
    names = (
        "host launch_id started_at ended_at exit_code status error persistence_off"
        " caller_harness caller_session_id child_harness child_session_id"
    ).split()
    conn.execute("BEGIN")  # one snapshot: a build may commit between these reads
    try:
        rows = [
            dict(zip(names, row))
            for row in conn.execute(
                f"SELECT {', '.join(names)} FROM launches"  # noqa: S608
                " WHERE :since IS NULL OR julianday(started_at) >= julianday(:since)"
                " ORDER BY started_at DESC, host, launch_id",
                {"since": since},
            )
        ]
        transcripts = _transcripts(conn, {child for row in rows if (child := _child(row))})
    finally:
        conn.rollback()
    # Hosts whose transcripts arrive from a configured root rather than from this
    # machine's own log directories. A launch recorded for one of them stays ``pending``
    # until its transcript is indexed: the host name in the ledger is the only identity a
    # remote root carries, and guessing at aliases would link the wrong session.
    remote = set(configured_hosts().values()) - {lineage.host_name()}
    out: list[dict[str, Any]] = []
    for row in rows:
        child = _child(row)
        matches = transcripts.get(child, []) if child else []
        state = _state(row, len(matches), remote)
        if states and state not in states:
            continue
        if row["persistence_off"] is not None:
            row["persistence_off"] = bool(row["persistence_off"])
        sid, path = matches[0] if len(matches) == 1 else (None, None)
        out.append({**row, "state": state, "transcript_session_id": sid, "transcript_path": path})
        if len(out) == limit:
            break
    return out

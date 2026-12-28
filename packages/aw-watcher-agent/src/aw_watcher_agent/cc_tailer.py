"""Claude Code session log-tailer: zero-config ``app.agent.session`` blocks.

Claude Code writes one JSONL transcript per session under
``~/.claude/projects/<project-slug>/<session-id>.jsonl`` (``CLAUDE_CONFIG_DIR``
moves the root). Every user/assistant row carries ``timestamp``, ``sessionId``
and ``cwd``. We read only those fields — never prompts, replies or tool
payloads — and turn each session into working blocks: consecutive rows closer
than ``gap_s`` (default 15 min) belong to one block, so a session left open
overnight does not paint the whole night as agent time.

Each finished block becomes one event in the same ``app.agent.session`` bucket
the lifecycle hooks write to, so hook users and tailer users see the same lane.
This is the no-hook path: run it from a timer and Claude Code work appears on
the Timeline without editing any harness configuration.

Rows copied into a resumed session's transcript keep the earlier ``sessionId``;
they are skipped, since the transcript named after that id already emitted them.
Rows copied into a forked session get the new ``sessionId`` and keep only their
``uuid``, so a scan gives each ``uuid`` to one transcript and skips it in the others.

A cursor per transcript records how many blocks were emitted. The trailing
block is held back until it is older than ``gap_s``, so it is emitted once,
complete, instead of growing under repeated runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from gptme_sessions.transcript_source import read_transcript_source

from . import core
from .client import AWClient, Event

DEFAULT_GAP_S = 15 * 60
_ROW_TYPES = ("user", "assistant")


def default_projects_dir() -> Path:
    """Root of Claude Code transcripts (honors ``CLAUDE_CONFIG_DIR``)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return Path(base) / "projects"


def _created_at(stat: os.stat_result) -> float:
    return float(getattr(stat, "st_birthtime", stat.st_mtime))


def transcripts(projects_dir: Path | None = None) -> list[Path]:
    """All top-level session transcripts, oldest first (subagent logs excluded).

    The creation time puts an original before its fork even when the original was
    written to last. Where Python does not expose it, the last write has to do.
    """
    root = projects_dir or default_projects_dir()
    if not root.exists():
        return []
    return sorted(root.glob("*/*.jsonl"), key=lambda p: _created_at(p.stat()))


@dataclass
class WorkBlock:
    """One contiguous stretch of activity within a Claude Code session."""

    session_id: str
    workspace: str
    start: datetime
    end: datetime

    def to_event(self) -> Event:
        data = core.session_data(
            {
                "harness": "claude-code",
                "session_id": self.session_id,
                "workspace": self.workspace,
            }
        )
        return Event(
            timestamp=self.start.isoformat(),
            duration=(self.end - self.start).total_seconds(),
            data=data,
        )


def _parse_ts(ts: Any) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _row_uuid(row: dict[str, Any]) -> str | None:
    uuid = row.get("uuid")
    return uuid if isinstance(uuid, str) and uuid else None


def _row_uuids(rows: Iterable[dict[str, Any]]) -> set[str]:
    uuids = (_row_uuid(row) for row in rows if row.get("type") in _ROW_TYPES)
    return {uuid for uuid in uuids if uuid is not None}


def _rows_to_blocks(
    rows: Iterable[dict[str, Any]],
    *,
    gap_s: float = DEFAULT_GAP_S,
    owner: str | None = None,
) -> list[WorkBlock]:
    """Group parsed Claude Code rows into contiguous working blocks."""
    parsed: list[tuple[datetime, str, str]] = []
    for rec in rows:
        if not isinstance(rec, dict) or rec.get("type") not in _ROW_TYPES:
            continue
        if rec.get("isSidechain"):
            continue
        ts = _parse_ts(rec.get("timestamp"))
        sid = rec.get("sessionId")
        if ts is None or not isinstance(sid, str) or not sid:
            continue
        if owner is not None and sid != owner:
            continue
        cwd = rec.get("cwd")
        parsed.append((ts, sid, cwd if isinstance(cwd, str) else ""))

    parsed.sort(key=lambda r: r[0])
    blocks: list[WorkBlock] = []
    for ts, sid, cwd in parsed:
        last = blocks[-1] if blocks else None
        if last and last.session_id == sid and (ts - last.end).total_seconds() <= gap_s:
            last.end = ts
            last.workspace = cwd or last.workspace
        else:
            blocks.append(WorkBlock(session_id=sid, workspace=cwd, start=ts, end=ts))
    return blocks


def parse_session(
    lines: Iterable[str], *, gap_s: float = DEFAULT_GAP_S, owner: str | None = None
) -> list[WorkBlock]:
    """Split one transcript into working blocks separated by gaps > ``gap_s``.

    Sidechain rows (subagent turns inlined in the parent log) are ignored; they
    overlap the parent's own rows and would only blur block boundaries.

    When ``owner`` (the transcript's session id, i.e. its file stem) is given,
    rows carrying a different ``sessionId`` are dropped. A resumed session starts
    its new transcript with copies of the earlier session's rows; those belong to
    the earlier transcript, which already emitted them.
    """
    data = "\n".join(line.rstrip("\r\n") for line in lines).encode("utf-8")
    source = read_transcript_source(Path("session.jsonl"), data=data, owner=owner)
    return _rows_to_blocks(source.rows, gap_s=gap_s, owner=owner)


def _cursor_path(transcript: Path, server: str = "", hostname: str = "") -> Path:
    identity = json.dumps([str(transcript.resolve()), server.rstrip("/"), hostname])
    digest = hashlib.sha256(identity.encode()).hexdigest()
    return core.state_dir() / f"cc-cursor-{digest}.json"


@contextmanager
def _process_lock(lock_path: Path) -> Iterator[bool]:
    """Hold ``lock_path`` for the block, or yield False if another process has it."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # SQLite provides a cross-platform process lock, released even on a crash.
    # Keep this separate from the JSON cursor and never unlink the lock file.
    lock = sqlite3.connect(lock_path, timeout=0)
    try:
        acquired = True
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if str(exc) != "database is locked":
                raise
            acquired = False
        yield acquired
    finally:
        lock.close()


def _lock_path(path: Path, client: AWClient, hostname: str) -> Path:
    return _cursor_path(path, client.server, hostname).with_suffix(".lock.sqlite3")


def scan_lock(client: AWClient, hostname: str) -> AbstractContextManager[bool]:
    """Let one scan at a time decide which transcript each copied row belongs to."""
    return _process_lock(_lock_path(default_projects_dir(), client, hostname))


def scan_order(client: AWClient, hostname: str, paths: Iterable[Path]) -> list[Path]:
    """Put transcripts with a cursor first: the rows they hold are already accounted for."""
    return sorted(paths, key=lambda p: not _cursor_path(p, client.server, hostname).exists())


def _read_copied_uuids(transcript: Path, *, server: str, hostname: str) -> set[str]:
    """The rows this transcript was found to have copied when it was first scanned.

    A cursor written before forks were recognized has no such list. It counted the
    copied rows as its own, so it keeps them.
    """
    try:
        data = json.loads(_cursor_path(transcript, server, hostname).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    copied = data.get("copied_uuids", []) if isinstance(data, dict) else []
    if not isinstance(copied, list) or not all(isinstance(uuid, str) for uuid in copied):
        raise ValueError("Invalid Claude Code cursor: copied_uuids must be a list of strings")
    return set(copied)


def _read_emitted(
    transcript: Path,
    gap_s: float = DEFAULT_GAP_S,
    *,
    server: str = "",
    hostname: str = "",
    prefix_digests: list[str] | None = None,
) -> int:
    try:
        data = json.loads(_cursor_path(transcript, server, hostname).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    count = data.get("emitted_blocks") if isinstance(data, dict) else None
    if type(count) is not int or count < 0:
        raise ValueError("Invalid Claude Code cursor: emitted_blocks must be a nonnegative integer")
    if count > 0 and data.get("gap_s", DEFAULT_GAP_S) != gap_s:
        raise ValueError("Cannot change --gap for a transcript with already emitted blocks")
    if count > 0 and prefix_digests is not None:
        if count > len(prefix_digests) or data.get("prefix_digest") != prefix_digests[count - 1]:
            raise ValueError("Claude Code checkpointed prefix changed or cannot be verified")
    return count


def _prefix_digests(blocks: list[WorkBlock]) -> list[str]:
    """Hash emitted event metadata incrementally, without storing transcript content."""
    digest = hashlib.sha256()
    prefixes = []
    for block in blocks:
        digest.update(json.dumps(block.to_event().to_payload(), sort_keys=True).encode())
        digest.update(b"\n")
        prefixes.append(digest.hexdigest())
    return prefixes


def _write_emitted(
    transcript: Path,
    count: int,
    gap_s: float = DEFAULT_GAP_S,
    *,
    server: str = "",
    hostname: str = "",
    prefix_digest: str | None = None,
    copied_uuids: Iterable[str] = (),
) -> None:
    path = _cursor_path(transcript, server, hostname)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The caller holds the transcript lock, so one fixed sibling temp is safe.
    temporary = path.with_suffix(".tmp")
    try:
        cursor = {
            "emitted_blocks": count,
            "gap_s": gap_s,
            "prefix_digest": prefix_digest,
            "copied_uuids": sorted(copied_uuids),
        }
        temporary.write_text(json.dumps(cursor), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def emit_file(
    client: AWClient,
    hostname: str,
    path: Path,
    *,
    gap_s: float = DEFAULT_GAP_S,
    now: datetime | None = None,
    owner: str | None = None,
    claimed: set[str] | None = None,
) -> int:
    """Emit the finished, not-yet-emitted blocks of one transcript.

    Returns the number of events posted. A block is finished once its last row
    is more than ``gap_s`` old; the in-progress trailing block waits. If another
    invocation owns this transcript, skip it until the next run.

    ``owner`` is the session id the transcript belongs to; callers that know the
    transcript is a session log (the scan path, where the file is named after its
    session) pass ``path.stem`` so rows copied in from an earlier session are
    skipped. Leave it ``None`` for a user-supplied file, whose name carries no
    such meaning: filtering there would silently drop every row.

    ``claimed`` holds the row uuids of the transcripts already visited by this
    scan, and gains the ones of this transcript. The first time a transcript is
    scanned, its rows found there are copies made by a fork: they are skipped, and
    recorded in its cursor so that later runs skip the same rows even if the
    original is gone. Leave it ``None`` to process the transcript on its own.
    """
    with _process_lock(_lock_path(path, client, hostname)) as acquired:
        if not acquired:
            if claimed is not None and _cursor_path(path, client.server, hostname).exists():
                claimed |= _row_uuids(read_transcript_source(path, owner=owner).rows)
            return 0
        return _emit_file_locked(
            client, hostname, path, gap_s=gap_s, now=now, owner=owner, claimed=claimed
        )


def _claim_rows(
    client: AWClient,
    hostname: str,
    path: Path,
    rows: list[dict[str, Any]],
    *,
    gap_s: float,
    claimed: set[str],
) -> set[str]:
    """Add the uuids of ``rows`` to ``claimed`` and return the ones ``path`` copied.

    Rows are claimed only once a cursor records it. If that write fails, a fork may
    still take them; otherwise both transcripts would skip them for good.
    """
    uuids = _row_uuids(rows)
    if uuids and not _cursor_path(path, client.server, hostname).exists():
        _write_emitted(
            path,
            0,
            gap_s,
            server=client.server,
            hostname=hostname,
            copied_uuids=uuids & claimed,
        )
    claimed |= uuids
    return _read_copied_uuids(path, server=client.server, hostname=hostname)


def _emit_file_locked(
    client: AWClient,
    hostname: str,
    path: Path,
    *,
    gap_s: float,
    now: datetime | None,
    owner: str | None,
    claimed: set[str] | None,
) -> int:
    now = now or datetime.now(timezone.utc)
    source = read_transcript_source(path, owner=owner)
    incomplete = source.incomplete_trailing_row
    copied: set[str] = set()
    if claimed is not None:
        copied = _claim_rows(client, hostname, path, source.rows, gap_s=gap_s, claimed=claimed)
    rows = [row for row in source.rows if _row_uuid(row) not in copied]
    blocks = _rows_to_blocks(rows, gap_s=gap_s, owner=owner)
    # A partially written row may extend the last parsed block. Earlier blocks
    # already have a complete successor establishing their idle boundary.
    candidates = blocks[:-1] if incomplete else blocks
    finished = [b for b in candidates if (now - b.end).total_seconds() > gap_s]
    # Eligibility can shrink while an appended row is incomplete, but already
    # emitted blocks must still be verified against the complete parsed prefix.
    # Only posting new blocks depends on the idle/partial-row guards above.
    prefix_digests = _prefix_digests(blocks)
    emitted = _read_emitted(
        path, gap_s, server=client.server, hostname=hostname, prefix_digests=prefix_digests
    )
    new = finished[emitted:]
    if not new:
        return 0

    bucket = core.bucket_id(hostname)
    client.ensure_bucket(bucket, core.BUCKET_TYPE, core.CLIENT_NAME, hostname)
    for block in new:
        client.post_event(bucket, block.to_event())
        emitted += 1
        _write_emitted(
            path,
            emitted,
            gap_s,
            server=client.server,
            hostname=hostname,
            prefix_digest=prefix_digests[emitted - 1],
            copied_uuids=copied,
        )
    return len(new)

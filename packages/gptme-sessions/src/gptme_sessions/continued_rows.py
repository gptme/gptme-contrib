"""Keep the sealed prefix when a UUID session resumes after pruning its file."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from .search import citable_session_id
from .transcript import NormalizedMessage, SessionTranscript


def prepare(
    conn: sqlite3.Connection,
    path: Path,
    transcript: SessionTranscript,
    rendered: Sequence[tuple[int, NormalizedMessage, str]],
) -> tuple[int, int, int] | None:
    """Return (session key, live offset, turns already in the sealed prefix).

    This is limited to Claude Code UUIDs: date/title-named gptme paths can be
    reused by an unrelated chat. Keep an explicit boundary so editing the live
    suffix cannot shrink the immutable prefix. A restored complete transcript
    still takes the ordinary replacement path.
    """
    if transcript.harness != "claude-code":
        return None
    session_id = citable_session_id(transcript, path)
    try:
        UUID(session_id)
    except ValueError:
        return None
    row = conn.execute(
        "SELECT key, session_id, harness, archived_at, archived_prefix, turn_count, prune_prefix"
        " FROM sessions WHERE path = ?",
        (str(path),),
    ).fetchone()
    if row is None:
        return None
    key, old_id, harness, archived_at, prefix, count, pending = row
    if (old_id, harness) != (session_id, transcript.harness) or archived_at is None:
        return None
    stored = conn.execute(
        "SELECT seq, ts, role, tool_name, text FROM turn_rows WHERE session_key = ? ORDER BY seq",
        (key,),
    ).fetchall()
    if prefix and pending:
        # Prune verified this segment and recorded intent before the unlink, then
        # was killed. A file that still holds one of its turns was not removed.
        # Any other is the next segment, whatever its clock says, and even when
        # the filesystem reuses the deleted inode. In doubt this keeps turns.
        # A timestamp names a turn better than its text, which a renderer can change.
        segment = {(ts, role, tool, ts or text) for _, ts, role, tool, text in stored[prefix:]}
        if segment.isdisjoint(
            (m.timestamp, m.role, m.tool_name, m.timestamp or text) for _, m, text in rendered
        ):
            prefix = pending
    before = {ts for seq, ts, *_ in stored if seq < (prefix or count) and ts}
    turns = transcript.turns
    after = {m.timestamp for m in turns if m.timestamp}
    archived = [(ts, role, tool, text) for _, ts, role, tool, text in stored]
    identities = [(m.timestamp, m.role, m.tool_name, text) for _, m, text in rendered]
    skip = 0
    if prefix:
        # Skip only a matching leading run, not the remaining prefix's length:
        # a restored older segment can immediately be followed by new turns.
        # A nonmatching head is live text even if a later turn is archived.
        positions: dict[tuple[str | None, str, str | None, str], int] = {}
        for seq, turn in enumerate(archived[:prefix]):
            positions.setdefault(turn, seq)
        start = positions.get(identities[0]) if identities else None
        # A timestamp identifies a turn across renderer changes. Untimestamped
        # turns need matching text too: role/tool alone would erase new history.
        if len(identities) >= prefix and all(
            turn[:3] == old[:3] and (turn[0] is not None or turn[3] == old[3])
            for turn, old in zip(identities[:prefix], archived[:prefix])
        ):
            return None  # complete original prefix restored
        if start is not None:
            while (
                skip < len(identities)
                and start + skip < prefix
                and identities[skip] == archived[start + skip]
            ):
                skip += 1
    elif before & after:
        return None  # original file restored, before any continuation
    else:
        # The UUID says it is this session, so a file that shares nothing with
        # the archived turns continues them. Its clock is no evidence: a queued
        # message is stamped before the turn it follows.
        if identities[:count] == archived[:count]:
            return None  # original file restored, and none of it has a timestamp
        prefix = count
    conn.execute("DELETE FROM turn_rows WHERE session_key = ? AND seq >= ?", (key, prefix))
    conn.execute("DELETE FROM session_refs WHERE session_key = ? AND seq >= ?", (key, prefix))
    activity = before | after
    if transcript.last_activity:
        activity.add(transcript.last_activity)
    conn.execute(
        "UPDATE sessions SET archived_prefix = ?, turn_count = ?, prune_prefix = NULL,"
        " last_activity = COALESCE(?, last_activity), model = COALESCE(?, model) WHERE key = ?",
        (
            prefix,
            prefix + len(turns) - skip,
            max(activity) if activity else None,
            transcript.model,
            key,
        ),
    )
    return key, prefix, skip

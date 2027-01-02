"""Codex transcript log-tailer: emit per-tool ``app.agent.activity`` heartbeats.

Phase 2 fallback for harnesses that cannot host an in-process gptme plugin hook.
Codex writes rollout transcripts to ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``.
Each line is ``{"timestamp", "type", "payload"}``. A tool call is a
``response_item`` whose ``payload.type`` is ``function_call`` or
``custom_tool_call``; its result is the corresponding ``*_output`` item with
the matching ``call_id``. We pair them, compute a duration, derive a coarse
status from the output, and emit one activity event per call into the
``aw-watcher-agent-activity_<hostname>`` bucket.

The parser (:func:`parse_rollout`) is pure and stdlib-only so it is testable
without a live aw-server or a real Codex session. Emission (:func:`emit_file`)
reuses the vendored :class:`~aw_watcher_agent.client.AWClient` and heartbeats so
adjacent calls of the same tool merge into a single Timeline block.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, cast

from .client import AWClient, Event
from . import core

# Codex marks shell exits as "Process exited with code N" / "exited with code N".
_EXIT_CODE_RE = re.compile(r"(?:exited with code|Exit code:)\s*(-?\d+)")

# How long an unpaired call that precedes a paired one is held back before it
# is emitted as a zero-duration crash orphan. Codex can write a slow call's
# output after a later call's, and the positional cursor never revisits an
# emitted call, so emitting at once would make the 0 ms stub permanent
# (gptme/gptme-contrib#2366, AC1). Past the window it is treated as a genuine
# orphan, so one lost output cannot block the rest of the file forever.
#
# Accepted limit: the window runs from the call's start, so a call that is
# still running after it (with a later call already paired) also becomes a
# stub. The transcript alone cannot tell "slow" from "lost" at that point:
# neither writes anything until an output arrives.
ORPHAN_GRACE = timedelta(minutes=10)


# ---------------------------------------------------------------------------
# Cursor helpers: prevent duplicate emission when tail-codex is re-run on the
# same rollout file (e.g. from a timer). Persist the last accepted call ID,
# 0-based index and timestamp. Legacy cursors hold a function-only ordinal.
# ---------------------------------------------------------------------------


def _cursor_path(rollout_path: Path) -> Path:
    """Path to the cursor state file for a given rollout."""
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", str(rollout_path.absolute()))
    return core.state_dir() / f"cursor-{safe}.json"


def _read_cursor(rollout_path: Path) -> dict[str, Any] | None:
    """Last-emitted cursor for *rollout_path*, or ``None``."""
    path = _cursor_path(rollout_path)
    if not path.exists():
        return None
    try:
        return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return None


def _write_cursor(
    rollout_path: Path,
    last_index: int,
    last_timestamp: str,
    last_call_id: str | None = None,
) -> None:
    """Persist the cursor after emitting activities."""
    path = _cursor_path(rollout_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"last_index": last_index, "last_timestamp": last_timestamp}
    if last_call_id is not None:
        payload["last_call_id"] = last_call_id
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def default_sessions_dir() -> Path:
    """Root of Codex rollout transcripts (honors ``CODEX_HOME``)."""
    base = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    return Path(base) / "sessions"


def _scan_path(sessions_dir: Path, suffix: str) -> Path:
    return _cursor_path(sessions_dir).with_name(f"{_cursor_path(sessions_dir).stem}.scan{suffix}")


def scan_lock(sessions_dir: Path) -> AbstractContextManager[bool]:
    """Let one scan at a time post from ``sessions_dir``."""
    return core.process_lock(_scan_path(sessions_dir, ".lock.sqlite3"))


def begin_scan(sessions_dir: Path) -> list[Path]:
    """Rollouts to process now, oldest write first, recorded as unfinished.

    The first scan takes the most recently written rollout only, so installing the
    watcher does not import the whole history. Later scans take every rollout written
    since the previous one: with two sessions at once, or a new one started before the
    timer fired, the newest file alone would leave the end of the other unposted.
    ``ORPHAN_GRACE`` is added because a call held back by the previous scan can come
    due without another write to its file. That never reaches the rollouts the first
    scan left out, which ``first`` (its time and the one it took) is kept for.

    All of them are saved as unfinished first, so a scan that is killed or loses the
    server is repeated in full. Cursors keep posted calls from being sent again.
    """
    started = time.time()
    record = _scan_path(sessions_dir, ".json")
    since: float | None = None
    unfinished: set[str] = set()
    first: tuple[float, str] = (started, "")
    try:
        state = json.loads(record.read_text(encoding="utf-8"))
        pending, recorded = state["unfinished"], state["first"]
        # A string ``unfinished`` iterates as characters. A short ``first``
        # raises IndexError, which main() does not catch. NaN and Infinity
        # compare false against every mtime, and -Infinity compares true, so
        # the scan would replace the record and drop or backfill what it names.
        if not isinstance(pending, list):
            raise TypeError(f"unfinished is {type(pending).__name__}, not a list")
        if not isinstance(recorded, list) or len(recorded) < 2:
            raise TypeError(f"first is {recorded!r}, not [time, path]")
        since_value, first_time = float(state["since"]), float(recorded[0])
        if not math.isfinite(since_value) or not math.isfinite(first_time):
            raise ValueError(f"since/first time is not finite ({since_value!r}, {first_time!r})")
        since, unfinished = since_value, {str(p) for p in pending}
        first = (first_time, str(recorded[1]))
    except FileNotFoundError:
        pass
    except (ValueError, LookupError, TypeError) as exc:
        # Starting over would drop the rollouts it still has to retry without a word.
        raise ValueError(f"cannot read {record} ({exc!r}); delete it to start over") from exc

    written: list[tuple[float, Path]] = []
    for path in sessions_dir.rglob("rollout-*.jsonl"):
        try:
            written.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    written.sort()
    if since is None:
        due = [path for _, path in written[-1:]]
        first = (started, str(due[0]) if due else "")
    else:
        cutoff = since - ORPHAN_GRACE.total_seconds()
        due = [
            path
            for mtime, path in written
            if str(path) in unfinished
            or (mtime >= cutoff and (mtime >= first[0] or str(path) == first[1]))
        ]
    _write_scan(sessions_dir, started, due, first)
    return due


def finish_scan(sessions_dir: Path, failed: list[Path]) -> None:
    """Keep only ``failed`` as unfinished; the next scan tries those again."""
    state = json.loads(_scan_path(sessions_dir, ".json").read_text(encoding="utf-8"))
    _write_scan(sessions_dir, state["since"], failed, state["first"])


def _write_scan(
    sessions_dir: Path, since: float, unfinished: list[Path], first: tuple[float, str]
) -> None:
    path = _scan_path(sessions_dir, ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"since": since, "unfinished": [str(p) for p in unfinished], "first": first}),
        encoding="utf-8",
    )
    os.replace(tmp, path)


@dataclass
class ToolActivity:
    """One paired Codex tool call: name, coarse status, and wall-clock duration."""

    tool: str
    status: str
    duration_ms: int
    timestamp: str  # ISO 8601 start time of the tool call
    call_id: str
    session_id: str
    paired: bool = True  # False when the matching output is not yet in the transcript.
    call_kind: str = "function_call"  # Internal cursor upgrade metadata, not event data.

    def to_event(self, *, min_duration_s: float = 0.0) -> Event:
        """Build an AW event. ``data`` excludes duration so same-tool/status
        calls merge under heartbeat; the per-call duration drives the block."""
        data = core.activity_data(
            {
                "harness": "codex",
                "session_id": self.session_id,
                "tool": self.tool,
                "status": self.status,
            }
        )
        return Event(
            timestamp=self.timestamp,
            duration=max(self.duration_ms / 1000.0, min_duration_s),
            data=data,
        )


def _result_statuses(value: Any) -> Iterable[str]:
    """Statuses of the exec results in one decoded JSON block.

    Scripts can print any JSON, so only Codex's own result shapes count:
    ``output`` with a ``chunk_id``, or with ``metadata`` in older transcripts.
    Walk is iterative: printed nested lists must not RecursionError the tailer.
    """
    stack: list[Any] = [value]
    while stack:
        value = stack.pop()
        if isinstance(value, list):
            stack.extend(value)
            continue
        if not isinstance(value, dict):
            continue
        # Promise.allSettled wraps each result; a rejected entry is a call that threw.
        if value.get("status") == "fulfilled":
            stack.append(value.get("value"))
            continue
        if value.get("status") == "rejected" and "reason" in value:
            yield "error"
            continue
        metadata = value.get("metadata")
        if "output" not in value or not ("chunk_id" in value or isinstance(metadata, dict)):
            continue
        code = value.get("exit_code")
        if code is None and isinstance(metadata, dict):
            code = metadata.get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool):
            yield "success" if code == 0 else "error"
        elif value.get("session_id") is not None:
            yield "running"


def _status_from_output(output: Any) -> str:
    """Coarse success/error/completed status from a tool call output.

    Codex returns either a string or a list of text blocks. In a list, the first
    block frames the script and later ones hold what it printed, usually one JSON
    exec result each. One failure makes the call an error. A command that is
    still running leaves it "completed": the call returned, its outcome is
    unknown, and the later poll is a separate call.
    """
    statuses: set[str] = set()
    for index, block in enumerate(output if isinstance(output, list) else [output]):
        text = block.get("text") if isinstance(block, dict) else block
        if not isinstance(text, str):
            continue
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, (dict, list)):
            statuses.update(_result_statuses(value))
        elif index == 0:
            # Command output follows "Output:" and may quote any exit message.
            header = re.split(r"^Output:\s*$", text, maxsplit=1, flags=re.MULTILINE)[0]
            match = _EXIT_CODE_RE.search(header)
            if match:
                statuses.add("success" if int(match.group(1)) == 0 else "error")
            elif header.startswith("Script failed"):
                statuses.add("error")
            elif "running with" in header:
                statuses.add("running")
    if "error" in statuses:
        return "error"
    return "success" if statuses == {"success"} else "completed"


def _parse_ts(ts: str) -> datetime | None:
    try:
        # Codex stamps RFC3339 with a trailing 'Z'; fromisoformat wants +00:00.
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    # A naive stamp next to an aware one would make the duration raise.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iter_records(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def parse_rollout(lines: Iterable[str]) -> tuple[str, list[ToolActivity]]:
    """Parse Codex rollout JSONL into ``(session_id, [ToolActivity, ...])``.

    Pairs each function/custom tool call with its matching output variant by
    ``call_id``. A call with no output (crash/truncation) is still emitted with
    a zero duration and ``completed`` status so the Timeline marks that it ran.
    """
    session_id = ""
    # Preserve call order; map call_id -> pending call record.
    pending: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    for rec in _iter_records(lines):
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type")

        if rec.get("type") == "session_meta" and not session_id:
            sid = payload.get("id")
            if isinstance(sid, str):
                session_id = sid
            continue

        if ptype in ("function_call", "custom_tool_call"):
            call_id = payload.get("call_id")
            if not isinstance(call_id, str) or call_id in pending:
                continue
            pending[call_id] = {
                "tool": str(payload.get("name") or "unknown"),
                "start": rec.get("timestamp"),
                "call_kind": ptype,
            }
            order.append(call_id)
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            call_id = payload.get("call_id")
            call = pending.get(call_id) if isinstance(call_id, str) else None
            if call is not None and ptype == f"{call['call_kind']}_output":
                call["end"] = rec.get("timestamp")
                call["status"] = _status_from_output(payload.get("output"))

    activities: list[ToolActivity] = []
    for call_id in order:
        call = pending[call_id]
        start = call.get("start")
        if not isinstance(start, str):
            continue
        duration_ms = 0
        end = call.get("end")
        if isinstance(end, str):
            t0, t1 = _parse_ts(start), _parse_ts(end)
            if t0 and t1:
                duration_ms = max(int((t1 - t0).total_seconds() * 1000), 0)
        activities.append(
            ToolActivity(
                tool=call["tool"],
                status=call.get("status", "completed"),
                duration_ms=duration_ms,
                timestamp=start,
                call_id=call_id,
                session_id=session_id,
                paired="end" in call,
                call_kind=call["call_kind"],
            )
        )
    return session_id, activities


def _copied_call_ids(path: Path, lines: Iterable[str]) -> set[str]:
    """Calls a forked rollout repeats from the session it was forked from.

    Codex starts a fork, and a sub-agent that gets its parent's context, with the
    parent's rows, stamped with the time of the fork. A sub-agent's header says at
    which row its own work starts. Otherwise the copies are the calls whose ``call_id``
    is in the parent's rollout too; if that is gone, they cannot be told apart.
    """
    records = list(_iter_records(lines))
    meta = next((r for r in records if r.get("type") == "session_meta"), {})
    payload = meta.get("payload")
    if not isinstance(payload, dict):
        return set()
    boundary = payload.get("subagent_history_start_ordinal")
    if isinstance(boundary, int) and boundary > 0:
        # Rows carry their number; without one, their position is the same thing.
        return {
            str(r["payload"].get("call_id"))
            for index, r in enumerate(records)
            if isinstance(r.get("payload"), dict)
            and (r["ordinal"] if isinstance(r.get("ordinal"), int) else index) < boundary
        }
    parent_id = payload.get("forked_from_id")
    if not isinstance(parent_id, str) or not re.fullmatch(r"[\w-]+", parent_id):
        return set()
    name = f"rollout-*-{parent_id}.jsonl"
    # The parent is usually from the same day; otherwise look through all of them.
    parents = list(path.parent.glob(name)) or list(default_sessions_dir().rglob(name))
    copied: set[str] = set()
    for parent in parents:
        text = parent.read_text(encoding="utf-8", errors="replace")
        copied.update(a.call_id for a in parse_rollout(text.split("\n"))[1])
    return copied


def emit_file(
    client: AWClient,
    hostname: str,
    path: Path,
    *,
    pulsetime: float = 5.0,
    now: datetime | None = None,
) -> int:
    """Parse one rollout file and emit **new** tool activities since the last run.

    Uses a cursor file (alongside the rollout) to skip previously-emitted
    calls, so timer-driven runs do not duplicate historical heartbeats.
    Calls a fork copied from its parent are passed over: the parent's own rollout
    has them, with their real times.
    Returns the count of activities actually emitted this invocation.

    ``pulsetime`` controls heartbeat merging: consecutive same-tool/same-status
    calls within this many seconds collapse into a single Timeline block.
    """
    cursor = _read_cursor(path)
    last_index = cursor.get("last_index", -1) if cursor else -1

    text = path.read_text(encoding="utf-8", errors="replace")
    # Split on "\n" only: splitlines() also breaks on U+2028/U+0085, which JSON
    # encoders leave unescaped inside strings, and would cut a row in two.
    lines = text.split("\n")
    _, activities = parse_rollout(lines)

    if cursor and last_index >= 0:
        last_call_id = cursor.get("last_call_id")
        if last_call_id is not None:
            last_index = next(
                (
                    index
                    for index, activity in enumerate(activities)
                    if activity.call_id == last_call_id
                ),
                len(activities),
            )
        else:
            # Legacy indices counted function calls only. Map that boundary into
            # the mixed list, skipping historical custom calls without replaying
            # functions already accepted by the server.
            function_positions = [
                index
                for index, activity in enumerate(activities)
                if activity.call_kind == "function_call"
            ]
            last_index = (
                function_positions[last_index]
                if last_index < len(function_positions)
                else len(activities) - 1
            )

    # Only emit calls that are new since the last cursor position.
    new = activities[last_index + 1 :]
    if not new:
        return 0
    copied = _copied_call_ids(path, lines)

    # Stop short of trailing unpaired (in-flight) calls so the cursor never
    # advances past a call whose output hasn't arrived yet.
    last_paired_pos = len(new) - 1
    while last_paired_pos >= 0 and not new[last_paired_pos].paired:
        last_paired_pos -= 1

    # An unpaired call in the middle may still get its output (out-of-order
    # writes): hold it, and everything after it, for ORPHAN_GRACE. Older ones
    # are crash orphans and are emitted with zero duration.
    now = now or datetime.now(timezone.utc)
    cutoff = last_paired_pos + 1
    for pos in range(cutoff):
        if new[pos].paired or new[pos].call_id in copied:
            continue
        started = _parse_ts(new[pos].timestamp)
        if started is not None and now - started < ORPHAN_GRACE:
            cutoff = pos
            break

    to_emit = new[:cutoff]
    if not to_emit:
        return 0

    bucket = core.activity_bucket_id(hostname)
    client.ensure_bucket(bucket, core.ACTIVITY_BUCKET_TYPE, core.CLIENT_NAME, hostname)
    # Checkpoint after each accepted heartbeat: if a later one fails, a re-run
    # must not resend calls the server already stored (older timestamps do not
    # merge, so they would become duplicate events).
    emitted = 0
    for offset, activity in enumerate(to_emit, start=1):
        if activity.call_id not in copied:
            client.heartbeat(bucket, activity.to_event(), pulsetime=pulsetime)
            emitted += 1
        _write_cursor(path, last_index + offset, activity.timestamp, activity.call_id)
    return emitted

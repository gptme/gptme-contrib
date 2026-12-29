"""Request records: what was sent where, and whether the session answered.

One JSON file per request under the state dir. Status moves
``routed`` (decided, waiting for a pick) -> ``sending`` (handed to the session)
-> ``queued`` (in the session's inbox)
or ``started`` (new session) -> ``answered`` (that session ended a turn after
reading it), or ``failed``.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from gptme_session_adapters.inbox import write_json_atomic

from . import config

MARKER = "[session-router request {id}]"


def records_dir() -> Path:
    d = config.state_dir() / "requests"
    d.mkdir(exist_ok=True, mode=0o700)
    return d


def new_id() -> str:
    return "r-" + secrets.token_hex(4)


def marker(rid: str) -> str:
    return MARKER.format(id=rid)


# Status only moves forward: a write that would move a record backwards (an
# answer recorded by the turn-end worker, then a late "queued" from the
# courier) keeps the later status. Equal ranks may replace each other.
STATUS_RANK = {
    "routed": 0,
    "dry-run": 1,
    "sending": 1,
    "queued": 2,
    "started": 2,
    "failed": 2,
    "cancelled": 2,
    "answered": 3,
}


@contextmanager
def _locked(rid: str) -> Iterator[None]:
    """Exclusive per-request lock shared by every writer (CLI, courier path,
    turn-end worker), across processes."""
    fd = os.open(records_dir() / f".{rid}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def update(
    rid: str, *, when: Callable[[dict], bool] | None = None, **changes: object
) -> tuple[dict, dict]:
    """The one way to change an existing request: a locked read-modify-write.
    Returns (before, after). A status change that would move backwards is
    dropped (the other fields still apply). With ``when``, nothing is written
    unless ``when(before)`` holds (checked under the lock)."""
    with _locked(rid):
        before = load(rid) or {"id": rid}
        if when is not None and not when(before):
            return before, before
        after = {**before, **changes}
        new, old = changes.get("status"), before.get("status")
        if isinstance(new, str) and STATUS_RANK.get(new, 0) < STATUS_RANK.get(
            str(old), 0
        ):
            after["status"] = old
        return before, save(after)


def save(rec: dict) -> dict:
    """Write a record as is. Use it to create a request; change an existing
    one with ``update``."""
    rec["updated_at"] = time.time()
    write_json_atomic(records_dir() / f"{rec['id']}.json", rec)
    return rec


def created_at_timestamp(rec: dict) -> float | None:
    val = rec.get("created_at")
    if isinstance(val, int | float) and not isinstance(val, bool):
        try:
            fval = float(val)
        except OverflowError:
            return None
        if math.isfinite(fval):
            return fval
    return None


def load(rid: str) -> dict | None:
    try:
        data = json.loads((records_dir() / f"{rid}.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def all_records() -> list[dict]:
    out = []
    for p in records_dir().glob("r-*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return sorted(
        out,
        key=lambda r: ts if (ts := created_at_timestamp(r)) is not None else 0.0,
        reverse=True,
    )


def pending_for(*, session_id: str | None, pane: str | None) -> list[dict]:
    """Records waiting for an answer from this session (or, for a new session
    whose id was not known yet, from this tmux pane)."""
    out = []
    for r in all_records():
        # "sending": handed to the session, courier not finished yet. A fast
        # answer can arrive (and its turn end fire) before the courier exits.
        if r.get("status") not in ("sending", "queued", "started"):
            continue
        if session_id and r.get("session_id") == session_id:
            out.append(r)
        elif pane and not r.get("session_id") and r.get("tmux_pane") == pane:
            out.append(r)
    return out

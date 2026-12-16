"""Request records: what was sent where, and whether the session answered.

One JSON file per request under the state dir. Status moves
``routed`` (decided, waiting for a pick) -> ``sending`` (handed to the session)
-> ``queued`` (in the session's inbox)
or ``started`` (new session) -> ``answered`` (that session ended a turn after
reading it), or ``failed``.
"""

from __future__ import annotations

import json
import secrets
import time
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


def save(rec: dict) -> dict:
    rec["updated_at"] = time.time()
    write_json_atomic(records_dir() / f"{rec['id']}.json", rec)
    return rec


def load(rid: str) -> dict | None:
    try:
        data: dict = json.loads((records_dir() / f"{rid}.json").read_text())
        return data
    except (OSError, ValueError):
        return None


def all_records() -> list[dict]:
    out = []
    for p in records_dir().glob("r-*.json"):
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r.get("created_at", 0), reverse=True)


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

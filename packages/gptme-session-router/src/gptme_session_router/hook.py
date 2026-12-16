"""Turn-end hook (Claude Code ``Stop``): notice answers to routed requests and
keep the session's card fresh.

``turn_end()`` runs inside every turn end of every session, so it does nothing
but spool the hook payload and start a detached worker; it never fails a turn.
The worker then:

1. for each request still waiting on this session, checks that the session has
   actually read it (the request's marker is in a user record of its
   transcript, delivered as a peer message for existing sessions) and, if so,
   marks it answered and posts a notification with the reply's opening words;
2. refreshes the session's card (debounced; no model call unless it grew).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config

LOCK_STALE_S = 300


def turn_end(stdin_text: str) -> int:
    try:
        if os.environ.get("GPTME_SESSION_ADAPTERS_COURIER"):
            return 0  # our own delivery process
        payload = json.loads(stdin_text or "{}")
        if not payload.get("session_id"):
            return 0
        payload["_tmux"] = os.environ.get("TMUX")
        payload["_tmux_pane"] = os.environ.get("TMUX_PANE")
        # The transcript as of THIS Stop event: the worker runs later, detached,
        # and must judge the turn that ended here, not whatever came after.
        try:
            payload["_transcript_size"] = os.stat(payload["transcript_path"]).st_size
        except (KeyError, TypeError, OSError):
            payload["_transcript_size"] = None
        spool = config.state_dir() / "spool"
        spool.mkdir(exist_ok=True, mode=0o700)
        f = spool / f"{time.time_ns()}-{os.getpid()}.json"
        f.write_text(json.dumps(payload))
        log = open(config.state_dir() / "worker.log", "a")
        subprocess.Popen(
            [sys.executable, "-m", "gptme_session_router", "worker", str(f)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )  # fmt: skip
    except Exception:
        pass
    return 0


def _routed_turn(
    transcript: Path, marker: str, *, peer_only: bool, upto: int
) -> tuple[bool, str]:
    """Whether the turn that ended at the Stop event answered the request.

    Only the first ``upto`` bytes count (the transcript's size when that Stop
    was spooled), so a late worker cannot credit a later, still-running turn.
    Answered means: a user record carrying ``marker`` (a peer delivery, unless
    ``peer_only`` is false) followed by assistant text, both inside the
    snapshot. Returns (answered, that reply's last text)."""
    try:
        with open(transcript, "rb") as f:
            data = f.read(upto)
    except OSError:
        return False, ""
    lines = data.decode("utf8", "replace").split("\n")
    if not data.endswith(b"\n"):
        lines = lines[:-1]  # a record still being written at that moment
    found = False
    reply = ""
    for line in lines:
        if not found and marker not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if not found:
            if d.get("type") == "user" and (
                not peer_only or (d.get("origin") or {}).get("kind") == "peer"
            ):
                found = True
            continue
        if d.get("type") == "assistant":
            for b in (d.get("message") or {}).get("content") or []:
                if (
                    isinstance(b, dict)
                    and b.get("type") == "text"
                    and b.get("text", "").strip()
                ):
                    reply = b["text"].strip()
    return found and bool(reply), reply


def _lock(name: str) -> Path | None:
    p = config.state_dir() / f"{name}.lock"
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        return p
    except FileExistsError:
        try:
            if time.time() - p.stat().st_mtime > LOCK_STALE_S:
                p.unlink()
                return _lock(name)
        except OSError:
            pass
        return None


def _check_answers(
    sid: str,
    transcript: str | None,
    pane: str | None,
    socket: str | None,
    upto: int | None,
) -> None:
    from gptme_session_adapters.live import find_live_session

    from . import actions, records

    if not transcript or upto is None:
        return  # no snapshot of the transcript at this Stop: no evidence
    for rec in records.pending_for(session_id=sid, pane=pane):
        is_new = rec.get("method") == "new-session"
        answered, reply = _routed_turn(
            Path(transcript), records.marker(rec["id"]), peer_only=not is_new, upto=upto
        )
        if not answered:
            continue  # not read, or read by a turn that had not ended at this Stop
        live = find_live_session(session_id=sid, fresh=True)
        before, after = records.update(
            rec["id"],
            # Only the first worker to see the answer records it and notifies.
            when=lambda r: r.get("status") in ("sending", "queued", "started"),
            status="answered",
            answered_at=time.time(),
            session_id=sid,
            reply_excerpt=reply[:500],
            tmux_pane=pane or rec.get("tmux_pane"),
            tmux_socket=socket or rec.get("tmux_socket"),
            tmux_target=(live.tmux_target if live else None) or rec.get("tmux_target"),
        )
        if after is before:
            continue
        name = (live.name if live else None) or after.get("name") or "agent session"
        actions.notify(after, f"{name} answered", reply)


def worker(spool_file: str) -> int:
    from gptme_session_adapters.live import find_live_session

    from . import cards

    path = Path(spool_file)
    try:
        payload = json.loads(path.read_text())
    finally:
        path.unlink(missing_ok=True)
    sid = payload.get("session_id")
    transcript = payload.get("transcript_path")
    pane = payload.get("_tmux_pane")
    socket = (payload.get("_tmux") or "").split(",")[0] or None

    # One worker per session checks answers at a time (a session can run this
    # hook more than once per turn end), so nothing is notified twice.
    turn_lock = _lock(f"turn-{sid}")
    if turn_lock:
        try:
            _check_answers(
                sid, transcript, pane, socket, payload.get("_transcript_size")
            )
        finally:
            turn_lock.unlink(missing_ok=True)

    lock = _lock(f"card-{sid}")
    if lock:
        try:
            live = find_live_session(session_id=sid, fresh=True)
            if live:
                cards.build_card(live)
        finally:
            lock.unlink(missing_ok=True)
    return 0

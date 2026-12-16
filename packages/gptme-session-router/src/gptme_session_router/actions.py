"""Side effects: queue into a session, start a new one, notify, jump."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from gptme_session_adapters.live import find_live_session
from gptme_session_adapters.steer import SteerError, steer_live_session

from . import config, records

HEADER = "Routed from the user's request box (session-router). The user's words:"


def message_for(rec: dict) -> str:
    return f"{HEADER}\n\n{rec['text']}\n\n{records.marker(rec['id'])}"


def tmux_socket() -> str | None:
    env = os.environ.get("TMUX")
    if env:
        return env.split(",")[0]
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "#{socket_path}"],
            capture_output=True, text=True, timeout=5, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None


def _tmux(*args: str, socket: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["tmux", *(["-S", socket] if socket else []), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)


def deliver(rec: dict) -> dict:
    """Queue the request into its chosen session (bound by session id and pid).

    The record is saved as ``sending`` with its target before the message is
    handed over, so the session's turn-end hook can match an answer that
    arrives before the courier returns. Afterwards, an answer the hook already
    recorded is kept."""
    session = find_live_session(session_id=rec["session_id"], fresh=True)
    if session is None:
        rec.update(status="failed", error="the chosen session is no longer running")
        return records.save(rec)
    rec.update(
        status="sending",
        pid=rec.get("pid") or session.pid,
        name=session.name,
        tmux_target=session.tmux_target,
        tmux_pane=session.tmux_pane,
        tmux_socket=rec.get("tmux_socket") or tmux_socket(),
        error=None,
    )
    records.save(rec)
    try:
        res = steer_live_session(
            session.session_id, message_for(rec), expect_pid=rec["pid"]
        )
    except SteerError as e:
        latest = records.load(rec["id"]) or rec
        if latest.get("status") == "answered":
            return latest  # it was delivered after all; the session answered
        latest.update(status="failed", error=str(e))
        return records.save(latest)
    latest = records.load(rec["id"]) or rec
    latest.update(receipt=res.receipt, method=res.method, queued_at=time.time())
    if latest.get("status") == "sending":
        latest["status"] = "queued"
    return records.save(latest)


def start_new(
    rec: dict, *, cwd: str | None = None, tmux_session: str | None = None
) -> dict:
    """Start a new session in a new tmux window with the request as its first prompt."""
    socket = rec.get("tmux_socket") or tmux_socket()
    target = (
        tmux_session or config.NEW_SESSION_TMUX or _current_tmux_session(socket) or ""
    )
    cmd = [*shlex.split(config.NEW_SESSION_CMD), message_for(rec)]
    args = ["new-window", "-d", "-P", "-F", "#{session_name}:#{window_id} #{pane_id}"]
    if target:
        args += ["-t", f"{target}:"]
    args += ["-c", str(Path(cwd or Path.home()).expanduser()), "--", *cmd]
    out = _tmux(*args, socket=socket)
    if out.returncode:
        rec.update(status="failed", error=f"tmux: {out.stderr.strip()[:200]}")
        return records.save(rec)
    win, _, pane = out.stdout.strip().partition(" ")
    rec.update(
        status="started", queued_at=time.time(), session_id=None, tmux_target=win,
        tmux_pane=pane, tmux_socket=socket, method="new-session", error=None,
    )  # fmt: skip
    return records.save(rec)


def _current_tmux_session(socket: str | None) -> str | None:
    out = _tmux("display-message", "-p", "#{client_session}", socket=socket)
    return out.stdout.strip() or None


def jump(rec: dict) -> bool:
    """Switch the tmux client to the request's pane (vtabs's jump when installed)."""
    target, pane, socket = (
        rec.get("tmux_target"),
        rec.get("tmux_pane"),
        rec.get("tmux_socket"),
    )
    if not target or not pane:
        return False
    vtabs = Path.home() / ".tmux" / "vtabs.py"
    if vtabs.exists() and socket:
        done = subprocess.run(
            [sys.executable, str(vtabs), socket, "jump", target, pane],
            capture_output=True, text=True, timeout=10, check=False,
        )  # fmt: skip
        if done.returncode == 0:
            return True
    done = _tmux(
        "switch-client", "-t", target, ";", "select-pane", "-t", pane, socket=socket
    )
    return done.returncode == 0


def cli_path() -> str:
    found = shutil.which("session-router")
    return found or f"{shlex.quote(sys.executable)} -m gptme_session_router"


def notify(rec: dict, title: str, message: str) -> None:
    """A macOS notification; clicking it jumps to the session's pane."""
    notifier = (
        shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"
    )
    subtitle = rec.get("text", "")[:80]
    if Path(notifier).exists():
        cmd = [
            notifier, "-title", title[:80], "-subtitle", subtitle, "-message", message[:240] or "(no text)",
            "-group", rec["id"], "-execute", f"{cli_path()} jump {rec['id']}",
            "-activate", config.TERMINAL_BUNDLE,
        ]  # fmt: skip
    else:  # no click action without terminal-notifier
        script = f"display notification {_osa(message[:240])} with title {_osa(title[:80])} subtitle {_osa(subtitle)}"
        cmd = ["osascript", "-e", script]
    try:
        subprocess.run(cmd, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _osa(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

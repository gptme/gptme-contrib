"""Live agent sessions on this machine, across harnesses.

Discovery (``discovery.py``) finds session *files*; this module answers which of
those sessions are running right now, where they run (tmux pane), and whether
they can take a message (``steerable``). It is read-only.

Supported:

- **Claude Code**: every running ``claude`` process writes
  ``~/.claude/sessions/<pid>.json`` (session id, cwd, status, tmux pane, name,
  messaging socket). A record counts as live while its pid is alive. Sessions
  with a messaging socket accept cross-session messages (see ``steer.py``).

- **Hook-capable harnesses** (Codex 0.177+, anything with Claude-Code-style
  hooks): sessions register themselves through ``inbox.py``'s hook and take
  messages through a hook-drained inbox. Without the hook they are not listed.

Not yet: gptme (``gptme.peers`` lists its own peers), Codex sessions on an
app-server (``thread/loaded/list``), agy, Pi.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

CC_HOME_ENV = "CLAUDE_CONFIG_DIR"

# Claude Code statuses in which a message may be queued: idle (between turns) or
# busy (Claude Code queues it for the next tool boundary; nothing is interrupted).
# Anything else (e.g. a permission prompt) is left alone: a routed message must
# never answer an approval on the user's behalf.
CC_STEERABLE_STATUSES = frozenset({"idle", "busy"})


@dataclass
class LiveSession:
    """A running agent session. ``session_id`` is the stable handle: bind
    choices to it, never to a position in a listing."""

    harness: str
    session_id: str
    pid: int | None = None
    name: str | None = None
    cwd: str | None = None
    status: str | None = None
    kind: str | None = None
    tmux_target: str | None = None  # "session:@window"
    tmux_pane: str | None = None  # "%12"
    transcript_path: str | None = None
    started_at: float | None = None
    updated_at: float | None = None
    steer_method: str | None = None  # e.g. "claude-code-peer"; None = read-only
    address: str | None = field(
        default=None, repr=False
    )  # harness-specific send address

    @property
    def steerable(self) -> bool:
        return self.steer_method is not None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["steerable"] = self.steerable
        return d


def claude_home() -> Path:
    """Claude Code's config dir: ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""
    env = os.environ.get(CC_HOME_ENV)
    return Path(env).expanduser() if env else Path.home() / ".claude"


def _num(value: object) -> float | None:
    return (
        float(value)
        if isinstance(value, int | float) and not isinstance(value, bool)
        else None
    )


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _read_object(path: Path) -> dict | None:
    """A JSON object written by someone else, or None if it is not one: a bad
    file is skipped, never allowed to break listing."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cc_transcript_path(cc_home: Path, session_id: str) -> str | None:
    hits = list((cc_home / "projects").glob(f"*/{session_id}.jsonl"))
    if not hits:
        return None
    return str(max(hits, key=lambda p: p.stat().st_mtime).resolve())


def _ms(value: object) -> float | None:
    return value / 1000 if isinstance(value, int | float) and value > 0 else None


def claude_code_sessions(cc_home: Path | None = None) -> list[LiveSession]:
    """Running Claude Code sessions, from their pid records.

    Headless runs (``claude -p``: entrypoint ``sdk-cli``) and pre-started spare
    background processes are skipped: nobody converses with them.
    """
    cc_home = cc_home or claude_home()
    out: list[LiveSession] = []
    for f in sorted((cc_home / "sessions").glob("*.json")):
        if not f.stem.isdigit():
            continue
        d = _read_object(f)
        if d is None:
            continue
        pid, sid = d.get("pid"), d.get("sessionId")
        if not isinstance(pid, int) or not isinstance(sid, str) or not _pid_alive(pid):
            continue
        if _str(d.get("entrypoint")) == "sdk-cli" or d.get("spare"):
            continue
        tmux = _str(d.get("tmux")) or ""
        target, _, pane = (
            tmux.rpartition(".") if "%" in tmux else (tmux or None, "", None)
        )
        sock = _str(d.get("messagingSocketPath"))
        status = _str(d.get("status"))
        steer = (
            "claude-code-peer"
            if sock and d.get("peerProtocol") and status in CC_STEERABLE_STATUSES
            else None
        )
        out.append(
            LiveSession(
                harness="claude-code",
                session_id=sid,
                pid=pid,
                name=_str(d.get("name")),
                cwd=_str(d.get("cwd")),
                status=status,
                kind=_str(d.get("kind")),
                tmux_target=target or None,
                tmux_pane=pane or None,
                transcript_path=_cc_transcript_path(cc_home, sid),
                started_at=_ms(d.get("startedAt")),
                updated_at=_ms(d.get("statusUpdatedAt") or d.get("updatedAt")),
                steer_method=steer,
                address=f"uds:{sock}" if sock else None,
            )
        )
    return out


def _tmux_window(socket: str | None, pane: str) -> str | None:
    import subprocess

    cmd = [
        "tmux",
        *(["-S", socket] if socket else []),
        "display-message",
        "-p",
        "-t",
        pane,
    ]
    try:
        out = subprocess.run(
            [*cmd, "#{session_name}:#{window_id}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None


def hook_registry_sessions(root: Path | None = None) -> list[LiveSession]:
    """Sessions of hook-capable harnesses (e.g. Codex) that registered
    themselves through ``inbox.py``'s hook. Live while their process is alive;
    messages go through the session's inbox (``hook-inbox``)."""
    from .inbox import state_root

    reg = (root or state_root()) / "registry"
    out: list[LiveSession] = []
    for f in sorted(reg.glob("*/*.json")) if reg.is_dir() else []:
        d = _read_object(f)
        if d is None:
            continue
        pid, sid = d.get("pid"), d.get("session_id")
        if (
            d.get("version", 1) != 1
            or not isinstance(sid, str)
            or not isinstance(pid, int)
            or not _pid_alive(pid)
        ):
            continue
        status = _str(d.get("status"))
        pane = _str(d.get("tmux_pane"))
        out.append(
            LiveSession(
                harness=_str(d.get("harness")) or f.parent.name,
                session_id=sid,
                pid=pid,
                cwd=_str(d.get("cwd")),
                status=status,
                kind="interactive",
                tmux_target=_tmux_window(_str(d.get("tmux_socket")), pane)
                if pane
                else None,
                tmux_pane=pane,
                transcript_path=_str(d.get("transcript_path")),
                started_at=_num(d.get("started_at")),
                updated_at=_num(d.get("updated_at")),
                steer_method="hook-inbox" if status in CC_STEERABLE_STATUSES else None,
            )
        )
    return out


_CACHE: tuple[float, list[LiveSession]] | None = None
_CACHE_TTL = 5.0


def list_live_sessions(*, fresh: bool = False) -> list[LiveSession]:
    """All live sessions we can see, most recently updated first.

    Cached for a few seconds so callers that check many transcripts (e.g.
    capabilities in ``read_transcript``) read the registry once.
    """
    global _CACHE
    now = time.monotonic()
    if not fresh and _CACHE is not None and now - _CACHE[0] < _CACHE_TTL:
        return list(_CACHE[1])
    sessions = claude_code_sessions() + hook_registry_sessions()
    sessions.sort(key=lambda s: s.updated_at or 0, reverse=True)
    _CACHE = (now, sessions)
    return list(sessions)


def find_live_session(
    *,
    session_id: str | None = None,
    transcript_path: str | Path | None = None,
    fresh: bool = True,
) -> LiveSession | None:
    """The live session with this id, or whose transcript is this file."""
    want_path = str(Path(transcript_path).resolve()) if transcript_path else None
    for s in list_live_sessions(fresh=fresh):
        if session_id and s.session_id == session_id:
            return s
        if want_path and s.transcript_path == want_path:
            return s
    return None

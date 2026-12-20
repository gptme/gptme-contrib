"""Live view: which agent sessions are running right now, across harnesses.

``discover`` lists trajectories; this module answers "what is *running*".
Liveness is a live harness process mapped to its session:

1. Claude Code's own registry (``~/.claude/sessions/<pid>.json``),
2. ``--session-id`` / ``--resume`` / ``--session`` in argv,
3. an open trajectory file (``/proc/<pid>/fd``).

Rows are **top-level sessions**. A harness process whose nearest ancestor is
another live agent session is a child (``subagents``), not a new row.
Dispatchers (``run.sh``, runloops, ``timeout``, ``env``) are not agent sessions,
so a ``claude -p`` they start is still top-level. Claude Code ``Agent``-tool
subagents run inside the parent process; they are found through their sidechain
transcripts (``<session-id>/subagents/*.jsonl``) and are active when their own
transcript was written recently. Codex ``spawn_agent`` subagents are threads in
the parent process too; each writes its own rollout whose ``session_meta`` names the
parent thread, and is active on the same recent-write rule.

Stdlib only, no tmux dependency (the tmux pane is a best-effort join point).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .discovery import (
    _get_agy_brain_dir,
    _get_claude_home,
    _get_codex_sessions_dir,
    _get_gptme_logs_dir,
    extract_cc_model,
    find_cc_session_file,
)

#: A transcript written within this many seconds counts as active.
DEFAULT_ACTIVE_WINDOW = 120.0

ACTIVE_HARNESSES = ("claude-code", "codex", "agy", "gptme")

_CLAUDE_ID_FLAGS = ("--session-id",)
_CLAUDE_RESUME_FLAGS = ("--resume", "--session", "-r", "--conversation")
_GPTME_SESSION_FLAGS = ("--name",)  # `-n` is --non-interactive; `-r/--resume` is a flag
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_INTERPRETERS = ("node", "bun")
# Long-lived Codex servers that serve other clients, not a user session.
_CODEX_SERVER_CMDS = frozenset({"app-server", "app-server-daemon", "mcp-server"})


@dataclass
class Proc:
    pid: int
    ppid: int
    argv: list[str]
    start: float | None = None  # epoch seconds


@dataclass
class ActiveSession:
    harness: str
    pid: int
    session_id: str | None = None
    model: str | None = None
    started: str | None = None
    last_write: str | None = None
    cwd: str | None = None
    state: str | None = None
    name: str | None = None
    tmux_pane: str | None = None
    source: str = "argv"  # how the pid was mapped to a session
    subagents: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


# -- process table ------------------------------------------------------------


def _boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _read_proc_table(root: Path = Path("/proc")) -> list[Proc]:
    """Process table from ``/proc`` (exact argv), falling back to ``ps``."""
    if not (root / "self" / "cmdline").exists():
        return _read_ps_table()
    btime = _boot_time()
    try:
        ticks = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        ticks = 100
    procs: list[Proc] = []
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = [
                a
                for a in (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
                if a
            ]
            # `comm` is raw, 16-byte-truncated process data and can be cut
            # mid-character; strict decoding would raise UnicodeDecodeError
            # (a ValueError, not an OSError) and abort the whole listing.
            stat = (entry / "stat").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if not argv:
            continue
        # comm may contain spaces/parens: fields after the last ')'
        rest = stat[stat.rfind(")") + 2 :].split()
        try:
            ppid = int(rest[1])
            start = btime + int(rest[19]) / ticks if btime is not None else None
        except (IndexError, ValueError):
            continue
        procs.append(Proc(int(entry.name), ppid, argv, start))
    return procs


class ProcessTableError(RuntimeError):
    """Raised when the process table cannot be read (no /proc, and ``ps`` failed)."""


class WaitingPatternError(ValueError):
    """Raised when a ``--waiting-pattern`` / env regex does not compile."""


def _parse_etime(value: str) -> int:
    """Parse BSD/macOS ``etime`` (``[[dd-]hh:]mm:ss``) into elapsed seconds."""
    days = 0
    rest = value.strip()
    if "-" in rest:
        day_s, rest = rest.split("-", 1)
        days = int(day_s)
    parts = rest.split(":")
    if len(parts) == 2:
        hours, minutes, seconds = 0, int(parts[0]), int(parts[1])
    elif len(parts) == 3:
        hours, minutes, seconds = int(parts[0]), int(parts[1]), int(parts[2])
    else:
        raise ValueError(f"unrecognized etime: {value!r}")
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _parse_ps_rows(out: str, now: float, elapsed_kind: str) -> list[Proc]:
    procs: list[Proc] = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid == 0:
            continue  # BSD/macOS kernel_task; pid 0/ppid 0 is a cycle, not a process
        try:
            elapsed = int(parts[2]) if elapsed_kind == "etimes" else _parse_etime(parts[2])
            procs.append(Proc(pid, int(parts[1]), parts[3].split(), now - elapsed))
        except ValueError:
            continue
    return procs


def _read_ps_table() -> list[Proc]:
    """Fallback process table for hosts without ``/proc`` (macOS, BSD).

    Linux procps-ng understands ``etimes`` (seconds). BSD/macOS ``ps`` only
    has ``etime`` (``[[dd-]hh:]mm:ss``). Try both; if neither produces a
    table, raise so the CLI does not silently report ``sessions: 0``.
    """
    now = time.time()
    errors: list[str] = []
    for kind in ("etimes", "etime"):
        try:
            result = subprocess.run(
                ["ps", "-eo", f"pid=,ppid=,{kind}=,args="],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{kind}: {exc}")
            continue
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip().splitlines()
            errors.append(f"{kind}: {err[0] if err else f'exit {result.returncode}'}")
            continue
        procs = _parse_ps_rows(result.stdout, now, kind)
        if procs:
            return procs
        errors.append(f"{kind}: empty table")
    raise ProcessTableError("could not read process table via ps (" + "; ".join(errors) + ")")


# -- harness classification ---------------------------------------------------


def _is_interpreter(exe: str) -> bool:
    return exe.startswith("python") or exe in _INTERPRETERS


#: Interpreter flags that consume the next argv token as their value. Without
#: skipping the value, `python3 -W ignore /usr/bin/gptme` reads "ignore" as the
#: script and the session is missed.
_INTERPRETER_VALUE_FLAGS = ("-W", "-X", "-Q", "--check-hash-based-pycs")


def _harness_token_index(argv: list[str]) -> int:
    """Index of the harness binary/script in *argv*, or 0 if none is found."""
    if not argv:
        return 0
    exe = os.path.basename(argv[0])
    if not (exe.startswith("python") or exe in ("node", "uv", "bun")):
        return 0
    # Inline-code flags take arbitrary code, not a script: `python3 -c gptme`
    # and `node -e codex` must not be read as harness sessions.
    inline = ("-c",) if exe.startswith("python") else ("-e", "--eval", "-p", "--print")
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in inline or (a.startswith("-c") and len(a) > 2 and "-c" in inline):
            return 0
        if a == "-m":
            return i + 1 if i + 1 < len(argv) else 0
        if a in _INTERPRETER_VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return i
    return 0


def classify_harness(argv: list[str]) -> str | None:
    """Return the harness a process *is* (not merely mentions), or ``None``."""
    if not argv:
        return None
    exe = os.path.basename(argv[0])
    if exe == "uv":  # `uv run gptme ...` is a wrapper only when it resolves to a tool
        return None
    # `python /path/to/bin/gptme ...`, `node /path/to/claude ...`, `python -m gptme`
    token = _harness_token_index(argv)
    if token:
        exe = os.path.basename(argv[token])
    rest = argv[token + 1 :]
    if exe == "claude":
        # `claude mcp serve` is a long-lived MCP server, not a session.
        return None if rest[:2] == ["mcp", "serve"] else "claude-code"
    if exe == "codex":
        # app-server / daemon / mcp-server serve other clients; not a session.
        return None if rest and rest[0] in _CODEX_SERVER_CMDS else "codex"
    if exe == "agy":
        return "agy"
    if exe == "gptme":
        return "gptme"
    return None


def _flag_value(argv: list[str], flags: tuple[str, ...]) -> str | None:
    # Skip the interpreter prefix (`python3 -m gptme`) so `-m` is not `--model`.
    args = argv[_harness_token_index(argv) :]
    for i, a in enumerate(args):
        for f in flags:
            if a == f and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(f + "="):
                return a.split("=", 1)[1]
    return None


def _session_id_from_argv(argv: list[str], harness: str) -> str | None:
    if harness == "gptme":
        return _flag_value(argv, _GPTME_SESSION_FLAGS)
    # `--session-id` names the session being written; resume flags name its
    # source. A fork (`--resume A --fork-session --session-id B`) is B, so the
    # id flag must win over the resume flags.
    sid = _flag_value(argv, _CLAUDE_ID_FLAGS) or _flag_value(argv, _CLAUDE_RESUME_FLAGS)
    if sid and not _UUID_RE.fullmatch(sid) and harness == "claude-code":
        return None  # `--resume <title>` / `--resume` with a picker
    return sid


def _is_shim_reexec(parent: Proc, child: Proc) -> bool:
    """True when *child* is the native-binary re-exec of an interpreter wrapper.

    ``node /path/to/codex exec`` → ``codex exec`` is one session. A parent that
    is itself a harness process spawning another (``python3 -m gptme ...``)
    is a subagent, not a shim.
    """
    if not parent.argv or not child.argv:
        return False
    parent_exe = os.path.basename(parent.argv[0])
    child_exe = os.path.basename(child.argv[0])
    if not _is_interpreter(parent_exe) or _is_interpreter(child_exe):
        return False
    p_idx = _harness_token_index(parent.argv)
    c_idx = _harness_token_index(child.argv)
    p_token = os.path.basename(parent.argv[p_idx])
    if p_token != child_exe:
        return False
    return parent.argv[p_idx + 1 :] == child.argv[c_idx + 1 :]


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mtime(path: Path | None) -> float | None:
    try:
        return path.stat().st_mtime if path else None
    except OSError:
        return None


# -- per-harness session mapping ---------------------------------------------


def _locked_gptme_conversations(pid: int) -> list[Path]:
    """``conversation.jsonl`` of each gptme log dir whose ``.lock`` *pid* holds open.

    gptme keeps ``<logdir>/.lock`` open while a conversation is loaded, but opens
    ``conversation.jsonl`` only to append, and the log root follows the process's
    own ``GPTME_LOGS_HOME``. The lock finds the conversation in both cases.
    """
    out: list[Path] = []
    try:
        fds = list(Path(f"/proc/{pid}/fd").iterdir())
    except OSError:
        return out
    for fd in fds:
        try:
            target = Path(os.readlink(fd))
        except OSError:
            continue
        conv = target.parent / "conversation.jsonl"
        if target.name == ".lock" and conv not in out and conv.is_file():
            out.append(conv)
    return out


def _is_gptme_server(argv: list[str]) -> bool:
    """``gptme-server serve``: one process hosting many chats, not itself a session."""
    if not argv:
        return False
    token = _harness_token_index(argv)
    return os.path.basename(argv[token]) == "gptme-server" and argv[token + 1 : token + 2] == [
        "serve"
    ]


def _gptme_server_chats(proc: Proc, window: float, now: float) -> list[ActiveSession]:
    """One row per chat a ``gptme-server`` wrote within *window* seconds.

    The server holds a lock for every loaded chat, including ones idle for hours,
    so the lock alone is not activity; the conversation's last write is.
    """
    rows: list[ActiveSession] = []
    model = _flag_value(proc.argv, ("--model", "-m"))
    for conv in _locked_gptme_conversations(proc.pid):
        mt = _mtime(conv)
        if mt is None or now - mt > window:
            continue
        rows.append(
            ActiveSession(
                harness="gptme",
                pid=proc.pid,
                session_id=conv.parent.name,
                model=model,
                started=_iso(proc.start),
                last_write=_iso(mt),
                cwd=_cwd_of(proc.pid),
                name="gptme-server",
                source="gptme-server",
            )
        )
    return rows


def _cc_registry(pid: int) -> dict[str, Any]:
    home = _get_claude_home() or Path.home() / ".claude"
    try:
        data = json.loads((home / "sessions" / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("pid") == pid else {}


def _open_trajectory(pid: int, roots: list[Path], suffix: str = ".jsonl") -> Path | None:
    """First open ``*<suffix>`` fd of *pid* under one of *roots* (Linux only)."""
    # /proc fd targets are canonical; env-derived roots may still be symlinks.
    resolved_roots = [root.resolve() for root in roots]
    try:
        fds = list(Path(f"/proc/{pid}/fd").iterdir())
    except OSError:
        return None
    for fd in fds:
        try:
            target = Path(os.readlink(fd)).resolve()
        except OSError:
            continue
        if target.suffix == suffix and any(root in target.parents for root in resolved_roots):
            return target
    return None


_AGY_CONVERSATION_RE = re.compile(r"conversation (" + _UUID_RE.pattern + r")")


def _agy_conversation(log: Path) -> str | None:
    """Conversation id an agy CLI log names last.

    agy holds ``~/.gemini/antigravity-cli/log/cli-<ts>.log`` open for the whole
    run and logs ``Created conversation <uuid>`` (or ``found conversation``
    on resume); it keeps no fd on its transcript, so the log is the join.
    """
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return None
    ids = _AGY_CONVERSATION_RE.findall(text)
    return ids[-1] if ids else None


def _cwd_of(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _describe(
    proc: Proc, harness: str, traj_pid: int | None = None
) -> tuple[ActiveSession, Path | None]:
    row = ActiveSession(
        harness=harness, pid=proc.pid, started=_iso(proc.start), cwd=_cwd_of(proc.pid)
    )
    sid = _session_id_from_argv(proc.argv, harness)
    model = _flag_value(proc.argv, ("--model", "-m"))
    traj: Path | None = None
    # Native re-exec child (`codex exec`) holds the open rollout fd; the
    # node wrapper row does not.
    lookup_pid = proc.pid if traj_pid is None else traj_pid

    if harness == "claude-code":
        # A wrapper row is kept while the native child owns the registry entry.
        reg = _cc_registry(lookup_pid)
        if reg.get("sessionId"):
            sid, row.source = reg["sessionId"], "claude-registry"
            row.state, row.name = reg.get("status"), reg.get("name")
            row.cwd = reg.get("cwd") or row.cwd
            if isinstance(reg.get("startedAt"), (int, float)):
                row.started = _iso(reg["startedAt"] / 1000)
        if sid:
            traj = find_cc_session_file(sid)
            if model is None and traj is not None:
                model = extract_cc_model(traj)
    elif harness == "codex":
        traj = _open_trajectory(lookup_pid, [_get_codex_sessions_dir()])
        # Subagents run as threads in the same process and hold their own
        # rollout open, so the first fd may be a child's: use its parent.
        traj = _codex_root_rollout(traj)
        if traj is not None:
            row.source = "open-trajectory"
            if not sid:
                m = _UUID_RE.search(traj.stem)
                sid = m.group(0) if m else traj.stem
    elif harness == "agy":
        brain = _get_agy_brain_dir()
        log = _open_trajectory(lookup_pid, [brain.parent / "log"], suffix=".log")
        # argv ids come from loose flag matching: `agy --resume -p hi` yields "-p"
        # and `--conversation /x` an absolute path. Only a UUID names a conversation.
        if sid and not _UUID_RE.fullmatch(sid):
            sid = None
        if not sid and log is not None:
            sid = _agy_conversation(log)
            if sid:
                row.source = "agy-log"
        if sid:
            candidate = brain / sid / ".system_generated" / "logs" / "transcript.jsonl"
            traj = candidate if candidate.exists() else None
    elif harness == "gptme":
        traj = _open_trajectory(lookup_pid, [_get_gptme_logs_dir()])
        if traj is not None:
            row.source = "open-trajectory"
        else:
            locked = _locked_gptme_conversations(lookup_pid)
            # Only claim a conversation that is unambiguously this run's: the one
            # ``--name`` points at, else the sole lock. Another one's last write
            # would make an idle run look active.
            if sid:
                traj = next((c for c in locked if c.parent.name == sid), None)
            elif len(locked) == 1:
                traj = locked[0]
            if traj is not None:
                row.source = "conversation-lock"
        if traj is not None:
            sid = sid or traj.parent.name
    row.session_id, row.model = sid, model
    row.last_write = _iso(_mtime(traj))
    return row, traj


def _codex_thread_meta(path: Path) -> dict[str, Any]:
    """``session_meta`` payload from the first line of a Codex rollout, or ``{}``."""
    try:
        with path.open(encoding="utf-8") as fh:
            first = json.loads(fh.readline())
    except (OSError, ValueError):
        return {}
    payload = first.get("payload") if isinstance(first, dict) else None
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        return {}
    return payload if isinstance(payload, dict) else {}


def _codex_parent_id(meta: dict[str, Any]) -> str | None:
    """Parent thread id when *meta* describes a spawned subagent thread."""
    source = meta.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) and parent else None


_CODEX_STAMP_RE = re.compile(r"^rollout-(\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d)-")


def _codex_rollouts(pattern: str = "rollout-*.jsonl", since: Path | None = None) -> list[Path]:
    """Codex rollouts under the sessions dir, across its ``YYYY/MM/DD`` partitions.

    Codex files a thread under the day it was created, so a parent that crossed
    midnight before spawning, or a resumed older session, lives in a different
    directory from its children. *since* drops rollouts created before that
    one (a child is always created after its parent).
    """
    floor = _CODEX_STAMP_RE.match(since.name) if since is not None else None
    try:
        files = list(_get_codex_sessions_dir().rglob(pattern))
    except OSError:
        return []
    if floor is None:
        return files
    return [f for f in files if (m := _CODEX_STAMP_RE.match(f.name)) is None or m[1] >= floor[1]]


def _codex_root_rollout(traj: Path | None) -> Path | None:
    """Walk from a subagent rollout to its top-level thread's rollout."""
    seen: set[Path] = set()
    while traj is not None and traj not in seen:
        seen.add(traj)
        parent = _codex_parent_id(_codex_thread_meta(traj))
        if parent is None:
            return traj
        pattern = f"rollout-*{parent}.jsonl"
        found = _codex_rollouts(pattern) or list(traj.parent.glob(pattern))
        if not found:
            return traj
        # A resumed thread can have a rollout in several partitions: the newest is live.
        traj = max(sorted(found), key=lambda f: _mtime(f) or 0.0)
    return traj


def _active_codex_subagents(traj: Path | None, window: float, now: float) -> list[dict[str, Any]]:
    """Codex subagent threads of the session at *traj* written within *window* seconds.

    Codex runs spawned agents in-process; each writes its own rollout whose
    ``session_meta`` names the parent thread. Descendants at any depth count.
    """
    if traj is None:
        return []
    root = _codex_thread_meta(traj).get("id")
    if not isinstance(root, str):
        m = _UUID_RE.search(traj.stem)
        root = m.group(0) if m else None
    if root is None:
        return []
    parents: dict[str, str] = {}
    mtimes: dict[str, float] = {}
    # Children may sit in a later day's directory than the root rollout.
    # A resumed thread owns several rollouts; its children date from the first.
    first = min([traj, *_codex_rollouts(f"rollout-*{root}.jsonl")], key=lambda f: f.name)
    for f in sorted(_codex_rollouts(since=first)):
        mt = _mtime(f)
        if f == traj or mt is None:
            continue
        meta = _codex_thread_meta(f)
        tid, parent = meta.get("id"), _codex_parent_id(meta)
        if isinstance(tid, str) and parent:
            # Record every edge: an intermediate subagent blocked on its worker
            # writes nothing, yet the worker's ancestry still runs through it.
            parents[tid] = parent
            if now - mt <= window:
                mtimes[tid] = mt
    out: list[dict[str, Any]] = []
    for tid in mtimes:
        cur, seen = tid, set()
        while cur in parents and cur not in seen:
            seen.add(cur)
            cur = parents[cur]
        if cur == root:
            out.append(
                {"id": tid, "kind": "subagent", "last_write": _iso(mtimes[tid]), "active": True}
            )
    return sorted(out, key=lambda s: s["id"])


def short_session_id(session_id: str) -> str:
    """Text-view id: UUIDs keep the familiar 8-char prefix, log names stay whole."""
    return session_id[:8] if _UUID_RE.fullmatch(session_id) else session_id


def _active_cc_subagents(traj: Path | None, window: float, now: float) -> list[dict[str, Any]]:
    """Claude Code sidechains of the session at *traj* written within *window* seconds."""
    if traj is None:
        return []
    sub_dir = traj.parent / traj.stem / "subagents"
    out: list[dict[str, Any]] = []
    try:
        files = list(sub_dir.glob("*.jsonl"))
    except OSError:
        return []
    for f in files:
        mt = _mtime(f)
        if mt is None or now - mt > window:
            continue
        out.append({"id": f.stem, "kind": "subagent", "last_write": _iso(mt), "active": True})
    return sorted(out, key=lambda s: s["id"])


# -- tmux join (best effort) --------------------------------------------------


def _tmux_panes() -> dict[int, str]:
    if not shutil.which("tmux"):
        return {}
    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    panes = {}
    for line in out.splitlines():
        pid, _, pane = line.partition(" ")
        if pid.isdigit() and pane:
            panes[int(pid)] = pane
    return panes


# -- public API ---------------------------------------------------------------


@dataclass
class ActiveReport:
    sessions: list[ActiveSession]
    waiting: list[dict[str, Any]]

    @property
    def subagent_count(self) -> int:
        return sum(len(s.subagents) for s in self.sessions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions": [s.to_dict() for s in self.sessions],
            "waiting": self.waiting,
            "counts": {"sessions": len(self.sessions), "active_subagents": self.subagent_count},
        }


def _whitespace_tokens(tokens: list[str]) -> list[str]:
    return [word for token in tokens for word in token.split()]


def _scanner_pids(by_pid: dict[int, Proc], scanner_pid: int) -> set[int]:
    """PIDs the waiting scan must not report: the scanner and its launch wrappers.

    The scanner itself is always excluded. An ancestor is excluded only when it
    is a wrapper around the scanner invocation (``sh -c "gptme-sessions active
    ..."``, ``uv run``, ``timeout``), recognised by its command line carrying the
    scanner command and arguments as complete tokens. Any other ancestor
    is a real process that merely launched the scan, e.g. a queued dispatcher
    measuring its own queue, and still counts as waiting.
    """
    excluded = {scanner_pid}
    scanner = by_pid.get(scanner_pid)
    own_raw: list[str] = []
    own_command: list[str] = []
    if scanner is not None and scanner.argv:
        own_raw = scanner.argv[_harness_token_index(scanner.argv) :]
        own_raw = [os.path.basename(own_raw[0]), *own_raw[1:]]
        own_command = _whitespace_tokens(own_raw)

    # A lexed shell script keeps quoted arguments whole, so the scanner
    # executable must stand alone as a command word (a quoted probe string
    # that merely contains it is not an invocation). Only the arguments after
    # it are compared word by word, because `ps` splits the scanner's own.
    def runs_scanner(command: list[str]) -> bool:
        return any(
            os.path.basename(command[i]) == own_raw[0]
            and _whitespace_tokens(command[i + 1 :])[: len(own_command) - 1] == own_command[1:]
            for i in range(len(command))
        )

    seen = {scanner_pid}
    cur = scanner.ppid if scanner is not None else None
    while cur is not None and cur not in seen:
        seen.add(cur)
        proc = by_pid.get(cur)
        if proc is None:
            break
        commands: list[list[str]] = []
        if proc.argv and os.path.basename(proc.argv[0]) in ("sh", "bash", "dash", "zsh"):
            # Shell -c stores the entire invocation in one argv token. Preserve
            # quoting (including waiting regexes with spaces) when unpacking it.
            i = 1
            while i < len(proc.argv):
                arg = proc.argv[i]
                if arg == "--" or not arg.startswith(("-", "+")):
                    break
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
                    # /proc keeps the script as one token; the `ps` fallback has
                    # already split it on whitespace, so also try the re-joined tail.
                    scripts = (
                        {proc.argv[i + 1], " ".join(proc.argv[i + 1 :])}
                        if i + 1 < len(proc.argv)
                        else set()
                    )
                    for script in scripts:
                        try:
                            lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
                            lexer.whitespace_split = True
                            commands.append(list(lexer))
                        except ValueError:
                            pass
                    break
                # `-o NAME` / `-O NAME` (and `+o`/`+O`, combined like `-eo`) take a
                # separate value token that must not end the option scan.
                i += 2 if re.fullmatch(r"[-+][a-zA-Z]*[oO]", arg) else 1
        # A plain wrapper (`uv run`, `timeout`) ends with the scanner command. An
        # argument that merely embeds it (`dispatch.py --probe 'gptme-sessions
        # active'`) is a dispatcher, so the raw argv must END with the scanner
        # command, and only a ps-split argv (no token holds whitespace) is
        # compared word by word.
        argv_own = own_command if not any(re.search(r"\s", t) for t in proc.argv) else own_raw
        wrapper = bool(argv_own) and len(proc.argv) >= len(argv_own)
        if wrapper:
            tail = proc.argv[len(proc.argv) - len(argv_own) :]
            wrapper = [os.path.basename(tail[0]), *tail[1:]] == argv_own
        if wrapper or (own_raw and any(runs_scanner(command) for command in commands)):
            excluded.add(cur)
        cur = proc.ppid
    return excluded


def find_active_sessions(
    harnesses: tuple[str, ...] | None = None,
    window: float = DEFAULT_ACTIVE_WINDOW,
    waiting_patterns: tuple[str, ...] = (),
    procs: list[Proc] | None = None,
    now: float | None = None,
) -> ActiveReport:
    """Scan the process table and return top-level live sessions.

    *waiting_patterns* are regexes matched against the command line of
    non-session processes; matches are reported in ``waiting`` (queued or
    slot-waiting dispatches), never counted as sessions.
    """
    procs = _read_proc_table() if procs is None else procs
    now = time.time() if now is None else now
    by_pid = {p.pid: p for p in procs}
    kind = {p.pid: classify_harness(p.argv) for p in procs}

    def agent_ancestor(pid: int) -> int | None:
        # Seed with the starting pid: a ppid cycle that re-enters it, or a
        # self-parented pid (pid == ppid, which some namespaces report), must
        # terminate here rather than return the process as its own ancestor.
        seen: set[int] = {pid}
        cur = by_pid.get(pid)
        while cur is not None:
            ppid = cur.ppid
            if ppid == 0 or ppid in seen:
                return None
            if kind.get(ppid):
                return ppid
            seen.add(ppid)
            cur = by_pid.get(ppid)
        return None

    def is_shim(pid: int) -> bool:
        parent = agent_ancestor(pid)
        child = by_pid.get(pid)
        if parent is None or child is None:
            return False
        return (
            kind.get(parent) == kind.get(pid)
            and child.ppid == parent
            and _is_shim_reexec(by_pid[parent], child)
        )

    def kept_agent_ancestor(pid: int) -> int | None:
        """Nearest non-shim agent ancestor that itself survives the harness filter."""
        seen: set[int] = set()
        cur = pid
        while cur not in seen:
            seen.add(cur)
            parent = agent_ancestor(cur)
            if parent is None:
                return None
            if not is_shim(parent) and (not harnesses or kind.get(parent) in harnesses):
                return parent
            cur = parent
        return None

    def top_row_pid(pid: int) -> int | None:
        """Nearest kept (non-shim) agent ancestor that became a top-level row."""
        seen: set[int] = set()
        cur = pid
        while cur not in seen:
            seen.add(cur)
            parent = agent_ancestor(cur)
            if parent is None:
                return None
            if parent in rows:
                return parent
            cur = parent
        return None

    def traj_lookup_pid(proc: Proc) -> int | None:
        shim = next((c for c in procs if c.ppid == proc.pid and is_shim(c.pid)), None)
        return None if shim is None else shim.pid

    rows: dict[int, tuple[ActiveSession, Path | None]] = {}
    for p in procs:
        harness = kind[p.pid]
        if not harness or is_shim(p.pid):
            continue
        if harnesses and harness not in harnesses:
            continue
        # Nest only under an ancestor that is also in this result. A claude
        # reviewer under a codex parent must still appear when the user asks
        # `--harness claude-code` (the parent is filtered out, so this is the row).
        if kept_agent_ancestor(p.pid) is not None:
            continue
        rows[p.pid] = _describe(p, harness, traj_pid=traj_lookup_pid(p))

    panes = _tmux_panes()
    nested: dict[int, list[Proc]] = {}
    for p in procs:
        harness = kind[p.pid]
        if not harness or p.pid in rows or is_shim(p.pid):
            continue
        top = top_row_pid(p.pid)
        if top is None:
            continue
        nested.setdefault(top, []).append(p)

    for pid, (row, traj) in rows.items():
        sid = pid
        seen_pane: set[int] = set()
        while sid in by_pid and sid not in panes and sid not in seen_pane:
            seen_pane.add(sid)
            sid = by_pid[sid].ppid
        row.tmux_pane = panes.get(sid)
        if row.harness == "claude-code":
            row.subagents.extend(_active_cc_subagents(traj, window, now))
        elif row.harness == "codex":
            row.subagents.extend(_active_codex_subagents(traj, window, now))
        for child in nested.get(pid, []):
            ch = kind[child.pid]
            if ch is None:
                continue
            desc, child_traj = _describe(child, ch, traj_pid=traj_lookup_pid(child))
            row.subagents.append(
                {
                    "id": desc.session_id or f"pid:{child.pid}",
                    "kind": "process",
                    "harness": ch,
                    "pid": child.pid,
                    "last_write": desc.last_write,
                    "active": True,
                }
            )
            # A nested claude reviewer's own Agent-tool sidechains are live
            # work too; count them regardless of the --harness filter.
            if ch == "claude-code":
                row.subagents.extend(_active_cc_subagents(child_traj, window, now))
            elif ch == "codex":
                row.subagents.extend(_active_codex_subagents(child_traj, window, now))

    scanner_pids = _scanner_pids(by_pid, os.getpid())

    waiting = []
    if waiting_patterns:
        regexes = []
        for pattern in waiting_patterns:
            try:
                regexes.append(re.compile(pattern))
            except re.error as exc:
                raise WaitingPatternError(f"invalid waiting-pattern {pattern!r}: {exc}") from exc
        for p in procs:
            if kind[p.pid] or p.pid in scanner_pids:
                continue
            cmd = " ".join(p.argv)
            if any(r.search(cmd) for r in regexes):
                waiting.append({"pid": p.pid, "started": _iso(p.start), "cmd": cmd[:200]})

    sessions = [r for r, _ in rows.values()]
    if not harnesses or "gptme" in harnesses:
        for p in procs:
            if _is_gptme_server(p.argv):
                sessions.extend(_gptme_server_chats(p, window, now))
    ordered = sorted(sessions, key=lambda r: (r.started or "", r.pid, r.session_id or ""))
    return ActiveReport(ordered, waiting)

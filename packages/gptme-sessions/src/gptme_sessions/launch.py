"""Direct agent launch ledger and process wrapper.

Records verifiable launch evidence at execution time without retaining raw
``argv``, prompts, or environment variables.  Each wrapped invocation appends a
``start`` row before spawning the child process and an ``end`` row after it
exits (or fails to start) to a local JSONL ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .lineage import host_name

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

LAUNCH_SCHEMA_VERSION = 1
LAUNCH_LEDGER_ENV = "GPTME_SESSIONS_LAUNCH_LEDGER"
LAUNCH_ID_ENV = "GPTME_SESSIONS_LAUNCH_ID"
LAUNCH_FINGERPRINT_ENV = "GPTME_SESSIONS_LAUNCH_FINGERPRINT"
CALLER_HARNESS_ENV = "GPTME_SESSIONS_CALLER_HARNESS"
CALLER_SESSION_ID_ENV = "GPTME_SESSIONS_CALLER_SESSION_ID"

_HARNESS_BINARIES: dict[str, str] = {
    "claude": "claude-code",
    "codex": "codex",
    "gptme": "gptme",
    "grok": "grok",
    "grok-build": "grok",
    "pi": "pi",
    "agy": "agy",
    "copilot": "copilot-cli",
}

# Caller session environment variables per harness, checked in priority order.
# AGENT_PARENT_SESSION_ID / BOB_PARENT_SESSION_ID are intentionally excluded:
# they represent dispatch causality, not spawn lineage.
_CALLER_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("CLAUDE_CODE_SESSION_ID", "claude-code"),
    ("CC_SESSION_ID", "claude-code"),
    ("GPTME_SESSION_ID", "gptme"),
    ("CODEX_THREAD_ID", "codex"),
    ("GROK_BUILD_SESSION_ID", "grok"),
)


@dataclass(frozen=True)
class CommandMetadata:
    """Safe, non-sensitive metadata extracted from a launch command."""

    child_harness: str | None = None
    child_session_id: str | None = None
    persistence_off: bool = False


def default_ledger_path() -> Path:
    """Return the default path for the local launch JSONL ledger."""
    override = os.environ.get(LAUNCH_LEDGER_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "gptme-sessions" / "launches.jsonl"


def detect_caller(env: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    """Detect ``(caller_harness, caller_session_id)`` from the environment."""
    source = os.environ if env is None else env
    explicit_harness = source.get(CALLER_HARNESS_ENV, "").strip() or None
    explicit_sid = source.get(CALLER_SESSION_ID_ENV, "").strip() or None
    if explicit_harness or explicit_sid:
        return explicit_harness, explicit_sid
    for var_name, harness in _CALLER_ENV_VARS:
        val = source.get(var_name, "").strip()
        if val:
            return harness, val
    return None, None


def _unwrap_nested_launch(cmd: Sequence[str]) -> tuple[str, ...]:
    """Strip leading ``gptme-sessions launch ... --`` wrappers to find the inner command."""
    items = tuple(cmd)
    while len(items) >= 3:
        exe = Path(items[0]).name
        if exe == "gptme-sessions" and items[1] == "launch":
            if "--" in items[2:]:
                sep_idx = items.index("--", 2)
                inner = items[sep_idx + 1 :]
                if inner:
                    items = inner
                    continue
        break
    return items


def command_fingerprint(cmd: Sequence[str]) -> str:
    """Return a non-reversible fingerprint of the target command for nesting dedup."""
    unwrapped = _unwrap_nested_launch(cmd)
    payload = "\0".join(unwrapped).encode("utf-8", errors="surrogateescape")
    return hashlib.sha256(payload).hexdigest()[:16]


def _extract_flag_value(args: Sequence[str], flag: str) -> str | None:
    """Extract the value of ``--flag VAL`` or ``--flag=VAL`` without touching other args."""
    prefix = f"{flag}="
    for idx, arg in enumerate(args):
        if arg == "--":
            break
        if arg == flag and idx + 1 < len(args):
            val = args[idx + 1].strip()
            return val or None
        if arg.startswith(prefix):
            val = arg[len(prefix) :].strip()
            return val or None
    return None


def inspect_command(cmd: Sequence[str]) -> CommandMetadata:
    """Extract child harness, explicit session ID, and persistence flag from *cmd*.

    Only inspects the executable basename and known flag names; never retains
    raw argv or prompt text.
    """
    unwrapped = _unwrap_nested_launch(cmd)
    if not unwrapped:
        return CommandMetadata()

    exe = Path(unwrapped[0]).name
    harness = _HARNESS_BINARIES.get(exe)
    rest = unwrapped[1:]

    child_sid: str | None = None
    persistence_off = False

    if harness == "claude-code":
        child_sid = _extract_flag_value(rest, "--session-id")
        persistence_off = "--no-session-persistence" in rest
    elif harness == "codex":
        persistence_off = "--ephemeral" in rest
    elif harness == "gptme":
        child_sid = _extract_flag_value(rest, "--name") or _extract_flag_value(rest, "-n")
        persistence_off = "--no-persist" in rest

    return CommandMetadata(
        child_harness=harness,
        child_session_id=child_sid,
        persistence_off=persistence_off,
    )


def append_launch_event(path: Path, event: Mapping[str, Any]) -> None:
    """Append a single launch event JSON line to *path* safely."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(event), sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.write(line)
            handle.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_launch_events(path: Path) -> list[dict[str, Any]]:
    """Read launch events from a JSONL ledger, skipping blank or malformed lines."""
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
    return events


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _exec_child(cmd: Sequence[str], env: Mapping[str, str]) -> tuple[int, str, str | None]:
    """Run *cmd* as a real child process.

    Returns ``(exit_code_for_caller, status, error_name)``.
    """
    try:
        proc = subprocess.run(list(cmd), env=dict(env), check=False)
    except FileNotFoundError:
        return 127, "failed", "FileNotFoundError"
    except PermissionError:
        return 126, "failed", "PermissionError"
    except OSError as exc:
        return 1, "failed", type(exc).__name__
    status = "ok" if proc.returncode == 0 else "nonzero"
    return proc.returncode, status, None


def run_launch(
    cmd: Sequence[str],
    *,
    ledger_path: Path | None = None,
    host: str | None = None,
    caller_harness: str | None = None,
    caller_session_id: str | None = None,
    child_harness: str | None = None,
    child_session_id: str | None = None,
    persistence_off: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Execute *cmd* while recording start/end launch events in the ledger.

    If an outer ``gptme-sessions launch`` wrapper already recorded the same
    command (matching ``GPTME_SESSIONS_LAUNCH_ID`` and command fingerprint),
    this call passes through without writing duplicate ledger rows.
    """
    if not cmd:
        raise ValueError("command must not be empty")

    base_env = dict(os.environ if env is None else env)
    fp = command_fingerprint(cmd)

    # Nested wrapper around the same command: pass through without double-counting.
    if base_env.get(LAUNCH_ID_ENV) and base_env.get(LAUNCH_FINGERPRINT_ENV) == fp:
        exit_code, _, _ = _exec_child(cmd, base_env)
        return exit_code

    target_ledger = ledger_path if ledger_path is not None else default_ledger_path()
    detected_caller_harness, detected_caller_sid = detect_caller(base_env)
    meta = inspect_command(cmd)

    launch_id = uuid.uuid4().hex
    resolved_host = (host or "").strip() or host_name()
    resolved_caller_harness = (
        caller_harness if caller_harness is not None else detected_caller_harness
    )
    resolved_caller_sid = (
        caller_session_id if caller_session_id is not None else detected_caller_sid
    )
    resolved_child_harness = child_harness if child_harness is not None else meta.child_harness
    resolved_child_sid = child_session_id if child_session_id is not None else meta.child_session_id
    resolved_persistence_off = (
        persistence_off if persistence_off is not None else meta.persistence_off
    )

    common: dict[str, Any] = {
        "schema_version": LAUNCH_SCHEMA_VERSION,
        "launch_id": launch_id,
        "host": resolved_host,
        "caller_harness": resolved_caller_harness,
        "caller_session_id": resolved_caller_sid,
        "child_harness": resolved_child_harness,
        "child_session_id": resolved_child_sid,
        "persistence_off": resolved_persistence_off,
    }

    append_launch_event(
        target_ledger,
        {
            **common,
            "event": "start",
            "ts": _utc_now_iso(),
        },
    )

    child_env = dict(base_env)
    child_env[LAUNCH_ID_ENV] = launch_id
    child_env[LAUNCH_FINGERPRINT_ENV] = fp

    exit_code, status, error_name = _exec_child(cmd, child_env)

    append_launch_event(
        target_ledger,
        {
            **common,
            "event": "end",
            "ts": _utc_now_iso(),
            "exit_code": None if status == "failed" else exit_code,
            "status": status,
            "error": error_name,
        },
    )
    return exit_code

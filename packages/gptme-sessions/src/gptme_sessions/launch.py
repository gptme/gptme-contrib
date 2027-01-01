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
import re
import shlex
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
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
LAUNCH_CHILD_HARNESS_ENV = "GPTME_SESSIONS_LAUNCH_CHILD_HARNESS"
CALLER_HARNESS_ENV = "GPTME_SESSIONS_CALLER_HARNESS"
CALLER_SESSION_ID_ENV = "GPTME_SESSIONS_CALLER_SESSION_ID"

LAUNCH_GRACE_ENV = "GPTME_SESSIONS_LAUNCH_GRACE_S"
_DEFAULT_TERMINATE_GRACE_S = 10.0
_MIN_TERMINATE_GRACE_S = 0.01
# Session IDs are recorded only when they look like an identifier, so free text is
# dropped. Options are not parsed: another option's value that is itself exactly
# ``--session-id=<uuid>`` is still read as the ID. Telling them apart would need
# every CLI's option table, and an unlisted flag would then lose real IDs.
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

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
    # Set only when an agent harness was found behind ``ssh HOST``: the host the
    # child runs on, which is not the host the wrapper runs on.
    target_host: str | None = None


def default_ledger_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the default path for the local launch JSONL ledger (from *env*, else ``os.environ``)."""
    env = os.environ if env is None else env
    override = env.get(LAUNCH_LEDGER_ENV)
    if override:
        return Path(override).expanduser()
    base = env.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "gptme-sessions" / "launches.jsonl"


def process_ancestry_harnesses() -> tuple[str, ...]:
    """Return harnesses of this process's ancestors, nearest first (Linux ``/proc`` only).

    Only the executable basename (and, for interpreter-run harnesses, the script
    basename) is inspected; nothing from argv is retained.
    """
    harnesses: list[str] = []
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1:
            break
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            stat_fields = (
                Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            )
        except (OSError, IndexError):
            break
        argv = [a.decode("utf-8", errors="replace") for a in raw.split(b"\0") if a]
        for arg in argv[:2]:
            harness = _HARNESS_BINARIES.get(Path(arg).name)
            if harness:
                harnesses.append(harness)
                break
        try:
            pid = int(stat_fields[1])  # field 4 overall: ppid
        except (ValueError, IndexError):
            break
    return tuple(harnesses)


def detect_caller(
    env: Mapping[str, str] | None = None,
    *,
    ancestry: Sequence[str] = (),
) -> tuple[str | None, str | None]:
    """Detect ``(caller_harness, caller_session_id)`` from the environment.

    Session variables are inherited down the whole process tree, so several
    harnesses' variables can be set at once. The innermost harness wins:
    an explicit override, then *ancestry* (nearest ancestor harness first, the
    direct evidence), then the harness a parent ``gptme-sessions launch``
    recorded for its child (the fallback where ``/proc`` is unavailable), and
    only then the fixed ``_CALLER_ENV_VARS`` priority order.
    """
    source = os.environ if env is None else env
    explicit_harness = source.get(CALLER_HARNESS_ENV, "").strip() or None
    explicit_sid = source.get(CALLER_SESSION_ID_ENV, "").strip() or None
    if explicit_harness or explicit_sid:
        return explicit_harness, explicit_sid
    preferred = [h for h in (*ancestry, source.get(LAUNCH_CHILD_HARNESS_ENV, "").strip()) if h]
    for wanted in preferred:
        for var_name, harness in _CALLER_ENV_VARS:
            if harness != wanted:
                continue
            val = source.get(var_name, "").strip()
            if val:
                return harness, val
    for var_name, harness in _CALLER_ENV_VARS:
        val = source.get(var_name, "").strip()
        if val:
            return harness, val
    return None, None


_LAUNCH_VALUE_OPTIONS = frozenset(
    {
        "--ledger",
        "--host",
        "--caller-harness",
        "--caller-session-id",
        "--child-harness",
        "--child-session-id",
    }
)
_LAUNCH_FLAG_OPTIONS = {"--no-persistence": "persistence_off", "--only-agents": "only_agents"}


def _parse_launch_wrapper(
    args: Sequence[str],
) -> tuple[tuple[str, ...], dict[str, str | bool]]:
    """Parse the tokens after ``launch`` the way Click does for ``launch_command``.

    Returns ``(command, overrides)``. Own options are consumed, the first ``--``
    is consumed, and every other token (before or after ``--``) is part of the
    command. *overrides* holds the explicitly passed metadata options, keyed by
    ``run_launch`` parameter name.
    """
    positional: list[str] = []
    overrides: dict[str, str | bool] = {}
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            positional.extend(args[idx + 1 :])
            break
        name, eq, inline = arg.partition("=")
        if name in _LAUNCH_VALUE_OPTIONS:
            if eq:
                overrides[name[2:].replace("-", "_")] = inline
                idx += 1
            else:
                if idx + 1 < len(args):
                    overrides[name[2:].replace("-", "_")] = args[idx + 1]
                idx += 2
            continue
        if arg in _LAUNCH_FLAG_OPTIONS:
            overrides[_LAUNCH_FLAG_OPTIONS[arg]] = True
            idx += 1
            continue
        positional.append(arg)
        idx += 1
    return tuple(positional), overrides


def _unwrap_nested_launch(cmd: Sequence[str]) -> tuple[str, ...]:
    """Strip leading ``gptme-sessions launch ...`` wrappers to find the inner command."""
    return _unwrap_with_overrides(cmd)[0]


def _launch_subcommand_index(items: Sequence[str]) -> int | None:
    """Index of ``launch`` in ``gptme-sessions [--sessions-dir DIR] launch ...``, else None."""
    if not items or Path(items[0]).name != "gptme-sessions":
        return None
    idx = 1
    if idx < len(items):
        if items[idx] == "--sessions-dir":  # group option; value is the next token
            idx += 2
        elif items[idx].startswith("--sessions-dir="):
            idx += 1
    if idx < len(items) and items[idx] == "launch":
        return idx
    return None


def _unwrap_with_overrides(
    cmd: Sequence[str],
) -> tuple[tuple[str, ...], dict[str, str | bool]]:
    items = tuple(cmd)
    overrides: dict[str, str | bool] = {}
    while len(items) >= 3:
        launch_idx = _launch_subcommand_index(items)
        if launch_idx is not None:
            inner, found = _parse_launch_wrapper(items[launch_idx + 1 :])
            if inner:
                # An outer wrapper's explicit option beats an inner one's.
                overrides = {**found, **overrides}
                items = inner
                continue
        break
    return items, overrides


def nested_launch_overrides(cmd: Sequence[str]) -> dict[str, str | bool]:
    """Metadata options passed to ``gptme-sessions launch`` wrappers inside *cmd*.

    The outermost wrapper records the only ledger row for a nested launch, so it
    must honor the options its inner wrappers were given.
    """
    return _unwrap_with_overrides(cmd)[1]


def command_fingerprint(cmd: Sequence[str]) -> str:
    """Return a non-reversible fingerprint of the target command for nesting dedup."""
    unwrapped = _unwrap_nested_launch(cmd)
    payload = "\0".join(unwrapped).encode("utf-8", errors="surrogateescape")
    return hashlib.sha256(payload).hexdigest()[:16]


def _extract_flag_value(
    args: Sequence[str], flag: str, valid: re.Pattern[str] | None = None
) -> str | None:
    """Extract the value of ``--flag VAL`` or ``--flag=VAL`` without touching other args.

    A value that does not match *valid* is dropped rather than recorded.
    """
    prefix = f"{flag}="
    for idx, arg in enumerate(args):
        if arg == "--":
            break
        val = None
        if arg == flag and idx + 1 < len(args):
            val = args[idx + 1].strip()
        elif arg.startswith(prefix):
            val = arg[len(prefix) :].strip()
        else:
            continue
        if val and (valid is None or valid.match(val)):
            return val
    return None


# ssh options that take a value as the next token (or attached: ``-p2222``).
_SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _split_ssh(args: Sequence[str]) -> tuple[str | None, tuple[str, ...]]:
    """Split ``ssh [options] [user@]host [command ...]`` into ``(host, remote command)``.

    The host is returned as written (minus ``user@``): the caller decides whether
    it is safe to record. Returns ``(None, ())`` when there is no host. The remote command is the
    tokens after the host; a single token holding spaces is split like the remote
    shell would. Nothing here is recorded except the host name.
    """
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            idx += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        letters = arg[1:]
        idx += 1
        for pos, ch in enumerate(letters):
            if ch in _SSH_VALUE_OPTIONS:
                if pos == len(letters) - 1:
                    idx += 1  # value is the next token
                break  # otherwise the rest of the token is the value
    if idx >= len(args):
        return None, ()
    host = args[idx].rpartition("@")[2]
    remote = tuple(args[idx + 1 :])
    if len(remote) == 1 and " " in remote[0]:
        try:
            remote = tuple(shlex.split(remote[0]))
        except ValueError:
            remote = ()
    return host, remote


# Commands that run the command given after their own arguments, with the options
# that take a separate value: (short letters, long names, operands before the command).
_PREFIX_COMMANDS: dict[str, tuple[str, frozenset[str], int]] = {
    "env": ("uCP", frozenset({"--unset", "--chdir"}), 0),
    "nice": ("n", frozenset({"--adjustment"}), 0),
    "nohup": ("", frozenset(), 0),
    "setsid": ("", frozenset(), 0),
    "timeout": ("ks", frozenset({"--kill-after", "--signal"}), 1),
}


def _split_prefix_command(name: str, args: Sequence[str]) -> tuple[str, ...]:
    """Command that the prefix command *name* runs with *args*, or ``()``.

    ``env -S STRING`` isn't read: it holds a command line of its own.
    """
    short_values, long_values, operands = _PREFIX_COMMANDS[name]
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            idx += 1
            break
        if not arg.startswith("-"):
            break
        idx += 1
        if arg.startswith("--"):
            if name == "env" and arg.startswith("--split-string"):
                return ()
            if arg in long_values:
                idx += 1  # value is the next token
            continue
        for pos, ch in enumerate(arg[1:], start=1):
            if name == "env" and ch == "S":
                return ()
            if ch in short_values:
                if pos == len(arg) - 1:
                    idx += 1  # value is the next token
                break  # otherwise the rest of the token is the value
    if name == "env":
        while idx < len(args) and "=" in args[idx]:
            idx += 1
    return tuple(args[idx + operands :])


def inspect_command(cmd: Sequence[str]) -> CommandMetadata:
    """Extract child harness, explicit session ID, and persistence flag from *cmd*.

    Looks behind ``ssh HOST`` and prefix commands such as ``nohup`` or ``env``.
    Only inspects the executable basename and known flag names; never retains
    raw argv or prompt text.
    """
    unwrapped = _unwrap_nested_launch(cmd)
    if not unwrapped:
        return CommandMetadata()

    exe = Path(unwrapped[0]).name
    if exe == "ssh":
        host, remote = _split_ssh(unwrapped[1:])
        remote_meta = inspect_command(remote) if host and remote else CommandMetadata()
        if remote_meta.child_harness is None:
            return CommandMetadata()
        # An unusual destination (IPv6, ssh:// URL) is still an agent launch; only
        # the host name is dropped so free text never reaches the ledger.
        return CommandMetadata(
            child_harness=remote_meta.child_harness,
            child_session_id=remote_meta.child_session_id,
            persistence_off=remote_meta.persistence_off,
            target_host=host if host and _SSH_HOST_RE.match(host) else None,
        )
    if exe in _PREFIX_COMMANDS:
        inner = _split_prefix_command(exe, unwrapped[1:])
        # A ``gptme-sessions launch`` in there records the agent. Naming it here too
        # would count it twice; without --only-agents this row just names no agent.
        if _launch_subcommand_index(inner) is not None:
            return CommandMetadata()
        return inspect_command(inner)
    harness = _HARNESS_BINARIES.get(exe)
    rest = unwrapped[1:]
    if "--" in rest:  # after the terminator, args are positional (e.g. the prompt)
        rest = rest[: rest.index("--")]

    child_sid: str | None = None
    persistence_off = False

    if harness == "claude-code":
        child_sid = _extract_flag_value(rest, "--session-id", _UUID_RE)
        persistence_off = "--no-session-persistence" in rest
    elif harness == "codex":
        persistence_off = "--ephemeral" in rest
    elif harness == "gptme":
        child_sid = _extract_flag_value(rest, "--name", _NAME_RE) or _extract_flag_value(
            rest, "-n", _NAME_RE
        )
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


def read_launch_events(
    path: Path,
    *,
    missing_ok: bool = True,
    on_invalid: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Read JSON objects, skipping blank, malformed and non-object lines.

    Call ``on_invalid`` once per discarded nonblank line for index skip accounting.
    """
    if missing_ok and not path.exists():
        return []
    events: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (ValueError, RecursionError):  # JSON syntax, integer or nesting limits
                if on_invalid is not None:
                    on_invalid()
                continue
            if isinstance(obj, dict):
                events.append(obj)
            elif on_invalid is not None:
                on_invalid()
    return events


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _exec_child(
    cmd: Sequence[str], env: Mapping[str, str], grace_s: float = _DEFAULT_TERMINATE_GRACE_S
) -> tuple[int, str, str | None]:
    """Run *cmd* as a real child process.

    Returns ``(exit_code_for_caller, status, error_name)``. A child killed by
    signal N yields shell-convention exit code ``128 + N`` and status
    ``"signaled"`` (``error`` names the signal); a negative ``returncode``
    is never passed through.

    On SIGTERM to the wrapper the child gets SIGTERM and a grace period before
    SIGKILL, so a nested wrapper can clean up its own child. Ctrl-C is the
    child's to handle, see :func:`_exec_child_recording`.
    Each nesting level halves the grace period (see :func:`_grace_for`), so an
    inner wrapper always finishes its own SIGKILL before its parent's deadline.
    """
    # The child stays in our process group on purpose: a new session/group would
    # detach it from the controlling terminal, so interactive agents (claude,
    # codex) would stop on SIGTTIN. Only the direct child is signalled; its own
    # workers are the child's to clean up, as with ``env``/``nice``/``timeout --foreground``.
    try:
        proc = subprocess.Popen(list(cmd), env=dict(env))
    except FileNotFoundError:
        return 127, "failed", "FileNotFoundError"
    except PermissionError:
        return 126, "failed", "PermissionError"
    except OSError as exc:
        return 1, "failed", type(exc).__name__
    try:
        returncode = proc.wait()
    except BaseException:
        proc.terminate()
        try:
            proc.wait(timeout=grace_s)
        except BaseException:
            # Grace expired, or a second signal arrived mid-cleanup: either way
            # the child must not outlive us.
            proc.kill()
            proc.wait()
        raise
    if returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"SIG{-returncode}"
        return 128 - returncode, "signaled", name
    status = "ok" if returncode == 0 else "nonzero"
    return returncode, status, None


class _Terminated(BaseException):
    """Raised from the SIGTERM handler so ``subprocess.run`` kills the child and unwinds."""


def _grace_for(env: Mapping[str, str]) -> float:
    """This wrapper's terminate grace, inherited (already halved) from an outer wrapper."""
    try:
        return max(float(env[LAUNCH_GRACE_ENV]), _MIN_TERMINATE_GRACE_S)
    except (KeyError, ValueError):
        return _DEFAULT_TERMINATE_GRACE_S


def _exec_child_recording(
    cmd: Sequence[str], env: Mapping[str, str], grace_s: float = _DEFAULT_TERMINATE_GRACE_S
) -> tuple[int, str, str | None]:
    """Like :func:`_exec_child`, but SIGTERM yields an ``"interrupted"`` result.

    Turning SIGTERM into an exception (main thread only) lets ``_exec_child``
    terminate the child instead of orphaning it, and lets the caller still
    write an ``end`` row.

    Ctrl-C reaches the child directly, as part of the same foreground process
    group, and an interactive agent uses it to cancel one turn. So the wrapper
    does nothing on SIGINT and reports how the child really ended.
    """
    previous = None
    previous_int = None
    if threading.current_thread() is threading.main_thread():
        fired = False

        def _on_term(signum: int, frame: Any) -> None:
            # One-shot: a repeat SIGTERM during child cleanup must not unwind it.
            nonlocal fired
            if fired:
                return
            fired = True
            raise _Terminated

        previous = signal.signal(signal.SIGTERM, _on_term)
        if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
            # A handler, not SIG_IGN: the child would inherit SIG_IGN.
            previous_int = signal.signal(signal.SIGINT, lambda signum, frame: None)
    try:
        return _exec_child(cmd, env, grace_s)
    except _Terminated:
        return 143, "interrupted", "SIGTERM"
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        if previous_int is not None:
            signal.signal(signal.SIGINT, previous_int)


def _first_set(*values: Any) -> Any:
    """First value that is not ``None`` (an explicit empty string still counts)."""
    return next((v for v in values if v is not None), None)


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
    only_agents: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    """Execute *cmd* while recording start/end launch events in the ledger.

    If an outer ``gptme-sessions launch`` wrapper already recorded the same
    command (matching ``GPTME_SESSIONS_LAUNCH_ID`` and command fingerprint),
    this call passes through without writing duplicate ledger rows.

    With *only_agents*, a command that is not a known agent harness (directly, or
    behind ``ssh HOST`` or a prefix command such as ``nohup``) and was given no ``child_harness`` runs without a ledger
    row, so a caller can wrap every command it starts and keep only agent launches.
    """
    if not cmd:
        raise ValueError("command must not be empty")

    base_env = dict(os.environ if env is None else env)
    fp = command_fingerprint(cmd)

    # Nested wrapper around the same command: pass through without double-counting.
    if base_env.get(LAUNCH_ID_ENV) and base_env.get(LAUNCH_FINGERPRINT_ENV) == fp:
        grace = _grace_for(base_env)
        passthrough_env = dict(base_env)
        passthrough_env[LAUNCH_GRACE_ENV] = str(max(grace / 2, _MIN_TERMINATE_GRACE_S))
        if _unwrap_nested_launch(cmd) == tuple(cmd):
            # Final target: its own descendants launch as new launches.
            del passthrough_env[LAUNCH_ID_ENV], passthrough_env[LAUNCH_FINGERPRINT_ENV]
        exit_code, _, _ = _exec_child_recording(cmd, passthrough_env, grace)
        return exit_code

    detected_caller_harness, detected_caller_sid = detect_caller(
        base_env, ancestry=process_ancestry_harnesses() if env is None else ()
    )
    meta = inspect_command(cmd)
    nested = nested_launch_overrides(cmd)
    nested_ledger = nested.get("ledger")
    if ledger_path is not None:
        target_ledger = ledger_path
    elif isinstance(nested_ledger, str) and nested_ledger:
        target_ledger = Path(nested_ledger)
    else:
        target_ledger = default_ledger_path(base_env)

    launch_id = uuid.uuid4().hex
    resolved_host = (
        (host or "").strip() or str(nested.get("host") or "") or meta.target_host or host_name()
    )
    resolved_caller_harness = _first_set(
        caller_harness, nested.get("caller_harness"), detected_caller_harness
    )
    resolved_caller_sid = _first_set(
        caller_session_id, nested.get("caller_session_id"), detected_caller_sid
    )
    resolved_child_harness = _first_set(
        child_harness, nested.get("child_harness"), meta.child_harness
    )
    resolved_child_sid = _first_set(
        child_session_id, nested.get("child_session_id"), meta.child_session_id
    )
    if (only_agents or nested.get("only_agents")) and not resolved_child_harness:
        grace = _grace_for(base_env)
        passthrough_env = dict(base_env)
        passthrough_env[LAUNCH_GRACE_ENV] = str(max(grace / 2, _MIN_TERMINATE_GRACE_S))
        exit_code, _, _ = _exec_child_recording(cmd, passthrough_env, grace)
        return exit_code
    resolved_persistence_off = _first_set(
        persistence_off, nested.get("persistence_off"), meta.persistence_off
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

    try:
        append_launch_event(
            target_ledger,
            {
                **common,
                "event": "start",
                "ts": _utc_now_iso(),
            },
        )
    except OSError as exc:
        # Bookkeeping must not stop the wrapped command from running.
        print(
            f"gptme-sessions launch: could not write start row to {target_ledger}: {exc}",
            file=sys.stderr,
        )

    child_env = dict(base_env)
    child_env[LAUNCH_ID_ENV] = launch_id
    # Arm dedup only when this command is itself a wrapper around ``fp``'s command:
    # then the nested wrapper is the same launch. Otherwise a later descendant
    # running an identical argv is a separate launch and must be recorded.
    if _unwrap_nested_launch(cmd) != tuple(cmd):
        child_env[LAUNCH_FINGERPRINT_ENV] = fp
    else:
        child_env.pop(LAUNCH_FINGERPRINT_ENV, None)
    if resolved_child_harness:
        child_env[LAUNCH_CHILD_HARNESS_ENV] = resolved_child_harness
    else:
        child_env.pop(LAUNCH_CHILD_HARNESS_ENV, None)

    grace = _grace_for(base_env)
    child_env[LAUNCH_GRACE_ENV] = str(max(grace / 2, _MIN_TERMINATE_GRACE_S))

    exit_code, status, error_name = _exec_child_recording(cmd, child_env, grace)

    try:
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
    except OSError as exc:
        # Bookkeeping must not replace the child's real exit status.
        print(
            f"gptme-sessions launch: could not write end row to {target_ledger}: {exc}",
            file=sys.stderr,
        )
    return exit_code

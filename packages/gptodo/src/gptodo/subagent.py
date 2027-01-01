"""Sub-agent spawning and management for gptodo.

Enables Claude Code-style sub-agent spawning via gptme subprocesses.
Supports both foreground and background (tmux) execution.

Implements Issue #255: "winning combination" multi-agent collaboration.

Session data stored in state/sessions/ directory (gitignored).
"""

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, get_args

from gptodo._auth import DEFAULT_MAX_BYTES, is_auth_death

logger = logging.getLogger(__name__)

# Directory for session state files
SESSIONS_DIR = "state/sessions"

SessionStatus = Literal["running", "completed", "failed", "auth_failed", "killed"]
SESSION_STATUSES: tuple[str, ...] = get_args(SessionStatus)
# Terminal statuses are eligible for cleanup-sessions once older than the cutoff.
TERMINAL_SESSION_STATUSES: frozenset[str] = frozenset(
    status for status in SESSION_STATUSES if status != "running"
)

# 401 / auth-death retry policy for the ``claude`` backend foreground path.
# A transient CC 401 (OAuth blip) is usually self-healing; one retry after a
# short backoff recovers the vast majority of cases without burning the attempt.
_AUTH_RETRY_BACKOFF_SECS = 5
_AUTH_RETRY_MAX = 1


@dataclass
class AgentSession:
    """Represents a sub-agent session."""

    session_id: str
    task_id: str
    agent_type: Literal["general", "explore", "plan", "execute"]
    backend: Literal["gptme", "claude", "codex"]
    started: str
    status: SessionStatus
    tmux_session: str | None = None
    output_file: str | None = None
    error: str | None = None
    completed_at: str | None = None


def get_sessions_dir(workspace: Path | None = None) -> Path:
    """Get the sessions directory, creating if needed."""
    if workspace is None:
        workspace = Path.cwd()
    sessions_dir = workspace / SESSIONS_DIR
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return sessions_dir


def _write_private(path: Path, text: str) -> None:
    """Write a new file that only the current user can read."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def load_session(session_id: str, workspace: Path | None = None) -> AgentSession | None:
    """Load a session by ID."""
    sessions_dir = get_sessions_dir(workspace)
    session_file = sessions_dir / f"{session_id}.json"

    if not session_file.exists():
        return None

    try:
        data = json.loads(session_file.read_text(encoding="utf-8"))
        return AgentSession(**data)
    except (json.JSONDecodeError, TypeError) as e:
        logger.error(f"Error loading session {session_id}: {e}")
        return None


def save_session(session: AgentSession, workspace: Path | None = None) -> Path:
    """Save a session to disk."""
    sessions_dir = get_sessions_dir(workspace)
    session_file = sessions_dir / f"{session.session_id}.json"
    session_file.write_text(json.dumps(asdict(session), indent=2), encoding="utf-8")
    return session_file


def list_sessions(workspace: Path | None = None, status: str | None = None) -> list[AgentSession]:
    """List all sessions, optionally filtered by status."""
    sessions_dir = get_sessions_dir(workspace)
    sessions = []

    for session_file in sessions_dir.glob("*.json"):
        session = load_session(session_file.stem, workspace)
        if session:
            if status is None or session.status == status:
                sessions.append(session)

    # Sort by start time, newest first
    sessions.sort(key=lambda s: s.started, reverse=True)
    return sessions


#: The protocol for workspaces that don't bring their own.
_COORDINATION_PROMPT = Path(__file__).parent / "coordination-prompt.md"


class CoordinationUnavailable(FileNotFoundError):
    """Coordination was asked for, but its command isn't installed."""


def _setup_coordination(
    workspace: Path,
    coordination_db: str | None = None,
) -> tuple[str, str, str, str]:
    """Set up coordination for a spawned agent.

    Uses the workspace's own protocol (``packages/coordination``) if it has one,
    else the one in this package, which needs the gptme-coordination command.
    Generates a unique agent ID and announces presence.

    Args:
        workspace: Working directory (repo root)
        coordination_db: Explicit DB path, or None to auto-detect

    Returns:
        Tuple of (agent_id, db_path, system_prompt_path, coordination command)

    Raises:
        CoordinationUnavailable: If the coordination command isn't installed
    """
    system_prompt = workspace / "packages" / "coordination" / "agent-system-prompt.md"
    command = "coordination"
    if not system_prompt.exists():
        system_prompt = _COORDINATION_PROMPT
        command = "gptme-coordination"
        if shutil.which(command) is None:
            raise CoordinationUnavailable(
                f"--coordination needs the {command} command. Install it with: "
                'uv tool install "git+https://github.com/gptme/gptme-contrib'
                '#subdirectory=packages/gptme-coordination"'
            )

    # Auto-detect DB path
    if coordination_db:
        db_path = coordination_db
    else:
        db_path = str(workspace / "state" / "coordination" / "coord.db")

    # Ensure DB directory exists
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    # Generate agent ID
    agent_id = f"agent_{uuid.uuid4().hex[:8]}"

    # Pre-announce on coordination bus (best-effort)
    try:
        env = os.environ.copy()
        env["COORDINATION_DB"] = db_path
        subprocess.run(
            [command, "announce", agent_id],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            cwd=str(workspace),
        )
    except Exception:
        logger.warning("Could not announce agent on coordination bus")

    return agent_id, db_path, str(system_prompt), command


AGENT_TYPE_INSTRUCTIONS: dict[str, str] = {
    "general": "",
    "explore": (
        "Mode: explore (read-only). Investigate the codebase and gather information "
        "without modifying files or committing changes. Report your findings clearly."
    ),
    "plan": (
        "Mode: plan (read-only). Analyze the task and produce a concrete implementation "
        "plan without modifying files or committing changes."
    ),
    "execute": (
        "Mode: execute. Implement the requested changes, verify them with tests, "
        "and summarize what you changed."
    ),
}


#: Prompt note for read-only modes that also take part in coordination. Claude's
#: plan mode makes the agent decline state-changing Bash commands, which would
#: silently drop it off the coordination bus.
_COORDINATION_READONLY_NOTE = (
    "Read-only mode note: the `{command}` CLI is the agent bus, not a file "
    "edit — it writes only to the coordination database. Running `{command}` "
    "commands is allowed, including announce, claim, complete, inbox, and status; "
    "all other work stays read-only."
)


def _claude_permission_args(agent_type: str, coordination: str | None = None) -> list[str]:
    """Return Claude CLI permission flags appropriate for agent_type.

    Read-only modes run under plan mode instead of --dangerously-skip-permissions.
    With coordination enabled they also need its CLI (the command's name in
    *coordination*) allowed explicitly: plan mode makes the agent decline
    write-looking Bash commands, and announce/claim/complete are how a spawned
    agent appears on the bus at all.
    """
    if agent_type in ("plan", "explore"):
        args = ["--permission-mode", "plan"]
        if coordination:
            args += ["--allowedTools", f"Bash({coordination} *)"]
        return args
    return ["--dangerously-skip-permissions"]


def spawn_agent(
    task_id: str,
    prompt: str,
    agent_type: Literal["general", "explore", "plan", "execute"] = "general",
    backend: Literal["gptme", "claude", "codex"] = "gptme",
    background: bool = False,
    workspace: Path | None = None,
    timeout: int = 3000,
    model: str | None = None,
    clear_keys: bool | None = None,
    system_prompt_file: str | None = None,
    coordination: bool = False,
    coordination_db: str | None = None,
) -> AgentSession:
    """Spawn a sub-agent to work on a task.

    Args:
        task_id: The task ID being worked on
        prompt: The prompt/instructions for the agent
        agent_type: Type of agent (general, explore, plan, execute). plan and
            explore are read-only: every backend except gptme launches the
            claude CLI, so it enforces plan mode; the gptme backend only gets
            the instruction in the prompt.
        backend: Which backend to use (gptme or claude)
        background: If True, run in tmux session
        workspace: Working directory for the agent
        timeout: Timeout in seconds (both foreground and background)
        model: Model to use (e.g. openrouter/moonshotai/kimi-k2.5@moonshotai)
        clear_keys: If True, explicitly unset API keys (useful for backends
            with their own auth like Claude Code/Codex). If None (default),
            auto-detects based on backend (True for claude, False for gptme).
        system_prompt_file: Path to file with additional system prompt content
            (claude backend only, uses --append-system-prompt-file).
        coordination: If True, enable inter-agent coordination (auto-generates
            agent ID, announces presence, passes system prompt and COORDINATION_DB).
        coordination_db: Explicit path to coordination DB (implies coordination=True).

    Returns:
        AgentSession with status and session_id
    """
    if workspace is None:
        workspace = Path.cwd()

    type_instruction = AGENT_TYPE_INSTRUCTIONS.get(agent_type, "")
    if type_instruction:
        prompt = f"{type_instruction}\n\n{prompt}"

    # Handle coordination setup
    coord_db_path: str | None = None
    coord_command: str | None = None
    if coordination or coordination_db:
        # Raises CoordinationUnavailable if its command isn't installed — let it propagate
        # so the user knows coordination is NOT active (fail loudly, not silently).
        agent_id, coord_db_path, coord_prompt, coord_command = _setup_coordination(
            workspace, coordination_db
        )
        where = "in your system prompt"
        if backend == "gptme" or system_prompt_file:
            # gptme takes no extra system prompt, and the caller's own file keeps its place.
            protocol = Path(coord_prompt).read_text(encoding="utf-8").strip()
            prompt = f"{protocol}\n\n---\n\n{prompt}"
            where = "below"
        else:
            system_prompt_file = coord_prompt
        # Prepend agent ID to prompt
        prompt = (
            f"Your agent ID is: {agent_id}. "
            f"Follow the coordination protocol {where}. "
            f"Start by checking your inbox and status.\n\n{prompt}"
        )
        if agent_type in ("plan", "explore"):
            # Plan mode makes the agent decline write-looking Bash commands, so
            # state it plainly or the coordination protocol dies silently.
            note = _COORDINATION_READONLY_NOTE.format(command=coord_command)
            prompt = f"{note}\n\n{prompt}"
        logger.info(f"Coordination enabled: agent={agent_id}, db={coord_db_path}")

    # Dispatch lineage: read the caller's session ID from the environment so
    # the child can record a parent_session_id in its session-records row.
    # CC_SESSION_ID is set by Claude Code; AGENT_SESSION_ID is the neutral
    # protocol name and BOB_SESSION_ID the legacy alias for generic runs (e.g.
    # gptme or Codex).  None is cleared by clear_keys because these are
    # internal dispatch signals, not API credentials.
    _parent_session_id = (
        os.environ.get("CC_SESSION_ID")
        or os.environ.get("AGENT_SESSION_ID")
        or os.environ.get("BOB_SESSION_ID")
    )

    session_id = f"agent_{uuid.uuid4().hex[:8]}"
    sessions_dir = get_sessions_dir(workspace)
    output_file = sessions_dir / f"{session_id}.output"

    session = AgentSession(
        session_id=session_id,
        task_id=task_id,
        agent_type=agent_type,
        backend=backend,
        started=datetime.now(timezone.utc).isoformat(),
        status="running",
        output_file=str(output_file),
    )

    if background:
        # Run in tmux for background execution
        tmux_name = f"gptodo_{session_id}"
        session.tmux_session = tmux_name

        # Write prompt to a temp file to avoid tmux command-length limits
        prompt_file = sessions_dir / f"{session_id}.prompt"
        prompt_file.write_text(prompt, encoding="utf-8")
        safe_prompt_file = shlex.quote(str(prompt_file))
        safe_output = shlex.quote(str(output_file))

        # Both backends: redirect to file + tail -f for tmux pane visibility
        # Wrap with timeout to prevent runaway sessions
        timeout_prefix = f"timeout {timeout} " if timeout > 0 else ""
        if backend == "gptme":
            model_arg = f"--model {shlex.quote(model)}" if model else ""
            shell_cmd = f'touch {safe_output}; tail -f {safe_output} & TAIL_PID=$!; {timeout_prefix}gptme -n {model_arg} "$(cat {safe_prompt_file})" > {safe_output} 2>&1; echo "EXIT_CODE=$?" >> {safe_output}; kill $TAIL_PID 2>/dev/null'
        else:
            model_arg = f"--model {shlex.quote(model)}" if model else ""
            sysprompt_arg = (
                f"--append-system-prompt-file {shlex.quote(system_prompt_file)}"
                if system_prompt_file
                else ""
            )
            perm_arg = " ".join(
                shlex.quote(a)
                for a in _claude_permission_args(agent_type, coordination=coord_command)
            )
            shell_cmd = f'touch {safe_output}; tail -f {safe_output} & TAIL_PID=$!; {timeout_prefix}claude -p {model_arg} {sysprompt_arg} {perm_arg} --tools default -- "$(cat {safe_prompt_file})" > {safe_output} 2>&1; echo "EXIT_CODE=$?" >> {safe_output}; kill $TAIL_PID 2>/dev/null'

        # Build environment exports for critical API keys
        # These may not be inherited by tmux detached sessions
        #
        # NOTE: For backends with their own auth (claude, codex), we can
        # explicitly clear API keys to ensure they use OAuth subscription
        # (flat-fee) rather than API keys (metered).
        # If ANTHROPIC_API_KEY is in the env, Claude Code uses it, bypassing
        # the subscription and hitting API rate limits.
        env_exports: list[str] = []
        key_exports: list[str] = []  # Secret values: never on a command line, see key_file
        env_unsets = []  # Variables to explicitly unset

        # Base environment variables needed by all backends
        base_vars = ["PATH", "HOME"]

        # API keys that backends might use
        api_key_vars = [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY",
        ]

        # Determine whether to clear API keys (auto-detect based on backend if not specified)
        should_clear_keys = (
            clear_keys if clear_keys is not None else (backend in ("claude", "codex"))
        )

        if should_clear_keys:
            # For backends with their own auth: export only GPTME_* config vars
            # and explicitly unset API keys to prevent interference
            api_vars = ["GPTME_MODEL"]
            # Unset API keys + Claude Code session blockers
            env_unsets = api_key_vars + ["CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"]
        else:
            # For gptme backend: export all API keys
            api_vars = api_key_vars + ["GPTME_MODEL"]

        for key in base_vars + api_vars:
            value = os.environ.get(key)
            if value:
                # Export the variable inside the tmux session
                exports = key_exports if key in api_key_vars else env_exports
                exports.append(f"export {key}={shlex.quote(value)}")

        # Inject COORDINATION_DB for coordinated agents
        if coord_db_path:
            env_exports.append(f"export COORDINATION_DB={shlex.quote(coord_db_path)}")

        # Inject dispatch lineage vars — always, regardless of clear_keys.
        # Both spellings are exported: AGENT_* is the neutral protocol name
        # (read first by consumers), BOB_* stays the working legacy alias.
        # Writing both keeps them from disagreeing when a child inherits an
        # AGENT_* value from its parent. AGENT_SESSION_ID identifies this child
        # so a nested spawn can use it as its immediate parent;
        # AGENT_PARENT_SESSION_ID identifies this child's caller (and may be
        # absent for standalone gptodo CLI invocations).
        env_exports.extend(
            [
                f"export AGENT_SESSION_ID={shlex.quote(session_id)}",
                "export AGENT_DISPATCH_KIND=gptodo-spawn",
                f"export BOB_SESSION_ID={shlex.quote(session_id)}",
                "export BOB_DISPATCH_KIND=gptodo-spawn",
            ]
        )
        if _parent_session_id:
            env_exports.append(f"export AGENT_PARENT_SESSION_ID={shlex.quote(_parent_session_id)}")
            env_exports.append(f"export BOB_PARENT_SESSION_ID={shlex.quote(_parent_session_id)}")
        else:
            # Do not leak an inherited grandparent ID into a standalone spawn.
            env_unsets.extend(["AGENT_PARENT_SESSION_ID", "BOB_PARENT_SESSION_ID"])

        # Build env setup: unsets first (if any), then exports
        env_commands = []
        if env_unsets:
            env_commands.append(f"unset {' '.join(env_unsets)}")
        env_commands.extend(env_exports)
        # Every local user can read a process's arguments (ps), so the keys go
        # through a private file that the command deletes before the agent runs.
        key_file = sessions_dir.resolve() / f"{session_id}.env"
        if key_exports:
            safe_key_file = shlex.quote(str(key_file))
            env_commands.append('eval "$GPTODO_AGENT_KEY_EXPORTS"; unset GPTODO_AGENT_KEY_EXPORTS')
        env_setup = "; ".join(env_commands) + "; " if env_commands else ""

        # Use bash -l to ensure login shell behavior (sources .profile/.bashrc)
        # This ensures PATH and other environment variables are properly set
        # Note: workspace must be shell-quoted inside the command to handle paths with spaces
        safe_workspace = shlex.quote(str(workspace))
        full_cmd = f"bash -l -c {shlex.quote(f'cd {safe_workspace} && {env_setup}{shell_cmd}')}"
        if key_exports:
            # Capture and unlink before login initialization. Carry the quoted
            # exports in the environment: profiles may reuse/close shell fds.
            launcher = (
                f"GPTODO_AGENT_KEY_EXPORTS=$(cat {safe_key_file}) && "
                f"rm -f {safe_key_file} && export GPTODO_AGENT_KEY_EXPORTS && exec {full_cmd}"
            )
            full_cmd = f"bash -c {shlex.quote(launcher)}"

        # Start tmux session. With `remain-on-exit on` in the user's tmux.conf an ended
        # agent would keep its session, and check_session would call it running for ever.
        # Explicit window scope also works before tmux 3.0's scope inference.
        # -c records the workspace as the session's path; cleanup_sessions relies on it.
        start = ["tmux", "new-session", "-d", "-s", tmux_name, "-c", str(workspace), full_cmd]
        started = False
        try:
            if key_exports:
                _write_private(key_file, "\n".join(key_exports) + "\n")
            result = subprocess.run(
                [*start, ";", "set-option", "-w", "-t", tmux_name, "remain-on-exit", "off"],
                capture_output=True,
                text=True,
            )
            started = result.returncode == 0
        finally:
            if not started:
                key_file.unlink(missing_ok=True)

        if not started:
            session.status = "failed"
            session.error = f"Failed to start tmux: {result.stderr}"

        save_session(session, workspace)
        return session

    # Foreground execution
    if backend == "gptme":
        cmd = ["gptme", "-n"]
        if model:
            cmd.extend(["--model", model])
        cmd.append(prompt)
    else:
        cmd = ["claude", "-p"]
        if model:
            cmd.extend(["--model", model])
        if system_prompt_file:
            cmd.extend(["--append-system-prompt-file", system_prompt_file])
        cmd.extend(
            [
                *_claude_permission_args(agent_type, coordination=coord_command),
                "--tools",
                "default",
                "--",
                prompt,
            ]
        )

    # Build environment for subprocess
    # If clear_keys is enabled, create modified environment without API keys
    should_clear_keys_fg = (
        clear_keys if clear_keys is not None else (backend in ("claude", "codex"))
    )
    if should_clear_keys_fg:
        # Copy environment and remove API keys
        env = os.environ.copy()
        for key in [
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
        ]:
            env.pop(key, None)
    else:
        env = None  # Use inherited environment

    # Inject COORDINATION_DB for coordinated agents (foreground)
    if coord_db_path:
        if env is None:
            env = os.environ.copy()
        env["COORDINATION_DB"] = coord_db_path

    # Inject dispatch lineage vars — always, regardless of clear_keys.
    # These are internal dispatch signals; they must override whatever the
    # *parent* process inherited. Both spellings are written so a child that
    # prefers the neutral name still sees this spawn's ids.
    if env is None:
        env = os.environ.copy()
    env["AGENT_SESSION_ID"] = session_id
    env["AGENT_DISPATCH_KIND"] = "gptodo-spawn"
    env["BOB_SESSION_ID"] = session_id
    env["BOB_DISPATCH_KIND"] = "gptodo-spawn"
    if _parent_session_id:
        env["AGENT_PARENT_SESSION_ID"] = _parent_session_id
        env["BOB_PARENT_SESSION_ID"] = _parent_session_id
    else:
        # Do not leak an inherited grandparent ID into a standalone spawn.
        env.pop("AGENT_PARENT_SESSION_ID", None)
        env.pop("BOB_PARENT_SESSION_ID", None)

    combined_output = ""
    try:
        result = subprocess.run(
            cmd,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout if timeout > 0 else None,
            env=env,
        )

        combined_output = result.stdout + "\n" + result.stderr

        # 401 retry — foreground ``claude`` backend only.
        # A transient OAuth blip produces a tiny output with an auth signature.
        # Retry once after a short backoff; only mark failed if retry also fails.
        # ``codex`` and ``gptme`` are excluded: gptme has its own auth layer,
        # and Codex 401s are not the CC OAuth-blip this policy exists for.
        retried_401 = False
        if result.returncode != 0 and backend == "claude":
            if is_auth_death(combined_output):
                # Persist first-attempt output *before* sleep/retry. If the
                # retry raises TimeoutExpired (or any other exception), the
                # except path must not discard a complete first result.
                output_file.write_text(combined_output, encoding="utf-8")
                logger.warning(
                    "spawn_agent: transient 401 detected on first attempt; retrying in %ds …",
                    _AUTH_RETRY_BACKOFF_SECS,
                )
                time.sleep(_AUTH_RETRY_BACKOFF_SECS)
                result = subprocess.run(
                    cmd,
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    timeout=timeout if timeout > 0 else None,
                    env=env,
                )
                combined_output = result.stdout + "\n" + result.stderr
                retried_401 = True

        # Save output
        output_file.write_text(combined_output, encoding="utf-8")

        session.completed_at = datetime.now(timezone.utc).isoformat()
        if result.returncode == 0:
            session.status = "completed"
        else:
            # Only the claude retry policy classifies as auth_failed. Other
            # backends report a plain "failed" with the exit code so nothing
            # downstream is surprised by a status they never opted into.
            if backend == "claude" and is_auth_death(combined_output):
                session.status = "auth_failed"
                retry_note = " (retried once)" if retried_401 else ""
                session.error = f"auth-death: transient 401{retry_note}"
            else:
                session.status = "failed"
                session.error = f"Exit code: {result.returncode}"

    except subprocess.TimeoutExpired:
        if combined_output:
            output_file.write_text(combined_output, encoding="utf-8")
        session.status = "failed"
        session.error = f"Timeout after {timeout}s"
    except Exception as e:
        if combined_output:
            output_file.write_text(combined_output, encoding="utf-8")
        session.status = "failed"
        session.error = str(e)

    save_session(session, workspace)
    return session


def check_session(session_id: str, workspace: Path | None = None) -> AgentSession | None:
    """Check status of a session and update if completed.

    For background sessions, checks if tmux session still exists and
    reads any available output.
    """
    session = load_session(session_id, workspace)
    if session is None:
        return None

    if session.status != "running":
        (get_sessions_dir(workspace) / f"{session_id}.env").unlink(missing_ok=True)
        return session

    if session.tmux_session:
        # Check if tmux session still exists
        result = subprocess.run(
            ["tmux", "has-session", "-t", session.tmux_session],
            capture_output=True,
        )

        if result.returncode != 0:
            # Session ended. The shell writes the exit code as the last thing in the
            # output, so without one there the agent was cut off (reboot, killed tmux).
            session.status = "failed"
            session.error = "Ended without an exit code"
            session.completed_at = datetime.now(timezone.utc).isoformat()

            if session.output_file and Path(session.output_file).exists():
                # Raw child bytes: a killed run can end inside a character
                output = Path(session.output_file).read_text(encoding="utf-8", errors="replace")
                # Only at the end: the agent's own text can quote an exit code.
                match = re.search(r"EXIT_CODE=(\d+)\s*\Z", output)
                exit_code = int(match.group(1)) if match else None
                if exit_code == 0:
                    session.status = "completed"
                    session.error = None
                elif exit_code == 124:
                    session.error = "Timed out"
                elif exit_code is not None:
                    # Classify: tiny claude output with auth signature →
                    # auth_failed. gptme/codex keep a plain "failed" — they
                    # are not the CC OAuth-blip this status exists for.
                    if session.backend == "claude" and is_auth_death(output, DEFAULT_MAX_BYTES):
                        session.status = "auth_failed"
                        session.error = "auth-death: transient 401"
                    else:
                        session.error = f"Exit code: {exit_code}"

            (get_sessions_dir(workspace) / f"{session_id}.env").unlink(missing_ok=True)
            save_session(session, workspace)

    return session


def get_session_output(session_id: str, workspace: Path | None = None) -> str:
    """Get output from a session."""
    session = load_session(session_id, workspace)
    if session is None:
        return f"Session {session_id} not found"

    output = ""

    # For background sessions, also capture live tmux output
    if session.tmux_session and session.status == "running":
        result = subprocess.run(
            ["tmux", "capture-pane", "-p", "-t", session.tmux_session],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            output += f"=== Live Output ===\n{result.stdout}\n"

    # Also read from output file if exists
    if session.output_file and Path(session.output_file).exists():
        saved = Path(session.output_file).read_text(encoding="utf-8", errors="replace")
        output += f"=== Saved Output ===\n{saved}\n"

    return output or "No output available"


def kill_session(session_id: str, workspace: Path | None = None) -> bool:
    """Kill a running session."""
    session = load_session(session_id, workspace)
    if session is None:
        return False

    if session.status != "running":
        return False

    if session.tmux_session:
        result = subprocess.run(
            ["tmux", "kill-session", "-t", session.tmux_session],
            capture_output=True,
        )
        if result.returncode != 0:
            return False

        (get_sessions_dir(workspace) / f"{session_id}.env").unlink(missing_ok=True)
        session.status = "killed"
        session.completed_at = datetime.now(timezone.utc).isoformat()
        save_session(session, workspace)
        return True

    return False


def cleanup_sessions(
    workspace: Path | None = None,
    older_than_hours: int = 24,
) -> int:
    """Remove old session files and reconcile stale state.

    First reconciles any "running" sessions whose tmux sessions have
    exited (detects zombie state). Then removes session files for
    terminated sessions older than the cutoff.

    Returns count of sessions cleaned up.
    """
    sessions = list_sessions(workspace)
    count = 0
    sessions_dir = get_sessions_dir(workspace)
    cutoff = datetime.now(timezone.utc).timestamp() - (older_than_hours * 3600)

    # Phase 1: Reconcile "running" sessions with tmux state
    for session in sessions:
        if session.status == "running":
            check_session(session.session_id, workspace)

    # Reload after reconciliation (statuses may have changed)
    sessions = list_sessions(workspace)

    # Phase 2: Remove old terminated sessions
    for session in sessions:
        if session.status in TERMINAL_SESSION_STATUSES:
            # Keys have no retention period, unlike output and session records.
            (sessions_dir / f"{session.session_id}.env").unlink(missing_ok=True)
            started = datetime.fromisoformat(session.started.replace("Z", "+00:00"))
            if started.timestamp() < cutoff:
                # Remove session file
                session_file = sessions_dir / f"{session.session_id}.json"
                if session_file.exists():
                    session_file.unlink()
                    count += 1

                # Remove output file
                if session.output_file:
                    output_path = Path(session.output_file)
                    if output_path.exists():
                        output_path.unlink()

                # Remove prompt file (used by background sessions)
                prompt_file = sessions_dir / f"{session.session_id}.prompt"
                if prompt_file.exists():
                    prompt_file.unlink()

    # A parent can die after writing keys but before saving the session record.
    # Match the orphaned-tmux grace period so an in-flight spawn keeps its file.
    newest = datetime.now(timezone.utc).timestamp() - 60
    for key_file in sessions_dir.glob("agent_*.env"):
        if not key_file.with_suffix(".json").exists():
            try:
                if key_file.stat().st_mtime < newest:
                    key_file.unlink(missing_ok=True)
            except FileNotFoundError:
                pass  # The child consumed it while cleanup was inspecting it.

    # Phase 3: Kill this workspace's orphaned tmux sessions (gptodo_ prefix, no
    # state file). The tmux server is shared by every repository of the user, so
    # an agent of another one is unknown here but not an orphan.
    # Re-read sessions to avoid race: a new spawn between Phase 1 and now
    # would create a tmux session not in our earlier snapshot. A spawn writes its
    # state file only after its tmux session started, so a session younger than
    # a minute is left for the next cleanup.
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name} #{session_created} #{session_path}"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            fresh_sessions = list_sessions(workspace)
            known_tmux = {s.tmux_session for s in fresh_sessions if s.tmux_session}
            own_path = (workspace or Path.cwd()).resolve()
            newest = datetime.now(timezone.utc).timestamp() - 60
            for line in result.stdout.splitlines():
                tmux_name, _, rest = line.partition(" ")
                created, _, session_path = rest.partition(" ")
                if (
                    tmux_name.startswith("gptodo_")
                    and tmux_name not in known_tmux
                    and created.isdigit()
                    and int(created) < newest
                    and session_path
                    and Path(session_path).resolve() == own_path
                ):
                    subprocess.run(
                        ["tmux", "kill-session", "-t", tmux_name],
                        capture_output=True,
                    )
                    count += 1
    except FileNotFoundError:
        pass  # tmux not installed

    return count

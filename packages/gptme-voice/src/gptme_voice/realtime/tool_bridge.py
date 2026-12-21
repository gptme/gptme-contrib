"""
Tool bridge for dispatching tasks to gptme subagents.

When the voice model needs to interact with the codebase, it dispatches
a natural language task to a gptme subagent that runs non-interactively
in the workspace. The subagent writes its response to a temp file which
we read back as the clean result.

Tasks run asynchronously — the function call returns immediately so the
voice conversation continues, and the result is injected into the
conversation when ready.
"""

import asyncio
import hashlib
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Sequence, TypeVar

from .call_record import (
    MAX_TOOL_ARGUMENTS_CHARS,
    MAX_TOOL_RESULT_CHARS,
    bounded_json,
    utc_now_iso,
)
from .planned_calls import DeferOnce
from .session_operator import NAMES, SessionOperator
from .subagent_model import fast_model
from .subagent_progress import (
    MAX_PROGRESS_LINES,
    append_progress,
    bound_progress,
    classify_lifecycle,
    is_meaningful_progress,
    seed_completions_from_timings,
)
from .tool_call_records import close_call_record, track_call_record
from .web_search import run_web_search, web_search_enabled

if TYPE_CHECKING:
    from ..body import BodyAdapter
    from ..rag import VoiceRag
    from ..vision import VisionSessionBridge

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Max task-description length to echo back when reporting status
_MAX_TASK_PREVIEW = 120


# Direct cues acknowledge attempts. Polling, hangup and unknown tools stay
# silent. Subagents have their own dispatch and completion lifecycle below.
_DIRECT_TOOL_CUES = {
    "workspace_search": "read",
    "workspace_read": "read",
    "web_search": "read",
    "look": "camera",
    "handoff_to_agent": "action",
    "fulfill_planned_call": "action",
    "body_takeoff": "action",
    "body_land": "action",
    "body_move": "action",
    "body_goto": "action",
    "body_stop": "action",
    "body_return_home": "action",
    "body_turn": "action",
    "body_interact": "action",
}
DIRECT_TOOL_NAMES = frozenset(_DIRECT_TOOL_CUES)

# Receipts for these tools omit queries, paths and file content.
_REDACTED_TOOL_NAMES = (
    frozenset({"workspace_search", "workspace_read", "web_search"}) | NAMES
)
# subagent_status carries subagent answers and child stdout, which is workspace
# content the subagent read. The archive keeps its status metadata only, as the
# per-call timing record already does ("output text is not in the timing record").
_SUBAGENT_OUTPUT_FIELDS = ("output", "last_output", "progress")


def _archived_result(name: str, result: object) -> object:
    """The tool result as the call archive may persist it."""
    if name in _REDACTED_TOOL_NAMES:
        return {"redacted": True}
    if name != "subagent_status" or not isinstance(result, dict):
        return result

    def _strip(rows: object) -> object:
        if not isinstance(rows, list):
            return rows
        return [
            {k: v for k, v in row.items() if k not in _SUBAGENT_OUTPUT_FIELDS}
            if isinstance(row, dict)
            else row
            for row in rows
        ]

    archived = dict(result)
    for key in ("pending", "recent_completions"):
        if key in archived:
            archived[key] = _strip(archived[key])
    return archived


# Max output to return (avoid overwhelming the realtime API)
_MAX_OUTPUT_LEN = 2000
_IGNORABLE_ERROR_LINES = {
    "Warning: Input is not a terminal (fd=0).",
}
# Prefix patterns for stderr lines that should never be treated as the
# subagent error text.  These are gptme startup/runtime diagnostics that
# appear regardless of whether the task succeeded or failed.
_IGNORABLE_ERROR_PREFIXES = (
    "WARNING  Failed to load plugin ",  # gptme plugin discovery noise
    "WARNING  OpenTelemetry dependencies not available",
)
# Substrings that mark benign shell-pipeline noise from commands the subagent
# itself ran (e.g. `find ... | xargs grep ... | head`).  SIGPIPE (signal 13) is
# the normal result of a downstream consumer closing the pipe early; it is
# never the real reason a lookup failed and must not be surfaced as the
# subagent error.
_IGNORABLE_ERROR_SUBSTRINGS = ("terminated by signal 13",)
# Returncodes that indicate the subagent was killed by a timeout wrapper
# (`timeout` exits 124 on expiry; 143 = 128+SIGTERM from the timeout wrapper).
# These mean "ran out of time", not a generic crash.
_TIMEOUT_RETURNCODES = frozenset({124, 143})
_KILLED_RETURNCODE = 137  # 128 + SIGKILL (timeout kill-after or OOM kill)
# Subprocess-level timeout for each mode.  The asyncio-level safety net
# (``self.timeout``, default 300 s) should rarely fire when these are set
# correctly — it only catches pathological hangs where ``timeout(1)`` itself
# fails to terminate the child.
#
# These are read from the same env vars used by voice-subagent.sh, plus a 10 s
# buffer.  The buffer keeps this outer Python ``timeout`` behind the shell
# wrapper's inner ``timeout`` so gptme gets a clean SIGTERM first.
# Fast fallback is 60 s (was a hardcoded 30 s that killed lookups before the
# shell's 60 s budget).  Smart fallback stays 120 s — the previous hardcoded
# Python default — so unset-env deployments do not shrink the smart budget.
# Production systemd sets both env vars (currently 60/60); those values win.
_FAST_MODE_BUDGET_SECONDS = int(
    os.environ.get("GPTME_VOICE_SUBAGENT_TIMEOUT_FAST_SECONDS", 60)
)
_SMART_MODE_BUDGET_SECONDS = int(
    os.environ.get("GPTME_VOICE_SUBAGENT_TIMEOUT_SMART_SECONDS", 120)
)
_FAST_MODE_SUBPROCESS_TIMEOUT_SECONDS = _FAST_MODE_BUDGET_SECONDS + 10
_SMART_MODE_SUBPROCESS_TIMEOUT_SECONDS = _SMART_MODE_BUDGET_SECONDS + 10
# ``timeout(1)`` is a GNU coreutils binary available on Linux but not macOS.
# When it is missing we fall back to Python-level asyncio timeout handling.
_TIMEOUT_BINARY_AVAILABLE = shutil.which("timeout") is not None
# How many recently-completed task records to keep for subagent_status queries.
# The model can see these to understand whether a task succeeded, timed out, or errored.
_MAX_RECENT_COMPLETIONS = 5
# Audio cues are optional UX. Never let a blocked transport delay the tool lifecycle.
_CUE_CALLBACK_TIMEOUT_SECONDS = 1.0
# Result delivery is best-effort too: a stalled provider socket must not keep the
# asyncio task (and its _pending_tasks entry) alive indefinitely.
_RESULT_DELIVERY_TIMEOUT_SECONDS = 10.0
_CANCEL_PIPE_DRAIN_TIMEOUT_SECONDS = 1.0
_EXIT_PIPE_DRAIN_SECONDS = 0.1
_DEFAULT_TRANSCRIPT_TAIL_TURNS = 8
_DEFAULT_TRANSCRIPT_TAIL_CHARS = 1_600

# Appended to each task so the subagent writes a clean response file
_RESPONSE_SUFFIX = (
    "\n\nIMPORTANT: Write your final response (concise summary of findings, "
    "suitable for reading aloud in a voice conversation) to the file: {response_file}"
)


def _bound_output(output: str) -> str:
    """Keep the truncation notice inside the output budget on both paths."""
    if len(output) <= _MAX_OUTPUT_LEN:
        return output
    notice = f"\n... (truncated, {len(output)} total chars)"
    return output[: _MAX_OUTPUT_LEN - len(notice)] + notice


def _kill_process_tree(process: "_SubagentProcess") -> None:
    """Kill the subagent's original process group (not escaped sessions).

    The direct child is the ``timeout`` wrapper, which runs the wrapper script
    and gptme underneath it. ``process.kill()`` alone SIGKILLs only that
    wrapper; the descendants keep running and their answer is discarded
    (incident: 2026-10-16 call, gptme still active 13 s after cancel).
    The child is spawned with ``start_new_session=True``, so its pid is the
    process group id. Signal that group even if its leader has already exited:
    descendants can still hold the pipes open after the leader is reaped.
    """
    pid = getattr(process, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.kill()
    except ProcessLookupError:
        pass


class _SubagentProcess:
    """Own the child PID before the first cancellable pipe connection."""

    def __init__(self, process: subprocess.Popen) -> None:
        self._process = process
        self.pid = process.pid
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._pipes: list[asyncio.ReadTransport] = []

    @property
    def returncode(self) -> int | None:
        return self._process.poll()

    def kill(self) -> None:
        self._process.kill()

    def close(self, *, kill_tree: bool = True) -> None:
        # Cancel, timeout and reader/callback errors can leave descendants
        # alive even after the direct child exits. Signal the original group
        # in those cases. A successful tool call only reaps the wrapper:
        # same-group background work is the caller's to keep or daemonize.
        if kill_tree:
            _kill_process_tree(self)
        for pipe in self._pipes:
            pipe.close()
        for stream in (self._process.stdout, self._process.stderr):
            if stream is not None:
                stream.close()
        # Reap without awaiting pipe EOF or another cancellable cleanup task,
        # so cancellation, timeout and ordinary errors cannot leave a zombie.
        self._process.wait(timeout=_CANCEL_PIPE_DRAIN_TIMEOUT_SECONDS)

    async def wait(self) -> int:
        while (returncode := self.returncode) is None:
            await asyncio.sleep(0.01)
        return returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        stdout, stderr = await asyncio.gather(self.stdout.read(), self.stderr.read())
        await self.wait()
        return stdout, stderr


def _resolve_subagent_executable(path: str, env: Mapping[str, str]) -> str:
    """Return a command the subagent will exec under *env*'s ``PATH``.

    ``_subagent_env()`` removes the server venv's ``bin`` from the child's
    ``PATH``. If the server currently finds *path* in a directory the child
    no longer has, pin that absolute path: a later ``gptme`` on the remaining
    PATH (``~/.local/bin``, ``/usr/local/bin``) is a different install, not a
    substitute. Keep the bare name only while the child can still reach the
    same binary. Fall back to the server's ``PATH`` when the child cannot
    find the command at all (single-venv deployment, otherwise exit 127).
    """
    if os.sep in path or (os.altsep is not None and os.altsep in path):
        return path
    server_resolved = shutil.which(path)
    child_path = env.get("PATH")
    if server_resolved is not None:
        server_dir = os.path.normpath(os.path.dirname(server_resolved))
        child_dirs = {
            os.path.normpath(entry)
            for entry in (child_path or "").split(os.pathsep)
            if entry
        }
        if server_dir not in child_dirs:
            pinned = os.path.abspath(server_resolved)
            logger.debug(
                "Pinning subagent %s to %s; that binary is not on the child's PATH",
                path,
                pinned,
            )
            return pinned
    if child_path is not None and shutil.which(path, path=child_path):
        return path
    return os.path.abspath(server_resolved) if server_resolved else path


def _subagent_env() -> dict[str, str]:
    """Return the subagent environment without the voice server's own venv.

    The server runs from its deployment venv, so ``VIRTUAL_ENV`` and the
    venv's ``bin`` on ``PATH`` describe the server, not the workspace. gptme's
    Python tool adds an active ``VIRTUAL_ENV`` to its own import path, and the
    mix of the two environments broke the subagent's web search (httpx2 from
    gptme, an older httpcore2 from the server venv). A ``VIRTUAL_ENV`` that is
    not the server's own interpreter prefix was set deliberately and is kept.
    """
    env = dict(os.environ)
    virtual_env = env.get("VIRTUAL_ENV")
    if not virtual_env:
        return env
    try:
        is_server_venv = os.path.samefile(virtual_env, sys.prefix)
    except OSError:
        is_server_venv = False
    if not is_server_venv:
        return env
    del env["VIRTUAL_ENV"]
    env.pop("VIRTUAL_ENV_PROMPT", None)
    venv_bin = os.path.join(virtual_env, "bin")
    path = env.get("PATH")
    if path is not None:
        env["PATH"] = os.pathsep.join(
            entry
            for entry in path.split(os.pathsep)
            if os.path.normpath(entry) != os.path.normpath(venv_bin)
        )
    return env


async def _spawn_subagent(*cmd: str, **kwargs) -> _SubagentProcess:
    # asyncio.create_subprocess_exec hides the PID until after connecting pipes.
    # Its internal connection task is also cancelled by asyncio.run() shutdown,
    # so shielding only the spawn task cannot guarantee process-group cleanup.
    process = _SubagentProcess(subprocess.Popen(cmd, **kwargs))
    try:
        loop = asyncio.get_running_loop()
        for stream, reader in (
            (process._process.stdout, process.stdout),
            (process._process.stderr, process.stderr),
        ):
            assert stream is not None
            transport, _ = await loop.connect_read_pipe(
                partial(asyncio.StreamReaderProtocol, reader), stream
            )
            process._pipes.append(transport)
        return process
    except BaseException:
        _kill_process_tree(process)
        process.close()
        raise


async def _kill_spawned_tree(
    spawn: "asyncio.Future[_SubagentProcess]",
) -> None:
    """Finish spawning and kill the group, without waiting forever for pipe EOF."""
    process = await spawn
    _kill_process_tree(process)
    try:
        await asyncio.wait_for(
            process.communicate(), timeout=_CANCEL_PIPE_DRAIN_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        # A descendant can escape the group with setsid() and keep our pipes
        # open. Close the pipe readers before the caller shuts down its loop.
        # This bounds cleanup; it does not contain the escaped process.
        process.close()
        await process.wait()


@dataclass
class ToolResult:
    """Result from a subagent execution."""

    success: bool
    output: str
    error: str | None = None


@dataclass
class PendingTask:
    """Metadata for an in-flight subagent dispatch."""

    task: asyncio.Task
    description: str
    mode: str
    started_at: float
    model: str | None = None
    last_output: str = field(default="")
    process_started_at: float | None = None
    first_output_at: float | None = None
    last_output_at: float | None = None
    first_meaningful_at: float | None = None
    last_meaningful_at: float | None = None
    progress: deque[str] = field(
        default_factory=lambda: deque(maxlen=MAX_PROGRESS_LINES)
    )
    completed_at: float | None = None
    returncode: int | None = None
    cancel_requested: bool = False


class GptmeToolBridge:
    """
    Bridge between OpenAI Realtime function calls and gptme subagents.

    Dispatches tasks to gptme running in non-interactive mode,
    which has access to shell, file I/O, python, and other tools.
    Tasks run in the background so the voice conversation isn't blocked.
    """

    # Model presets for subagent speed/quality tradeoff
    MODEL_FAST = "openrouter/anthropic/claude-haiku-4.5"
    MODEL_SMART = None  # Use gptme default model

    def __init__(
        self,
        gptme_path: str = "gptme",
        timeout: int = 300,
        workspace: str | None = None,
        on_result: Callable[[str], Awaitable[None]] | None = None,
        on_dispatch: Callable[[], Awaitable[None]] | None = None,
        on_timeout: Callable[[], Awaitable[None]] | None = None,
        on_hangup: Callable[[str | None], Awaitable[None]] | None = None,
        on_handoff: Callable[[str, str, str | None], Awaitable[dict]] | None = None,
        on_fulfill_planned_call: Callable[[dict], dict] | None = None,
        pending_hangup_question: Callable[[], str | None] | None = None,
        transcript_provider: Callable[[], Sequence[object]] | None = None,
        body_adapter: "BodyAdapter | None" = None,
        vision_bridge: "VisionSessionBridge | None" = None,
        rag: "VoiceRag | None" = None,
        web_search_allowed: bool = False,
        on_cancel: Callable[[], Awaitable[None]] | None = None,
        on_activity: Callable[[], Awaitable[None]] | None = None,
        lookup_runner: Callable[..., Awaitable[ToolResult]] | None = None,
        call_group_id: str | None = None,
        on_tool_calls_changed: Callable[[], None] | None = None,
        on_cue: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.operator: SessionOperator | None = None
        self.on_tool_calls_changed = on_tool_calls_changed
        self.gptme_path = os.environ.get("GPTME_VOICE_SUBAGENT_PATH") or gptme_path
        # Custom wrappers keep their existing argv unless they explicitly
        # declare support for forwarding gptme's --name option.
        self._subagent_takes_log_name = (
            self.gptme_path == "gptme"
            or os.environ.get("GPTME_VOICE_SUBAGENT_LOG_NAME_MODE", "").strip().lower()
            == "flags"
        )
        # Runs lookups instead of a gptme subprocess, with _execute's signature
        # (e.g. conversation_link.ConversationLookup for webui calls).
        self.lookup_runner = lookup_runner
        self.call_group_id = call_group_id or os.urandom(16).hex()
        self._log_leg_id = os.urandom(8).hex()

        # How the call's transcript tail reaches the subagent. "prompt" (the
        # default) inlines it into the task, which works for any subagent.
        # "flags" passes --transcript-tail-file/--transcript-tail-turns, which
        # only a wrapper script declaring that contract understands (plain
        # gptme exits 2 on them). Declared explicitly, never guessed from the
        # executable's name.
        self._subagent_takes_transcript_flags = (
            os.environ.get("GPTME_VOICE_SUBAGENT_TRANSCRIPT_TAIL_MODE", "prompt")
            .strip()
            .lower()
            == "flags"
        )
        self.timeout = timeout
        self.workspace = workspace
        self.on_result = on_result
        # A transport can handle all cue names in one callback. Embedders
        # without it keep their original, argument-free callbacks.
        self.on_cue = on_cue
        self.on_dispatch = on_dispatch
        self.on_timeout = on_timeout
        self.on_cancel = on_cancel
        # Direct-tool cue; without it the dispatch cue doubles as activity.
        self.on_activity = on_activity
        self.on_hangup = on_hangup
        self.on_handoff = on_handoff
        self.on_fulfill_planned_call = on_fulfill_planned_call
        self._owed_hangup_question = DeferOnce(pending_hangup_question)
        self.transcript_provider = transcript_provider
        self.body_adapter = body_adapter
        self.vision_bridge = vision_bridge
        self.rag = rag
        self.web_search_allowed = web_search_allowed
        # Sources workspace_search returned in this call: the only files
        # workspace_read may open (search first, then read).
        self._searched_sources: dict[str, bool] = {}
        self.body_max_altitude_m = self._parse_env_float(
            "GPTME_VOICE_BODY_MAX_ALT_M", default=30.0, minimum=1.0
        )
        self.body_max_move_m = self._parse_env_float(
            "GPTME_VOICE_BODY_MAX_MOVE_M", default=50.0, minimum=0.1
        )
        self.body_call_timeout_s = self._parse_env_float(
            "GPTME_VOICE_BODY_CALL_TIMEOUT_S", default=12.0, minimum=0.1
        )
        legacy_env_model = os.environ.get("GPTME_VOICE_SUBAGENT_MODEL")
        env_model_smart = os.environ.get("GPTME_VOICE_SUBAGENT_MODEL_SMART")
        self.model_fast = fast_model(self, legacy_env_model)
        self.model_smart = env_model_smart or legacy_env_model or self.MODEL_SMART
        self.transcript_tail_turns = self._parse_env_int(
            "GPTME_VOICE_SUBAGENT_TRANSCRIPT_TAIL_TURNS",
            default=_DEFAULT_TRANSCRIPT_TAIL_TURNS,
            minimum=0,
        )
        self.transcript_tail_chars = self._parse_env_int(
            "GPTME_VOICE_SUBAGENT_TRANSCRIPT_TAIL_CHARS",
            default=_DEFAULT_TRANSCRIPT_TAIL_CHARS,
            minimum=0,
        )
        self._pending_tasks: dict[str, PendingTask] = {}
        self._task_counter = 0
        self._completed_timings: list[dict[str, object]] = []
        self._tool_calls: list[dict[str, object]] = []
        self._cue_tasks: set[asyncio.Task[None]] = set()
        # Short-lived buffer of recently-completed tasks so subagent_status can
        # distinguish "timed out" from "succeeded" from "never started".
        self._recent_completions: deque[dict] = deque(maxlen=_MAX_RECENT_COMPLETIONS)

    @staticmethod
    def _parse_env_int(name: str, *, default: int, minimum: int = 0) -> int:
        value = os.environ.get(name)
        if value is None:
            return default
        try:
            return max(minimum, int(value))
        except ValueError:
            logger.warning("%s=%r is not an integer; using %s", name, value, default)
            return default

    @staticmethod
    def _parse_env_float(name: str, *, default: float, minimum: float) -> float:
        value = os.environ.get(name)
        if value is None:
            return default
        try:
            parsed = float(value)
        except ValueError:
            parsed = float("nan")
        if not math.isfinite(parsed) or parsed < minimum:
            logger.warning(
                "%s=%r must be a finite number >= %s; using %s",
                name,
                value,
                minimum,
                default,
            )
            return default
        return parsed

    @staticmethod
    def _extract_error_text(stdout: str, stderr: str, output: str) -> str:
        def _is_ignorable_broken_pipe(line: str) -> bool:
            return line.endswith("Broken pipe") and (
                ": write failed: " in line or ": error writing " in line
            )

        def _is_ignorable(line: str) -> bool:
            stripped = line.strip()
            if stripped in _IGNORABLE_ERROR_LINES:
                return True
            if any(stripped.startswith(p) for p in _IGNORABLE_ERROR_PREFIXES):
                return True
            if any(s in stripped for s in _IGNORABLE_ERROR_SUBSTRINGS):
                return True
            return _is_ignorable_broken_pipe(stripped)

        stderr_lines = [
            line.strip()
            for line in stderr.splitlines()
            if line.strip() and not _is_ignorable(line)
        ]
        if stderr_lines:
            return "\n".join(stderr_lines)

        stdout_lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        for needle in ("Error code:", "API error:", "invalid_request_error", "ERROR"):
            for line in reversed(stdout_lines):
                if needle.lower() in line.lower():
                    return line
        if output:
            return output
        if stdout_lines:
            return stdout_lines[-1]
        # Don't fall back to raw stderr here: if we got this far, the primary
        # stderr filter already excluded ignorable lines (e.g. the non-TTY
        # warning from prompt_toolkit). Returning raw stderr would re-surface
        # exactly those filtered lines as the "error" reported to the user.
        # Returning "" lets the caller fall back to the exit-code message.
        return ""

    @staticmethod
    def _round_seconds(value: float | None) -> float | None:
        if value is None:
            return None
        return round(max(0.0, value), 1)

    @staticmethod
    def _extract_transcript_turn(turn: object) -> tuple[str, str] | None:
        if isinstance(turn, dict):
            role = turn.get("role")
            text = turn.get("text")
        else:
            role = getattr(turn, "role", None)
            text = getattr(turn, "text", None)

        if not isinstance(role, str) or not isinstance(text, str):
            return None

        cleaned = text.strip()
        if not cleaned:
            return None

        return role.strip(), cleaned

    @staticmethod
    def _truncate_transcript_line(role: str, text: str, max_chars: int) -> str:
        prefix = f"{role.title()}: "
        if len(prefix) + len(text) <= max_chars:
            return prefix + text

        remaining = max_chars - len(prefix)
        if remaining <= 0:
            return (prefix + text)[-max_chars:]
        if remaining <= 3:
            return prefix + text[-remaining:]
        return prefix + "..." + text[-(remaining - 3) :]

    def _build_transcript_tail(self) -> tuple[str, int] | None:
        if (
            self.transcript_provider is None
            or self.transcript_tail_turns <= 0
            or self.transcript_tail_chars <= 0
        ):
            return None

        try:
            raw_turns = list(self.transcript_provider() or [])
        except Exception as exc:
            logger.warning(
                "Failed to fetch transcript tail for voice subagent: %s", exc
            )
            return None

        formatted_lines: list[str] = []
        total_chars = 0
        included_turns = 0

        for raw_turn in reversed(raw_turns[-self.transcript_tail_turns :]):
            turn = self._extract_transcript_turn(raw_turn)
            if turn is None:
                continue
            role, text = turn
            line = self._truncate_transcript_line(
                role, text, self.transcript_tail_chars
            )
            line_chars = len(line) + (1 if formatted_lines else 0)
            if (
                formatted_lines
                and total_chars + line_chars > self.transcript_tail_chars
            ):
                break
            formatted_lines.append(line)
            total_chars += line_chars
            included_turns += 1

        if not formatted_lines:
            return None

        return "\n".join(reversed(formatted_lines)), included_turns

    def _timing_breakdown(
        self,
        entry: PendingTask,
        now: float | None = None,
    ) -> dict[str, float]:
        reference_time = entry.completed_at or now or time.monotonic()
        result: dict[str, float] = {}
        dispatch_to_spawn = None
        if entry.process_started_at is not None:
            dispatch_to_spawn = self._round_seconds(
                entry.process_started_at - entry.started_at
            )
        if dispatch_to_spawn is not None:
            result["dispatch_to_spawn_seconds"] = dispatch_to_spawn

        if entry.process_started_at is not None:
            spawn_elapsed = self._round_seconds(
                reference_time - entry.process_started_at
            )
            if spawn_elapsed is not None:
                result["spawn_elapsed_seconds"] = spawn_elapsed

        if entry.process_started_at is not None and entry.first_output_at is not None:
            first_output = self._round_seconds(
                entry.first_output_at - entry.process_started_at
            )
            if first_output is not None:
                result["spawn_to_first_output_seconds"] = first_output

        if entry.first_output_at is not None:
            output_elapsed = self._round_seconds(reference_time - entry.first_output_at)
            if output_elapsed is not None:
                result["output_elapsed_seconds"] = output_elapsed

        if entry.last_output_at is not None:
            last_output_age = self._round_seconds(reference_time - entry.last_output_at)
            if last_output_age is not None:
                result["last_output_age_seconds"] = last_output_age

        if entry.completed_at is not None:
            total = self._round_seconds(entry.completed_at - entry.started_at)
            if total is not None:
                result["total_seconds"] = total

        return result

    def _pending_stage(self, entry: PendingTask) -> str:
        if entry.completed_at is not None:
            return "completed"
        if entry.process_started_at is None:
            return "queued"
        if entry.first_output_at is None:
            return "starting"
        return "running"

    def _log_timing_summary(
        self, task_id: str, entry: PendingTask, *, cancelled: bool = False
    ) -> None:
        timings = self._timing_breakdown(entry)
        if not timings:
            return

        labels = (
            ("dispatch_to_spawn_seconds", "dispatch->spawn"),
            ("spawn_to_first_output_seconds", "spawn->first_output"),
            ("spawn_elapsed_seconds", "spawn->done"),
            ("output_elapsed_seconds", "first_output->done"),
            ("last_output_age_seconds", "quiet_tail"),
            ("total_seconds", "total"),
        )
        parts = []
        for key, label in labels:
            value = timings.get(key)
            if value is not None:
                parts.append(f"{label}={value:.1f}s")

        if entry.returncode is not None:
            parts.append(f"exit={entry.returncode}")
        if cancelled:
            parts.append("cancelled")

        logger.info(
            "Task %s timings (%s, model=%s): %s",
            task_id,
            entry.mode,
            entry.model or "default",
            ", ".join(parts),
        )

        record = self._build_timing_record(task_id, entry, timings)
        if cancelled:
            record["cancelled"] = True
        self._completed_timings.append(record)

    def _build_timing_record(
        self,
        task_id: str,
        entry: PendingTask,
        timings: dict[str, float],
    ) -> dict[str, object]:
        description = entry.description or ""
        if len(description) > _MAX_TASK_PREVIEW:
            description = description[: _MAX_TASK_PREVIEW - 1] + "…"
        record: dict[str, object] = {
            "task_id": task_id,
            "mode": entry.mode,
            "model": entry.model,
            "task_preview": description,
            "returncode": entry.returncode,
            "timings": dict(timings),
        }
        return record

    def get_timings(self) -> list[dict[str, object]]:
        """Return a copy of timing records for completed subagent runs.

        Each entry is deep-copied one level so callers can mutate without
        affecting the bridge's internal state.
        """
        copies: list[dict[str, object]] = []
        for record in self._completed_timings:
            copy = dict(record)
            inner = record.get("timings")
            if isinstance(inner, dict):
                copy["timings"] = dict(inner)
            copies.append(copy)
        return copies

    def seed_prior_leg_status(self, timings: Sequence[Mapping[str, Any]]) -> None:
        """Hydrate recent_completions from this caller's previous-leg timings.

        Used on resume so subagent_status can report the prior task instead of
        an empty list. Other callers' timings must not be passed in.
        """
        for item in seed_completions_from_timings(timings):
            self._recent_completions.append(item)

    def _record_progress(
        self, entry: PendingTask, line: str, emitted_at: float
    ) -> None:
        entry.last_output = line
        entry.last_output_at = emitted_at
        if entry.first_output_at is None:
            entry.first_output_at = emitted_at
        if is_meaningful_progress(line):
            append_progress(entry.progress, line)
            if entry.first_meaningful_at is None:
                entry.first_meaningful_at = emitted_at
            entry.last_meaningful_at = emitted_at

    def _dispatch_cue(
        self, cue_name: str, fallback: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Send at most one cue without blocking the tool lifecycle."""
        callback: Callable[[], Awaitable[None]]
        if self.on_cue is not None:
            callback = partial(self.on_cue, cue_name)
        elif fallback is not None:
            callback = fallback
        else:
            return

        async def _send() -> None:
            try:
                # ``asyncio.wait_for`` (3.10+) rather than ``asyncio.timeout``
                # (3.11+): the package declares ``requires-python >=3.10`` and
                # the CI matrix runs 3.10, where ``asyncio.timeout`` does not
                # exist and every cue would silently fail to send.
                await asyncio.wait_for(callback(), _CUE_CALLBACK_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("Timed out sending subagent %s cue", cue_name)
            except Exception:
                logger.exception("Failed to send subagent %s cue", cue_name)

        task = asyncio.create_task(_send())
        self._cue_tasks.add(task)
        task.add_done_callback(self._cue_tasks.discard)

    def _subagent_model_for(self, mode: str) -> str | None:
        """Resolve the model a subagent dispatch of ``mode`` actually runs.

        A conversation-bound runner executes the subagent on the conversation's
        own model, so the configured fast/smart models do not apply there. Both
        the dispatch receipt (archived tool-call records) and the runner must
        agree, so they share this one resolver.
        """
        if self.lookup_runner is not None:
            return "conversation"  # the conversation's own model runs it
        return self.model_fast if mode == "fast" else self.model_smart

    def subagent_log_name(self, task_id: str) -> str:
        group = hashlib.sha256(self.call_group_id.encode()).hexdigest()[:16]
        # Task counters restart on resumed legs. Include a leg identity so a
        # later task-1 cannot overwrite the first leg's gptme conversation.
        return f"voice-{group}-{self._log_leg_id}-{task_id}"

    async def _run_subagent(self, task_id: str, task: str, mode: str = "fast") -> None:
        """Run a subagent in the background and inject result when done."""
        pending = self._pending_tasks.get(task_id)

        def _on_started(started_at: float) -> None:
            if pending is not None:
                pending.process_started_at = started_at

        def _on_progress(line: str, emitted_at: float) -> None:
            if pending is not None:
                self._record_progress(pending, line, emitted_at)

        def _on_completed(returncode: int, completed_at: float) -> None:
            if pending is not None:
                pending.completed_at = completed_at
                pending.returncode = returncode

        if pending is not None:
            pending.model = self._subagent_model_for(mode)

        try:
            result = await self._execute(
                task,
                mode=mode,
                on_started=_on_started,
                on_progress=_on_progress,
                on_completed=_on_completed,
                log_name=self.subagent_log_name(task_id),
            )
        except asyncio.CancelledError:
            logger.info(f"Task {task_id} cancelled")
            if pending is not None:
                if pending.completed_at is None:
                    pending.completed_at = time.monotonic()
                self._log_timing_summary(task_id, pending, cancelled=True)
                self._recent_completions.append(
                    {
                        "task_id": task_id,
                        "task": task[:_MAX_TASK_PREVIEW],
                        "status": "cancelled",
                        "returncode": pending.returncode,
                        "elapsed_seconds": round(
                            pending.completed_at - pending.started_at, 1
                        ),
                        "output": None,
                    }
                )
                close_call_record(self, task_id, "cancelled", pending)
            if self.on_result:
                try:
                    # Bound this delivery too: an unbounded await here would
                    # keep the task (and every later cancel's ``cancelling``
                    # reply) alive forever on a stalled provider socket.
                    await asyncio.wait_for(
                        self.on_result(
                            f"Subagent task {task_id} was cancelled before it finished."
                        ),
                        _RESULT_DELIVERY_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Timed out reporting cancellation of task %s", task_id
                    )
                except Exception:
                    # A closing provider socket must not replace the
                    # CancelledError: the cancellation did take effect.
                    logger.exception(
                        "Failed to report cancellation of task %s", task_id
                    )
            self._pending_tasks.pop(task_id, None)
            raise

        if result.success:
            response_text = result.output
        else:
            response_text = f"Subagent error: {result.error or 'Unknown error'}"

        if pending is not None:
            # Some lookup runners return without calling on_completed.
            # Once we announce the result, cancellation must not also sound
            # while the provider is still receiving that result.
            if pending.completed_at is None:
                pending.completed_at = time.monotonic()
            self._log_timing_summary(task_id, pending)

        logger.info(f"Task {task_id} complete: {response_text[:100]}...")

        # Record completion for subagent_status queries so the model can
        # distinguish timed-out tasks from successful ones.
        completion_status = (
            "success"
            if result.success
            else (
                "timed_out"
                if (pending is not None and pending.returncode in _TIMEOUT_RETURNCODES)
                else "error"
            )
        )
        self._recent_completions.append(
            {
                "task_id": task_id,
                "task": task[:_MAX_TASK_PREVIEW],
                "status": completion_status,
                "returncode": pending.returncode if pending is not None else None,
                "elapsed_seconds": round(
                    (pending.completed_at or time.monotonic()) - pending.started_at, 1
                )
                if pending is not None
                else None,
                # The full answer, not a preview: the realtime model often
                # reads a finished lookup through subagent_status, and a
                # 200-char cut dropped the facts the caller asked for. Bound it
                # here too: the lookup_runner path skips _execute's truncation.
                "output": _bound_output(result.output or "")
                if result.success
                else None,
            }
        )

        close_call_record(self, task_id, completion_status, pending)

        # Announce the same outcome reported by subagent_status exactly once,
        # before result delivery. Explicit cancellation has its own receipt.
        if completion_status == "timed_out":
            self._dispatch_cue("timeout", self.on_timeout)
        else:
            self._dispatch_cue(completion_status)

        # Inject result into conversation. Bound the delivery so a stalled
        # provider socket cannot leave this task (and its pending entry) alive
        # forever: a completed-but-undelivered task is not cancellable, so the
        # bound is what keeps it from becoming an orphan.
        if self.on_result:
            try:
                await asyncio.wait_for(
                    self.on_result(response_text), _RESULT_DELIVERY_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Timed out delivering result of task %s; dropping it", task_id
                )
            except Exception:
                # A closing socket must not skip the cleanup below: an entry
                # left behind by a raising delivery is an unlisted zombie.
                logger.exception("Failed to deliver result of task %s", task_id)

        # Clean up
        self._pending_tasks.pop(task_id, None)

    async def _execute(
        self,
        task: str,
        mode: str = "fast",
        on_started: Callable[[float], None] | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        on_completed: Callable[[int, float], None] | None = None,
        log_name: str | None = None,
    ) -> ToolResult:
        """Execute a gptme subagent and return the result."""
        if self.lookup_runner is not None:
            return await self.lookup_runner(
                task,
                mode=mode,
                on_started=on_started,
                on_progress=on_progress,
                on_completed=on_completed,
            )
        # gptme stages saves beside their destination and rejects shared-writable
        # parents such as /tmp. Keep the response in a private directory.
        response_directory = tempfile.TemporaryDirectory(prefix="gptme-voice-")
        response_file = Path(response_directory.name) / "response.md"
        transcript_tail_file: Path | None = None
        augmented_task = task + _RESPONSE_SUFFIX.format(response_file=response_file)

        model = self.model_fast if mode == "fast" else self.model_smart
        logger.info(
            f"Dispatching subagent ({mode}, model={model or 'default'}): {task}"
        )
        logger.debug(f"Response file: {response_file}")

        subprocess_timeout_seconds = (
            _FAST_MODE_SUBPROCESS_TIMEOUT_SECONDS
            if mode == "fast"
            else _SMART_MODE_SUBPROCESS_TIMEOUT_SECONDS
        )

        # Pin the server's gptme (and timeout) when stripping the venv would
        # leave a different install on PATH, or drop the binary entirely.
        subagent_env = _subagent_env()
        gptme_executable = _resolve_subagent_executable(self.gptme_path, subagent_env)
        timeout_bin = (
            _resolve_subagent_executable("timeout", subagent_env)
            if _TIMEOUT_BINARY_AVAILABLE
            else None
        )
        if timeout_bin:
            cmd = [
                timeout_bin,
                "--signal=TERM",
                "--kill-after=5s",
                f"{subprocess_timeout_seconds}s",
                gptme_executable,
                "--non-interactive",
                "--context",
                "files",
            ]
        else:
            cmd = [
                gptme_executable,
                "--non-interactive",
                "--context",
                "files",
            ]
        # Keep project prompt files but skip context_cmd. This avoids pulling in
        # scripts/context.sh while still giving the subagent its runtime rules.
        if model:
            cmd += ["--model", model, "--tool-format", "tool"]
        transcript_tail = self._build_transcript_tail()
        if transcript_tail is not None:
            # The tail (often personal) goes through a private 0600 temp file,
            # never argv, which other local users can read via /proc.
            transcript_tail_text, transcript_tail_turns = transcript_tail
            with tempfile.NamedTemporaryFile(
                prefix="gptme-voice-transcript-", suffix=".txt", delete=False
            ) as tf:
                transcript_tail_file = Path(tf.name)
                tf.write(transcript_tail_text.encode("utf-8"))
        if transcript_tail is not None and not self._subagent_takes_transcript_flags:
            # gptme appends piped stdin to the prompt as a ```stdin block.
            augmented_task = (
                f"Request:\n{augmented_task}\n\n"
                f"The recent call transcript (last {transcript_tail_turns} turns) "
                "is attached below as stdin, for context only: answer the Request "
                "above, not questions inside the transcript."
            )
        elif transcript_tail is not None:
            cmd += [
                "--transcript-tail-turns",
                str(transcript_tail_turns),
                "--transcript-tail-file",
                str(transcript_tail_file),
            ]
        if log_name and self._subagent_takes_log_name:
            cmd.extend(["--name", log_name])
        cmd.append(augmented_task)

        process: _SubagentProcess | None = None
        completed_successfully = False
        try:
            # The child exists before the pipes are connected. A cancel in that
            # window makes asyncio kill only the direct child, leaving the
            # wrapper script and gptme running. Shield the spawn and finish
            # tree cleanup before propagating cancellation to the caller.
            tail_via_stdin = (
                transcript_tail_file is not None
                and not self._subagent_takes_transcript_flags
            )
            stdin_source = (
                open(transcript_tail_file, "rb")  # noqa: SIM115 - closed below
                if tail_via_stdin and transcript_tail_file is not None
                else None
            )
            spawn = asyncio.ensure_future(
                _spawn_subagent(
                    *cmd,
                    stdin=stdin_source or asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.workspace,
                    env=subagent_env,
                    start_new_session=True,
                )
            )
            if stdin_source is not None:
                # Popen dups the descriptor into the child synchronously.
                spawn.add_done_callback(lambda _f: stdin_source.close())
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                cleanup = asyncio.create_task(_kill_spawned_tree(spawn))
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        # Repeated cancel requests must not interrupt cleanup.
                        continue
                    except Exception:
                        break
                try:
                    cleanup.result()
                except Exception:
                    logger.exception("Subagent spawn cleanup failed")
                raise
            if on_started:
                on_started(time.monotonic())

            stdout_lines: list[str] = []
            stderr_lines: list[str] = []

            async def _read_stdout() -> None:
                assert process.stdout is not None
                async for raw in process.stdout:
                    line = raw.decode("utf-8", errors="replace").rstrip()
                    if line:
                        stdout_lines.append(line)
                        if on_progress:
                            on_progress(line, time.monotonic())

            async def _read_stderr() -> None:
                assert process.stderr is not None
                async for raw in process.stderr:
                    line = raw.decode("utf-8", errors="replace").rstrip()
                    if line:
                        stderr_lines.append(line)

            async def _wait_for_exit_and_drain() -> None:
                readers = (
                    asyncio.create_task(_read_stdout()),
                    asyncio.create_task(_read_stderr()),
                    asyncio.create_task(process.wait()),
                )
                drained = asyncio.gather(*readers)
                try:
                    while not drained.done():
                        await asyncio.wait((drained,), timeout=_EXIT_PIPE_DRAIN_SECONDS)
                        if readers[2].done():
                            readers[2].result()
                            # Exit, not a pause between writes, is the completion
                            # signal. Descendants may retain inherited pipes;
                            # allow buffered output to drain, but do not await
                            # their EOF or kill background work on success.
                            if not drained.done():
                                await asyncio.wait(
                                    (drained,), timeout=_EXIT_PIPE_DRAIN_SECONDS
                                )
                            break
                    if drained.done():
                        await drained
                finally:
                    for reader in readers:
                        if not reader.done():
                            reader.cancel()
                    # Consume cancellation/errors from the aggregate without
                    # suppressing cancellation of this coroutine itself.
                    await asyncio.gather(drained, *readers, return_exceptions=True)

            try:
                await asyncio.wait_for(
                    _wait_for_exit_and_drain(),
                    timeout=(
                        self.timeout
                        if _TIMEOUT_BINARY_AVAILABLE
                        else subprocess_timeout_seconds
                    ),
                )
            except asyncio.TimeoutError:
                _kill_process_tree(process)
                # on_completed is never called by the subprocess path when
                # Python's asyncio.wait_for fires, so pending.returncode stays
                # None.  Set it explicitly so _handle_subagent_result records
                # "timed_out" rather than "error" in recent_completions.
                if on_completed:
                    on_completed(124, time.monotonic())
                if _TIMEOUT_BINARY_AVAILABLE:
                    error_msg = (
                        "Subagent timed out at the emergency safety limit before it "
                        "could finish. Try a narrower, more specific question."
                    )
                else:
                    error_msg = (
                        "Subagent timed out before it could finish. "
                        "Try a narrower, more specific question."
                    )
                return ToolResult(
                    success=False,
                    output="",
                    error=error_msg,
                )
            except asyncio.CancelledError:
                _kill_process_tree(process)
                raise

            stdout_text = "\n".join(stdout_lines).strip()
            stderr_text = "\n".join(stderr_lines).strip()

            # Read the response file only after the wrapper has exited.
            if response_file.exists():
                output = response_file.read_text().strip()
                if output:
                    logger.info(
                        f"Subagent response ({len(output)} chars): {output[:200]}..."
                    )
                else:
                    output = stdout_text
                    logger.warning(
                        "Subagent wrote an empty response file, using stdout"
                    )
            else:
                # Fall back to stdout if no response file was written
                output = stdout_text
                logger.warning("Subagent did not write response file, using stdout")

            error = self._extract_error_text(stdout_text, stderr_text, output)

            output = _bound_output(output)

            if on_completed and process.returncode is not None:
                on_completed(process.returncode, time.monotonic())

            if process.returncode in _TIMEOUT_RETURNCODES:
                # The wrapper's timeout fired before the subagent could write a
                # clean response file. Surface a clear, actionable signal rather
                # than whatever stderr line happened to be last (often benign
                # SIGPIPE noise from an in-flight shell pipeline).
                logger.warning(
                    "Subagent timed out (exit %s) after producing %d chars of output",
                    process.returncode,
                    len(output),
                )
                return ToolResult(
                    success=False,
                    output=output,
                    error=(
                        "Subagent timed out before it could finish. "
                        "Try a narrower, more specific question."
                    ),
                )

            if process.returncode == _KILLED_RETURNCODE:
                logger.warning(
                    "Subagent was killed (exit %s) after producing %d chars of output",
                    process.returncode,
                    len(output),
                )
                return ToolResult(
                    success=False,
                    output=output,
                    error=(
                        "Subagent was killed before it could finish "
                        "(timeout or out-of-memory). "
                        "Try a narrower, more specific question."
                    ),
                )

            if process.returncode != 0:
                logger.error(
                    f"Subagent failed (exit {process.returncode}): {error or output[:200]}"
                )
                return ToolResult(
                    success=False,
                    output=output,
                    error=error or f"Exit code {process.returncode}",
                )

            completed_successfully = True
            return ToolResult(success=True, output=output, error=None)

        except FileNotFoundError:
            return ToolResult(
                success=False, output="", error=f"gptme not found at {self.gptme_path}"
            )
        except Exception as e:
            logger.error(f"Subagent error: {e}")
            return ToolResult(success=False, output="", error=str(e))
        finally:
            if process is not None:
                process.close(kill_tree=not completed_successfully)
            response_directory.cleanup()
            if transcript_tail_file is not None:
                transcript_tail_file.unlink(missing_ok=True)

    def _describe_pending(self, task_id: str, entry: PendingTask) -> dict:
        description = entry.description
        if len(description) > _MAX_TASK_PREVIEW:
            description = description[:_MAX_TASK_PREVIEW].rstrip() + "..."
        elapsed = max(0.0, time.monotonic() - entry.started_at)
        budget = (
            _FAST_MODE_BUDGET_SECONDS
            if entry.mode == "fast"
            else _SMART_MODE_BUDGET_SECONDS
        )
        now = time.monotonic()
        result: dict = {
            "task_id": task_id,
            "task": description,
            "mode": entry.mode,
            "elapsed_seconds": round(elapsed, 1),
            "budget_seconds": budget,
            "remaining_seconds": round(max(0.0, budget - elapsed), 1),
            "stage": self._pending_stage(entry),
            "lifecycle": classify_lifecycle(
                first_meaningful_at=entry.first_meaningful_at,
                last_meaningful_at=entry.last_meaningful_at,
                now=now,
            ),
        }
        if entry.model:
            result["model"] = entry.model
        timings = self._timing_breakdown(entry)
        if timings:
            result["timings"] = timings
        if entry.last_output:
            result["last_output"] = entry.last_output[:200]
        progress = bound_progress(list(entry.progress))
        if progress:
            result["progress"] = progress
        if entry.last_meaningful_at is not None:
            result["last_progress_age_seconds"] = self._round_seconds(
                now - entry.last_meaningful_at
            )
        return result

    async def _cancel_task(self, task_id: str, entry: PendingTask) -> dict:
        # Claim cancellation before yielding: concurrent requests must not
        # interrupt cleanup twice or announce the same cancellation twice.
        # Check the claim first: the cancelled task records completed_at while
        # its first request is still waiting for cleanup.
        if entry.cancel_requested and not entry.task.done():
            return {"task_id": task_id, "cancelled": False, "cancelling": True}
        if entry.task.done():
            # Nothing left to cancel. Reclaim the entry: a task that ended with
            # an exception (e.g. delivery raising on the success path) never
            # reaches _run_subagent's own pop, and would otherwise linger in
            # _pending_tasks as an uncancellable, unlisted zombie.
            self._pending_tasks.pop(task_id, None)
            return {"task_id": task_id, "cancelled": False}
        if entry.completed_at is not None:
            # The work finished; only the result delivery is outstanding.
            # Cancelling now would discard a real result and report a
            # cancellation that never happened. Keep the entry so the delivery
            # stays visible to subagent_status; _run_subagent bounds the
            # delivery and pops the entry itself.
            return {"task_id": task_id, "cancelled": False, "completed": True}
        entry.cancel_requested = True
        entry.task.cancel()
        try:
            await entry.task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001 - report anything else back
            logger.warning(f"Task {task_id} raised during cancel: {e}")
        self._pending_tasks.pop(task_id, None)
        return {"task_id": task_id, "cancelled": entry.task.cancelled()}

    async def handle_function_call(
        self, name: str, arguments: dict, *, call_id: str | None = None
    ) -> dict:
        """Handle an OpenAI function call and record it for the call archive.

        Each call becomes one bounded ``tool_calls`` item (time, name,
        arguments, status, duration and a result summary), so a call record
        shows what the agent did, not only what was said (gptme-contrib#3221).
        """
        started = time.monotonic()
        item: dict[str, object] = {
            "at": utc_now_iso(),
            "name": name,
            # Search receipts deliberately exclude queries, paths and excerpts.
            "arguments": bounded_json(
                {"redacted": True} if name in _REDACTED_TOOL_NAMES else arguments,
                MAX_TOOL_ARGUMENTS_CHARS,
            ),
        }
        if call_id is not None:
            item["call_id"] = call_id
        self._tool_calls.append(item)
        self._tool_calls_changed()
        try:
            result = await self._dispatch_function_call(name, arguments)
        except asyncio.CancelledError:
            item["status"] = "cancelled"
            raise
        except BaseException:
            # Not only Exception: a KeyboardInterrupt/SystemExit must not leave
            # the record reporting the call as still in_progress.
            item["status"] = "error"
            raise
        else:
            is_error = isinstance(result, dict) and (
                "error" in result
                or result.get("status") in ("error", "not_found", "not_supported")
            )
            item["status"] = "error" if is_error else "ok"
            item["result"] = bounded_json(
                _archived_result(name, result), MAX_TOOL_RESULT_CHARS
            )
            if name == "subagent" and isinstance(result, dict):
                task_id = result.get("task_id")
                if task_id is not None:
                    item["task_id"] = task_id
                    if self.lookup_runner is None and self._subagent_takes_log_name:
                        item["log"] = self.subagent_log_name(task_id)
                    pending = self._pending_tasks.get(task_id)
                    if pending is not None:
                        track_call_record(self, item, pending)
                        item["mode"] = pending.mode
                        if pending.model is not None:
                            item["model"] = pending.model
            return result
        finally:
            item["duration_s"] = round(time.monotonic() - started, 3)
            self._tool_calls_changed()

    def _tool_calls_changed(self) -> None:
        """Tell the live transcript sink; its failure must not fail the tool call."""
        if self.on_tool_calls_changed is None:
            return
        try:
            self.on_tool_calls_changed()
        except Exception:
            logger.warning("on_tool_calls_changed failed", exc_info=True)

    def get_tool_calls(self) -> list[dict[str, object]]:
        """Return a copy of this call's recorded tool-call items.

        A call that is still running when the record is snapshotted (for
        example one outliving the disconnect grace) has no ``status`` yet;
        report it as ``in_progress`` rather than as a status-less entry.
        """
        calls = [dict(item) for item in self._tool_calls]
        for call in calls:
            call.setdefault("status", "in_progress")
        return calls

    async def _dispatch_function_call(self, name: str, arguments: dict) -> dict:
        """Dispatch one OpenAI function call.

        Dispatches subagent tasks asynchronously and returns immediately.
        """
        if self.operator is not None and name != "hangup":
            return await self.operator.tool(name, arguments)
        # Activity means an attempt, not success. Keep polling and hangup
        # silent, and leave subagent dispatch to its existing lifecycle cue.
        if cue := _DIRECT_TOOL_CUES.get(name):
            self._dispatch_cue(cue, self.on_activity or self.on_dispatch)

        if name == "subagent":
            task = arguments.get("task", "")
            if not task:
                return {"error": "No task provided"}

            mode = arguments.get("mode", "fast")
            if mode not in ("fast", "smart"):
                mode = "fast"
            # Resolve here, not in the background task: the archived tool-call
            # record reads this value as soon as the dispatch receipt returns.
            model = self._subagent_model_for(mode)

            # Assign task ID and dispatch in background
            self._task_counter += 1
            task_id = f"task-{self._task_counter}"

            bg_task = asyncio.create_task(self._run_subagent(task_id, task, mode=mode))
            self._pending_tasks[task_id] = PendingTask(
                task=bg_task,
                description=task,
                mode=mode,
                started_at=time.monotonic(),
                model=model,
            )

            # The cue is best-effort: the subagent is already running, so a
            # transport failure must not hide its dispatch receipt.
            self._dispatch_cue("dispatch", self.on_dispatch)

            return {
                "status": "dispatched",
                "task_id": task_id,
                "message": (
                    "Async lookup dispatched. Its result will be delivered to "
                    "the call automatically: do not poll subagent_status for "
                    "it, and do not give the substantive answer before it."
                ),
            }

        if name == "subagent_status":
            pending = [
                self._describe_pending(tid, entry)
                for tid, entry in self._pending_tasks.items()
                if not entry.task.done()
            ]
            recent = list(self._recent_completions)
            return {
                "status": "ok",
                "pending_count": len(pending),
                "pending": pending,
                "recent_completions": recent,
            }

        if name == "subagent_cancel":
            task_id_arg: str | None = arguments.get("task_id")
            if task_id_arg:
                entry = self._pending_tasks.get(task_id_arg)
                if entry is None or entry.task.done():
                    if entry is not None:
                        # A task that ended with an exception never reaches
                        # _run_subagent's own pop. Reclaim it here so it cannot
                        # linger as an unlisted zombie.
                        self._pending_tasks.pop(task_id_arg, None)
                    return {
                        "status": "not_found",
                        "task_id": task_id_arg,
                        "message": (
                            f"No pending subagent task with id {task_id_arg}. "
                            "Use subagent_status to list pending tasks."
                        ),
                    }
                result = await self._cancel_task(task_id_arg, entry)
                if result["cancelled"]:
                    status = "cancelled"
                    self._dispatch_cue("cancel", self.on_cancel)
                elif result.get("cancelling"):
                    status = "cancelling"
                else:
                    status = "not_pending"
                response: dict = {"status": status, **result}
                if result.get("completed"):
                    response["message"] = (
                        f"Subagent task {task_id_arg} already finished; its result "
                        "is still being delivered."
                    )
                return response

            # No task_id — cancel all pending
            targets = [
                (tid, entry)
                for tid, entry in list(self._pending_tasks.items())
                if not entry.task.done()
            ]
            if not targets:
                return {
                    "status": "no_pending",
                    "message": "No subagent tasks are currently running.",
                }
            results = [await self._cancel_task(tid, entry) for tid, entry in targets]
            cancelled = [result for result in results if result["cancelled"]]
            cancelling = [r["task_id"] for r in results if r.get("cancelling")]
            completed = [r["task_id"] for r in results if r.get("completed")]
            if cancelled:
                self._dispatch_cue("cancel", self.on_cancel)
            all_response: dict = {
                "status": "cancelled_all",
                "cancelled_count": len(cancelled),
                "cancelled": cancelled,
            }
            if cancelling:
                all_response["cancelling"] = cancelling
            if completed:
                all_response["completed"] = completed
            if not cancelled:
                if cancelling:
                    all_response["status"] = "cancelling"
                else:
                    all_response["status"] = "no_pending"
                    if completed:
                        all_response["message"] = (
                            "No running subagent task was cancelled; "
                            f"{len(completed)} already finished and "
                            "the result is still being delivered."
                        )
                    else:
                        all_response["message"] = (
                            "No running subagent task was cancelled."
                        )
            return all_response

        if name == "hangup":
            reason = arguments.get("reason") or None
            logger.info("Hangup requested (reason=%s)", reason or "<none>")
            if self.on_hangup is None:
                return {
                    "status": "not_supported",
                    "message": (
                        "Hang-up is not wired up on this server; "
                        "the call will end when the caller hangs up."
                    ),
                }
            question = self._owed_hangup_question()
            if question:
                logger.info("Hangup deferred once for an unasked question")
                return {
                    "status": "question_pending",
                    "question": question,
                    "message": (
                        "The call is still open. Ask the caller exactly this "
                        "question now, then wait for the answer. On a clear yes, "
                        "call fulfill_planned_call and then hangup. On no, "
                        "silence or another goodbye, call hangup: the later "
                        "call stays scheduled."
                    ),
                }
            # Register the background teardown before returning. Deferring this
            # callback races with caller speech cancelling a pending hangup.
            await self.on_hangup(reason)
            return {
                "status": "hanging_up",
                # Caller speech can cancel the pending hangup after this
                # receipt, so tell the model how to recover.
                "message": (
                    "Ending the call shortly. If the caller speaks before it "
                    "ends, the hangup is cancelled: call hangup again once "
                    "they are done."
                ),
            }

        if name == "handoff_to_agent":
            to_agent = arguments.get("to_agent", "")
            reason = arguments.get("reason", "")
            context_summary = arguments.get("context_summary") or None
            logger.info(
                "Handoff requested (to_agent=%s, reason=%s)",
                to_agent,
                reason or "<none>",
            )
            if self.on_handoff is None:
                return {
                    "status": "not_supported",
                    "message": (
                        "Handoff is not configured on this server. "
                        "Set GPTME_VOICE_HANDOFF_DIR to enable cross-agent transfers."
                    ),
                }
            result = await self.on_handoff(to_agent, reason, context_summary)
            return result

        if name == "look":
            if self.vision_bridge is None:
                return {"error": "No camera is connected to this session."}
            prompt = arguments.get("prompt") or "Describe what you see, briefly."
            if not isinstance(prompt, str):
                return {"error": "Invalid arguments for look: prompt must be text."}
            return await self.vision_bridge.look(prompt)

        if name == "fulfill_planned_call":
            if self.on_fulfill_planned_call is None:
                return {
                    "error": "No authenticated planned call is offered on this session."
                }
            return self.on_fulfill_planned_call(arguments)

        if name == "workspace_search":
            filters = {}
            for key in ("include_paths", "exclude_paths"):
                value = arguments.get(key)
                if isinstance(value, list):
                    # Models fill an optional list with [""] to mean "no
                    # filter"; the validator would refuse the whole search.
                    value = [v for v in value if v != ""]
                if value is not None and value != []:
                    filters[key] = value
            if self.rag is None or not self.rag.enabled:
                self._log_workspace_search(None, filters, 0.0, status="unavailable")
                return {"error": "workspace_search is not enabled on this server."}
            query = arguments.get("query") or ""
            if not isinstance(query, str) or not query.strip():
                self._log_workspace_search(
                    None,
                    filters,
                    0.0,
                    status="invalid_query",
                )
                return {"error": "No query provided"}
            n_results = arguments.get("n_results", 5)
            try:
                n_results_int = int(n_results)
            except (TypeError, ValueError):
                n_results_int = 5
            started = time.monotonic()
            try:
                result = await self.rag.search(
                    query.strip(), n_results=n_results_int, **filters
                )
            except asyncio.CancelledError:
                # Cancellation is a BaseException, so the handler below never
                # sees it: an interrupted lookup must still leave a receipt.
                self._log_workspace_search(
                    None,
                    filters,
                    (time.monotonic() - started) * 1000.0,
                    status="cancelled",
                )
                raise
            except Exception as exc:
                # A failed lookup must still leave a receipt: otherwise the
                # absence of a line cannot be told apart from a lookup that
                # never ran, which is the correlation gap this log closes.
                self._log_workspace_search(
                    None,
                    filters,
                    (time.monotonic() - started) * 1000.0,
                    error=exc,
                )
                raise
            self._log_workspace_search(
                result, filters, (time.monotonic() - started) * 1000.0
            )
            if isinstance(result, dict):
                for hit in result.get("results") or []:
                    if isinstance(hit, dict) and hit.get("source"):
                        source = str(hit["source"])
                        recent_journal = (
                            result.get("coverage", {}).get("mode") == "recent_journals"
                            and result.get("backend") != "injected"
                        )
                        self._searched_sources[source] = (
                            self._searched_sources.get(source, False) or recent_journal
                        )
            return result

        if name == "web_search":
            if not self.web_search_allowed or not web_search_enabled():
                return {"error": "web_search is not enabled for this caller."}
            query = arguments.get("query")
            if not isinstance(query, str) or not query.strip():
                return {"error": "No query provided"}
            return await run_web_search(query)

        if name == "workspace_read":
            if self.rag is None or not self.rag.enabled:
                return {"error": "workspace_read is not enabled on this server."}
            path = arguments.get("path")
            if not isinstance(path, str) or path not in self._searched_sources:
                return {
                    "error": (
                        "Only a source path that workspace_search returned in this "
                        "call can be read; search for the file first."
                    )
                }
            try:
                offset = int(arguments.get("offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            return await self.rag.read(
                path, offset, recent_journal=self._searched_sources[path]
            )

        if name.startswith("body_"):
            return await self._handle_body_call(name, arguments)

        return {"error": f"Unknown function: {name}"}

    @staticmethod
    def _log_workspace_search(
        result: object,
        filters: Mapping[str, Any],
        elapsed_ms: float,
        error: BaseException | None = None,
        status: str | None = None,
    ) -> None:
        """Log one receipt per workspace_search lookup.

        The service log otherwise shows only the requested arguments, so after a
        call there is no way to tell a real filtered lookup from a silent
        recency fallback, or a bounded corpus from an ungranted selector. Those
        are exactly the fields an operator needs to correlate a call with the
        retrieval that answered it.

        Every path emits exactly one receipt — success, a failed lookup
        (``status=error``), a cancelled one (``status=cancelled``), an empty
        query (``status=invalid_query``) or a disabled retriever
        (``status=unavailable``) — so "no receipt" unambiguously means the
        bridge never handled the call.
        The fields are also attached as ``extra={"workspace_search": ...}`` so
        tests and log processors read typed values instead of the rendered
        string (a missing value renders as ``None`` and would pass a substring
        assertion).
        """
        # Keep user text and workspace paths out of the receipt, including its
        # structured payload. Correlate with the existing request log instead.
        fields: dict[str, Any] = {
            f"{key}_count": len(value) if isinstance(value, list | tuple) else None
            for key, value in filters.items()
        }
        fields.update(
            {
                "status": "error" if error is not None else status,
                "backend": None,
                "mode": None,
                "selected_files": None,
                "results": None,
                "elapsed_ms": round(elapsed_ms, 1),
            }
        )
        if error is not None:
            fields["error"] = type(error).__name__
        elif status is not None:
            pass
        elif isinstance(result, Mapping):
            coverage = result.get("coverage")
            coverage = coverage if isinstance(coverage, Mapping) else {}
            # A rejected request (e.g. a path filter the validator refuses) comes
            # back as {"error": ...} with no status; "unknown" would read as a
            # lookup that gave no signal rather than one that was refused.
            fields["status"] = result.get("status") or (
                "error" if result.get("error") else "unknown"
            )
            fields["backend"] = result.get("backend")
            fields["mode"] = coverage.get("mode")
            fields["selected_files"] = coverage.get("selected_files")
            fields["results"] = len(result.get("results") or [])
        else:
            fields["status"] = "ok"
            fields["result_type"] = type(result).__name__
        logger.info(
            "workspace_search() include_paths_count=%s exclude_paths_count=%s "
            "status=%s backend=%s mode=%s selected=%s results=%s elapsed=%.0fms",
            fields.get("include_paths_count", 0),
            fields.get("exclude_paths_count", 0),
            fields["status"],
            fields["backend"],
            fields["mode"],
            fields["selected_files"],
            fields["results"],
            elapsed_ms,
            extra={"workspace_search": fields},
        )

    @staticmethod
    def _clamp(value: float, limit: float) -> float:
        return max(-limit, min(limit, value))

    async def _handle_body_call(self, name: str, arguments: dict) -> dict:
        """Route body_* tools to the configured body adapter.

        Direct, low-latency path by design: motion goals (especially
        body_stop) must not round-trip through subagent dispatch. Numeric
        inputs are clamped to conservative envelopes here so a confused
        model cannot request a 500 m climb; the autopilot's own failsafes
        and geofence remain the final safety authority.
        """
        adapter = self.body_adapter
        if adapter is None:
            return {
                "error": (
                    "No body is connected to this session, so there is nothing to move."
                )
            }

        async def _call(awaitable: Awaitable[_T]) -> _T:
            return await asyncio.wait_for(awaitable, timeout=self.body_call_timeout_s)

        try:
            await _call(adapter.ensure_connected())
        except asyncio.TimeoutError:
            logger.error(
                "Body adapter connect timed out after %.1fs",
                self.body_call_timeout_s,
            )
            return {"error": "Could not reach the body before the timeout."}
        except Exception as e:
            logger.error("Body adapter connect failed: %s", e)
            return {"error": f"Could not reach the body: {e}"}

        caps = adapter.capabilities
        try:
            if name == "body_status":
                return {
                    "status": "ok",
                    "telemetry": adapter.telemetry(),
                    "characteristics": adapter.characteristics(),
                }
            if name == "body_stop" and "move" in caps:
                return await _call(adapter.stop())
            if name == "body_return_home" and "move" in caps:
                return await _call(adapter.return_home())
            if name == "body_takeoff" and "altitude" in caps:
                if adapter.telemetry().get("in_air") is True:
                    return {
                        "error": (
                            "Already in the air; refuse takeoff. "
                            "Use body_move, body_goto, or body_land."
                        )
                    }
                altitude = float(arguments.get("altitude_m", 2.5))
                altitude = max(1.0, min(self.body_max_altitude_m, altitude))
                return await _call(adapter.takeoff(altitude))
            if name == "body_land" and "altitude" in caps:
                return await _call(adapter.land())
            if name == "body_move" and "move" in caps:
                forward = self._clamp(
                    float(arguments.get("forward_m", 0.0)), self.body_max_move_m
                )
                right = self._clamp(
                    float(arguments.get("right_m", 0.0)), self.body_max_move_m
                )
                up = self._clamp(
                    float(arguments.get("up_m", 0.0)), self.body_max_altitude_m
                )
                raw_position = adapter.telemetry().get("position")
                position = raw_position if isinstance(raw_position, dict) else {}
                current_altitude = position.get("relative_altitude_m")
                if current_altitude is None:
                    # Without a relative-altitude fix the absolute ceiling
                    # cannot be enforced. Climbing is fail-closed; descent
                    # and level flight still go through (clamped up <= 0).
                    if up > 0:
                        return {
                            "error": (
                                "Cannot climb: current altitude unknown. "
                                "Refuse to exceed the altitude ceiling without telemetry."
                            )
                        }
                else:
                    # Floor at 0 m so "descend" on the ground is a no-op, not
                    # a forced climb to the old 1 m takeoff floor.
                    target_altitude = max(
                        0.0,
                        min(self.body_max_altitude_m, float(current_altitude) + up),
                    )
                    up = target_altitude - float(current_altitude)
                return await _call(adapter.move(forward, right, up))
            if name == "body_goto" and "move" in caps:
                lat = float(arguments["latitude_deg"])
                lon = float(arguments["longitude_deg"])
                altitude_arg = arguments.get("altitude_m")
                goto_alt: float | None = None
                if altitude_arg is not None:
                    goto_alt = max(
                        1.0, min(self.body_max_altitude_m, float(altitude_arg))
                    )
                return await _call(adapter.goto(lat, lon, goto_alt))
            if name == "body_turn" and "rotate" in caps:
                yaw = self._clamp(float(arguments.get("yaw_deg", 0.0)), 180.0)
                return await _call(adapter.turn(yaw))
            if name == "body_interact" and "interact" in caps:
                return await _call(adapter.interact())
        except (KeyError, TypeError, ValueError) as e:
            return {"error": f"Invalid arguments for {name}: {e}"}
        except asyncio.TimeoutError:
            logger.error(
                "Body call %s timed out after %.1fs",
                name,
                self.body_call_timeout_s,
            )
            return {"error": f"{name} timed out before the body responded."}
        except Exception as e:  # noqa: BLE001 - report body errors to the model
            logger.error("Body call %s failed: %s", name, e)
            return {"error": f"{name} failed: {e}"}

        return {
            "error": (
                f"{name} is not available on this body "
                f"(capabilities: {sorted(caps) or 'none'})."
            )
        }

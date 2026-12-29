"""Execution utilities for running gptme."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# Global log directory (not in workspace to prevent Issue #151 recursive grep)
GLOBAL_LOG_DIR = Path.home() / ".cache" / "gptme" / "logs"
GLOBAL_LOG_DIR.mkdir(parents=True, exist_ok=True)


class ExecutionResult:
    """Result from gptme execution."""

    def __init__(
        self,
        exit_code: int,
        timed_out: bool = False,
        trajectory_path: Path | None = None,
        tmpdir: Path | None = None,
    ):
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.success = exit_code == 0
        # Path to conversation.jsonl written by this gptme session (if any).
        # Populated when GPTME_LOGS_HOME isolation is used — lets callers
        # record the session via post_session() without fragile mtime searches.
        self.trajectory_path = trajectory_path
        # Temporary directory holding the isolated gptme session logs.
        # Owned by this result; caller must call cleanup_tmpdir() after
        # post_session() has ingested the trajectory, or use the context
        # manager form.
        self.tmpdir = tmpdir

    def cleanup_tmpdir(self) -> None:
        """Delete the isolated gptme session logs directory.

        Call this after post_session() has processed trajectory_path to avoid
        accumulating stale tmpdir entries across many runs.
        """
        if self.tmpdir and self.tmpdir.exists():
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None


def _kill_process_group(proc: subprocess.Popen, grace: float = 5.0) -> None:
    """SIGTERM the process group led by ``proc``, then SIGKILL after ``grace``."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while True:
            # Reap the wrapper, but check the group separately: a child can
            # ignore SIGTERM even when bash has already exited.
            proc.poll()
            os.killpg(proc.pid, 0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.killpg(proc.pid, signal.SIGKILL)
                break
            time.sleep(min(0.05, remaining))
    except ProcessLookupError:
        pass
    # Always reap the direct child, including when the group already vanished.
    proc.wait()


@contextmanager
def _sigterm_raises() -> Iterator[Callable[[], None]]:
    """Turn a default-action SIGTERM/SIGHUP into ``SystemExit`` inside the block.

    A child in its own session no longer gets a signal sent to our process group
    (``timeout 600 gptme-runloops run ...``), so we must live long enough to kill
    it. Handlers installed by the caller are left alone, and only the main thread
    can install one.

    Yields ``hold``: call it before cleaning up, so a signal waits for the end of
    the block instead of interrupting the kill. The first signal also holds later
    ones, because it starts the cleanup itself.
    """
    held = False
    received: int | None = None

    def _hold() -> None:
        nonlocal held
        held = True

    def _exit(signum: int, _frame: object) -> None:
        nonlocal received
        received = received or signum
        if held:
            return
        _hold()
        raise SystemExit(128 + signum)

    installed = []
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) is signal.SIG_DFL:
                signal.signal(sig, _exit)
                installed.append(sig)
    try:
        yield _hold
    finally:
        for sig in installed:
            signal.signal(sig, signal.SIG_DFL)
        if received is not None:
            # Die by the signal, as the default action would have: a supervisor
            # sees a stop, not exit status 128 + signum.
            os.kill(os.getpid(), received)


def _drain(proc: subprocess.Popen[str], grace: float = 5.0) -> tuple[str, str]:
    """Output captured from a killed ``proc``.

    Bounded: a descendant that left the process group can hold the pipes open.
    """

    def _text(data: str | bytes | None) -> str:
        return data.decode(errors="replace") if isinstance(data, bytes) else data or ""

    try:
        out, err = proc.communicate(timeout=grace)
    except subprocess.TimeoutExpired as e:
        return _text(e.output), _text(e.stderr)
    return out, err


def run_captured(
    cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run(capture_output=True, timeout=)`` that stops the whole tree.

    ``subprocess.run`` kills only the direct child on timeout, so tool processes
    started by an agent CLI keep editing the workspace after the loop reported the
    timeout and released its lock. Here the child leads its own session and the
    process group is killed. The raised ``TimeoutExpired`` carries the text
    captured so far in ``output`` and ``stderr``.
    """
    with _sigterm_raises() as hold_signals:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # A kill can cut a multi-byte character in half.
            errors="replace",
            start_new_session=True,
        )
        timed_out = False
        try:
            # Nested, so a signal that lands after the timeout but before the
            # hold still reaches the kill below: a sibling ``except`` does not
            # catch what is raised inside this handler.
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                hold_signals()
                timed_out = True
        except BaseException:
            # Also for Ctrl-C: a SIGTERM during the SIGTERM->SIGKILL wait must
            # not cut the kill short.
            hold_signals()
            _kill_process_group(proc)
            raise
        if timed_out:
            _kill_process_group(proc)
            out, err = _drain(proc)
            raise subprocess.TimeoutExpired(cmd, timeout, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def execute_gptme(
    prompt: str,
    workspace: Path,
    timeout: int,
    non_interactive: bool = True,
    shell_timeout: int | None = None,
    env: dict | None = None,
    run_type: str = "run",
    tools: str | None = None,
    model: str | None = None,
    tool_format: str | None = None,
) -> ExecutionResult:
    """Execute gptme with the given prompt.

    Args:
        prompt: Prompt text to pass to gptme
        workspace: Working directory for execution
        timeout: Maximum execution time in seconds
        non_interactive: Run in non-interactive mode
        shell_timeout: Hard shell timeout in seconds. Defaults to inherited
            GPTME_SHELL_TIMEOUT, replacing unset/empty or legacy 120 with 600
            to leave room for the 120-second foreground promotion timeout.
            Explicit env overrides take precedence over this argument.
        env: Additional environment variables
        run_type: Type of run (for log file naming)
        tools: Tool allowlist string (e.g. "gptodo,save,append")
        model: Model override (e.g. "openai-subscription/gpt-5.3-codex")
        tool_format: Tool format override (markdown/xml/tool)

    Returns:
        ExecutionResult with exit code and status
    """
    # Create global log file for this run
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_file = GLOBAL_LOG_DIR / f"{run_type}-{timestamp}.log"
    # Create temporary prompt file
    prompt_file = workspace / f".gptme-prompt-{os.getpid()}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    # Isolate gptme session logs to a private tmpdir so trajectory discovery is
    # reliable. When gptme runs with --workspace pointing to a dir that has an
    # [agent] section in gptme.toml, it ignores --name and creates random
    # YYYY-MM-DD-adjective-noun "petname" directories instead — breaking any
    # pattern-based lookup. GPTME_LOGS_HOME redirects all logs for this process
    # to a known private dir, making the conversation.jsonl always findable.
    gptme_logs_dir = Path(tempfile.mkdtemp(prefix="gptme-session-"))

    try:
        # Build gptme command
        # Find gptme in PATH (typically pipx-managed)
        gptme_path = shutil.which("gptme")
        if not gptme_path:
            raise RuntimeError(
                "gptme not found in PATH. Install with: pipx install gptme"
            )
        cmd = [gptme_path]
        if non_interactive:
            cmd.append("--non-interactive")

        if model:
            cmd.extend(["--model", model])

        if tool_format:
            cmd.extend(["--tool-format", tool_format])

        if tools:
            cmd.extend(["--tools", tools])

        # this line is essential for the prompt file path to not be mistaken for a command
        cmd.append("'Here is the prompt to follow:'")

        # The @ includes the file's contents in the initial message. Without it,
        # gptme 0.36 and later send only the path.
        cmd.append(f"@{prompt_file}")

        # Set up environment
        run_env = os.environ.copy()
        if shell_timeout is not None:
            run_env["GPTME_SHELL_TIMEOUT"] = str(shell_timeout)
        elif run_env.get("GPTME_SHELL_TIMEOUT", "") in ("", "120"):
            # A hard kill at the foreground timeout races background promotion.
            run_env["GPTME_SHELL_TIMEOUT"] = "600"
        run_env["GPTME_CHAT_HISTORY"] = "true"

        if env:
            run_env.update(env)

        # Must be set after caller env merge so it cannot be clobbered.
        run_env["GPTME_LOGS_HOME"] = str(gptme_logs_dir)

        # Use tee to stream output to both terminal and log file (-a: keep the
        # header written below; plain tee truncates it)
        # This gives us real-time journald logging AND complete log file
        # Use shlex.join for proper escaping to prevent command injection
        cmd_with_tee = f"{shlex.join(cmd)} 2>&1 | tee -a {shlex.quote(str(log_file))}"

        # Write header to log file first
        with log_file.open("w", encoding="utf-8") as f:
            f.write(f"=== {run_type} run at {timestamp} ===\n")
            f.write(f"Working directory: {workspace}\n")
            f.write(f"Command: {' '.join(cmd)}\n")
            f.write(f"Timeout: {timeout}s\n")
            f.write(f"Shell timeout: {run_env['GPTME_SHELL_TIMEOUT']}s\n\n")
            f.write("=== Output ===\n")

        trajectory_path: Path | None = None
        timed_out = False

        # Execute with tee - streams to both stdout and log file.
        # `bash -o pipefail` is load-bearing: without it the pipeline status is
        # tee's status (always 0), so a failed or rate-limited gptme run
        # (exit 75) would be recorded as success. The whole pipeline must run
        # inside the pipefail shell — `bash -o pipefail -c '<child>' | tee`
        # would still leave the outer shell owning the pipeline.
        #
        # The pipeline runs in its own session so a timeout can kill the whole
        # process group: subprocess.run(timeout=) kills only the bash wrapper,
        # leaving gptme and tee orphaned and still editing the workspace after
        # the loop has reported the timeout and released its lock.
        proc = subprocess.Popen(
            ["bash", "-o", "pipefail", "-c", cmd_with_tee],
            cwd=workspace,
            env=run_env,
            start_new_session=True,
        )
        try:
            exit_code = proc.wait(timeout=timeout)

            # Append exit code
            with log_file.open("a", encoding="utf-8") as f:
                f.write("\n=== Execution completed ===\n")
                f.write(f"Exit code: {exit_code}\n")

        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            # Log timeout to file (append to preserve tee output)
            with log_file.open("a", encoding="utf-8") as f:
                f.write("\n=== Execution timed out ===\n")
                f.write(f"Status: TIMED OUT after {timeout}s\n")

            print(f"ERROR: Execution timed out after {timeout}s", file=sys.stderr)
            exit_code = 124
            timed_out = True
        except BaseException:
            # e.g. KeyboardInterrupt: the detached group would outlive us.
            _kill_process_group(proc)
            raise

        # Discover conversation.jsonl written by this session.
        # gptme creates one session dir per run under GPTME_LOGS_HOME.
        trajs = sorted(gptme_logs_dir.rglob("conversation.jsonl"))
        if trajs:
            selected_traj = trajs[0]
            if len(trajs) > 1:
                with log_file.open("a", encoding="utf-8") as f:
                    f.write("\n=== Multiple conversation.jsonl files found ===\n")
                    f.write(f"Using: {selected_traj}\n")
                    f.write("All candidates:\n")
                    for traj in trajs:
                        f.write(f"- {traj}\n")

            durable_session_dir = Path(
                tempfile.mkdtemp(
                    prefix=f"{run_type}-{timestamp}-session-",
                    dir=GLOBAL_LOG_DIR,
                )
            )
            trajectory_path = durable_session_dir / "conversation.jsonl"
            shutil.copy2(selected_traj, trajectory_path)

        return ExecutionResult(
            exit_code=exit_code,
            timed_out=timed_out,
            trajectory_path=trajectory_path,
            tmpdir=gptme_logs_dir,
        )

    finally:
        # Clean up prompt file and the private GPTME_LOGS_HOME staging dir.
        # trajectory_path points to a durable copy under GLOBAL_LOG_DIR;
        # cleanup_tmpdir() on the result is a no-op since the dir is gone.
        if prompt_file.exists():
            prompt_file.unlink()
        shutil.rmtree(gptme_logs_dir, ignore_errors=True)

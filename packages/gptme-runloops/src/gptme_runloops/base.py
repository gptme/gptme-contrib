"""Base class for all run loop types."""

import json
import random
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from gptme_runloops.utils.execution import ExecutionResult
from gptme_runloops.utils.executor import Executor, GptmeExecutor
from gptme_runloops.utils.git import git_pull_with_retry
from gptme_runloops.utils.lock import RunLoopLock
from gptme_runloops.utils.logging import (
    get_logger,
    log_execution_end,
    log_execution_start,
)
from gptme_runloops.utils.state import atomic_write_text

# Backoff schedule for consecutive-failure detection.
# Each entry: (failure_threshold, skip_n, out_of, description)
# "skip_n out_of out_of" means skip the run with probability skip_n/out_of.
# Entries are checked from most severe to least severe.
BACKOFF_SCHEDULE = [
    (8, 7, 8, "skip 7/8 runs (~40 min between attempts)"),
    (5, 3, 4, "skip 3/4 runs (~20 min between attempts)"),
    (3, 1, 2, "skip 1/2 runs (~10 min between attempts)"),
]


class WorkCheckError(Exception):
    """Raised by has_work() when it cannot tell whether there is work.

    run() then logs the message and exits non-zero, instead of reporting
    "no work" or starting a session for work that may not exist.
    """


class BaseRunLoop(ABC):
    """Base class for all run loop types.

    Provides common infrastructure:
    - Lock management to prevent concurrent runs
    - Structured logging
    - Git operations with retry
    - gptme execution with timeout
    - Cleanup and error handling
    - Consecutive-failure backoff (opt-in via work_hash in subclasses)

    Subclasses override:
    - generate_prompt(): Create run-specific prompt
    - pre_run(): Run-specific preparation
    - post_run(): Run-specific cleanup

    To enable backoff, subclasses call:
    - _check_backoff(work_hash) in has_work() — returns True if run should be skipped
    - _record_backoff_success() in post_run() when work was resolved
    - _record_backoff_failure(work_hash) in post_run() when same work persists
    """

    def __init__(
        self,
        workspace: Path,
        run_type: str,
        timeout: int = 3000,
        lock_wait: bool = False,
        model: str | None = None,
        tool_format: str | None = None,
        executor: Executor | None = None,
    ):
        """Initialize run loop.

        Args:
            workspace: Path to workspace directory
            run_type: Type of run (for logging and locking)
            timeout: Maximum execution time in seconds
            lock_wait: Whether to wait for lock or fail immediately
            model: Model override (e.g. "openai-subscription/gpt-5.3-codex")
            tool_format: Tool format override (markdown/xml/tool)
            executor: Backend executor (default: GptmeExecutor)
        """
        self.workspace = Path(workspace)
        self.run_type = run_type
        self.timeout = timeout
        self.lock_wait = lock_wait
        self.model = model
        self.tool_format = tool_format
        self.executor = executor or GptmeExecutor()

        # Initialize utilities
        lock_dir = self.workspace / "logs"
        self.lock = RunLoopLock(lock_dir, run_type)
        self.logger = get_logger(run_type)

        self._start_time: float | None = None
        self._work_description: str | None = None  # Description of work found

    # Subclasses may override to set a fixed CASCADE category for this run type.
    # None means category is inferred from trajectory signals (the default).
    _category: str | None = None

    # --- Backoff infrastructure ---

    @property
    def _backoff_state_file(self) -> Path:
        """Path to the backoff state file for this run type."""
        return self.workspace / "state" / f"{self.run_type}-backoff.json"

    def _load_backoff_state(self) -> dict[str, Any]:
        """Load backoff state from disk."""
        if self._backoff_state_file.exists():
            try:
                data = json.loads(self._backoff_state_file.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):  # JSON and UTF-8 decode errors
                return {}
        return {}

    def _save_backoff_state(self, state: dict[str, Any]) -> None:
        """Save backoff state atomically.

        A run-type's :class:`RunLoopLock` serializes read-modify-write access;
        atomic replacement additionally prevents a killed writer from leaving
        truncated JSON for the next run.
        """
        atomic_write_text(self._backoff_state_file, json.dumps(state))

    def _check_backoff(self, work_hash: str) -> bool:
        """Check if this run should be skipped due to consecutive failures.

        Call this in has_work() after computing a hash of the current work.
        If the same work hash has been seen repeatedly without resolution,
        progressively skips runs to avoid wasting tokens.

        Also resets the backoff counter when a new/different work set is
        detected (new hash means the situation changed, so retry eagerly).

        Args:
            work_hash: Hash identifying the current work set. Should change
                       when the underlying work is resolved or changes.

        Returns:
            True if this run should be skipped (backed off)
        """
        state = self._load_backoff_state()
        failures = state.get("consecutive_failures", 0)

        if state.get("last_hash") != work_hash:
            # New/different work — reset backoff and proceed
            if failures > 0:
                self.logger.info(
                    f"Backoff: reset (new work detected, was {failures} failures)"
                )
            self._save_backoff_state(
                {"consecutive_failures": 0, "last_hash": work_hash}
            )
            return False

        # Same work as last time — apply schedule
        for threshold, skip_n, out_of, desc in BACKOFF_SCHEDULE:
            if failures >= threshold:
                if random.randint(1, out_of) <= skip_n:
                    self.logger.info(
                        f"Backoff: skipping ({failures} consecutive failures, {desc})"
                    )
                    return True
                else:
                    self.logger.info(
                        f"Backoff: running despite {failures} failures (lucky draw)"
                    )
                    return False

        return False

    def _record_backoff_success(self) -> None:
        """Record that work was successfully resolved — reset backoff counter."""
        state = self._load_backoff_state()
        if state.get("consecutive_failures", 0) > 0:
            self.logger.info("Backoff: reset (work resolved)")
        self._save_backoff_state({"consecutive_failures": 0, "last_hash": ""})

    def _record_backoff_failure(self, work_hash: str) -> None:
        """Record that the same work persists after execution — increment counter.

        Args:
            work_hash: Hash of the work set that is still unresolved.
        """
        state = self._load_backoff_state()
        failures = state.get("consecutive_failures", 0) + 1
        self.logger.warning(
            f"Backoff: same work still unresolved (consecutive failures: {failures})"
        )
        self._save_backoff_state(
            {"consecutive_failures": failures, "last_hash": work_hash}
        )

    # --- Run loop lifecycle ---

    def setup(self) -> bool:
        """Acquire lock and perform initial setup.

        Returns:
            True if setup succeeded, False otherwise
        """
        # Set work description before acquiring lock (for calendar entry)
        if self._work_description:
            self.lock.set_work_description(self._work_description)

        # Acquire lock
        self.logger.info(f"Acquiring lock for {self.run_type} run...")
        if not self.lock.acquire(wait=self.lock_wait):
            self.logger.warning(
                f"Failed to acquire lock (another {self.run_type} session running)"
            )
            return False

        self.logger.info("Lock acquired successfully")
        log_execution_start(self.logger, self.run_type)
        self._start_time = time.time()
        return True

    def has_work(self) -> bool:
        """Check if there is work to do before the run is recorded.

        Override in subclasses to check for actionable work.
        ``run()`` calls this while holding the run lock quietly, so it may
        commit discovery state; the calendar entry is only written by
        ``setup()`` once work is found.

        If work is found, set self._work_description to describe what was found.

        To opt into backoff, call self._check_backoff(work_hash) and return
        False if it returns True.

        Returns:
            True if there is work to do (default), False to skip this run
        """
        return True  # Default: assume there's always work

    def pre_run(self) -> bool:
        """Perform pre-run checks and preparation.

        Override in subclasses for run-specific preparation.

        Returns:
            True if pre-run succeeded, False otherwise
        """
        # Default: pull latest changes
        self.logger.info("Pulling latest changes from git...")
        return git_pull_with_retry(self.workspace, logger=self.logger)

    @abstractmethod
    def generate_prompt(self) -> str:
        """Generate prompt for gptme execution.

        Must be implemented by subclasses.

        Returns:
            Prompt text
        """
        pass

    def execute(self, prompt: str) -> ExecutionResult:
        """Execute the backend with the generated prompt.

        Uses the configured executor (default: GptmeExecutor).

        Args:
            prompt: Prompt text

        Returns:
            ExecutionResult with exit code and status
        """
        self.logger.info(
            f"Starting {self.executor.name} execution (timeout: {self.timeout}s)..."
        )

        result = self.executor.execute(
            prompt=prompt,
            workspace=self.workspace,
            timeout=self.timeout,
            run_type=self.run_type,
            model=self.model,
            tool_format=self.tool_format,
        )

        if result.timed_out:
            self.logger.warning(f"Execution timed out after {self.timeout}s")
        elif result.success:
            self.logger.info("Execution completed successfully")
        else:
            self.logger.error(f"Execution failed with exit code {result.exit_code}")

        return result

    def post_run(self, result: ExecutionResult) -> None:
        """Perform post-run cleanup and logging.

        Records the session to the gptme-sessions store so harness metrics,
        bandit posteriors, and quality analysis stay accurate. Subclasses that
        override this method should call super().post_run(result) to preserve
        recording, or call _record_session(result) explicitly.

        Args:
            result: Result from execution
        """
        self._record_session(result)
        result.cleanup_tmpdir()

    def _record_session(self, result: ExecutionResult) -> None:
        """Write a session record via gptme-sessions post_session().

        Non-fatal: logs a warning on failure rather than disrupting the run loop.
        Uses GPTME_SESSIONS_DIR env var (set in .env) for the store path.
        """
        try:
            from gptme_sessions.post_session import post_session
            from gptme_sessions.store import SessionStore
        except ImportError:
            self.logger.debug(
                "gptme_sessions not available — skipping session recording"
            )
            return

        duration = (
            int(time.time() - self._start_time) if self._start_time is not None else 0
        )
        try:
            post_session(
                store=SessionStore(),  # uses GPTME_SESSIONS_DIR env var
                harness=self.executor.name,
                model=self.model,
                run_type=self.run_type,
                exit_code=result.exit_code,
                duration_seconds=duration,
                trajectory_path=result.trajectory_path,
                category=self._category,
            )
            self.logger.info(
                f"Session recorded (harness={self.executor.name}, "
                f"trajectory={'yes' if result.trajectory_path else 'no'})"
            )
        except Exception as e:
            self.logger.warning(f"Session recording failed (non-fatal): {e}")

    def cleanup(self) -> None:
        """Release lock and cleanup resources."""
        self.logger.info("Cleaning up...")
        self.lock.release()

        if self._start_time is not None:
            duration = time.time() - self._start_time
            log_execution_end(
                self.logger,
                self.run_type,
                0,  # We don't track exit code here
                duration,
            )

    def run(self) -> int:
        """Main run method - orchestrates the workflow.

        Returns:
            Exit code (0 for success, non-zero for failure)
        """
        try:
            # Take the run lock BEFORE checking for work: has_work() may commit
            # discovery state (project monitoring writes "seen" watermarks), so
            # a run that would lose the lock must not run it (#3055). The lock is
            # held quietly; setup() records the calendar entry once work is found,
            # so check-only runs still leave no calendar noise.
            if not self.lock.acquire(wait=self.lock_wait, record=False):
                self.logger.warning(
                    f"Failed to acquire lock (another {self.run_type} session running)"
                )
                return 1

            self.logger.info(f"Checking if {self.run_type} run has work to do...")
            if not self.has_work():
                self.logger.info(f"No work found for {self.run_type} run, skipping")
                return 0  # Success - nothing to do

            # Setup (acquires lock)
            if not self.setup():
                return 1

            # Pre-run checks
            if not self.pre_run():
                self.logger.warning("Pre-run checks failed, continuing anyway...")

            # Generate prompt
            prompt = self.generate_prompt()

            # Execute
            result = self.execute(prompt)

            # Post-run
            self.post_run(result)

            return result.exit_code

        except WorkCheckError as e:
            self.logger.error(f"Could not check for {self.run_type} work: {e}")
            return 1

        except Exception as e:
            self.logger.exception(f"Unexpected error during {self.run_type} run: {e}")
            return 1

        finally:
            self.cleanup()

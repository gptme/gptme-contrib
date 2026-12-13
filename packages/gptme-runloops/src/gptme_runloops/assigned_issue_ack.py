"""Best-effort assigned-issue acknowledgement hook contract."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .run_item import ItemPlan, RunItem, RunItemConfig, RunItemHooks

logger = logging.getLogger(__name__)


def _is_interrupted(exc: BaseException | None) -> bool:
    """Keep the stop deadline even if finalization masks an interruption."""
    pending = [exc] if exc is not None else []
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if not isinstance(current, Exception):
            return True
        # Suppression only affects traceback display, not the stop deadline.
        for chained in (current.__context__, current.__cause__):
            if chained is not None:
                pending.append(chained)
    return False


class LateAckCleanup:
    """Hold abandoned-waiter cleanup until the delivery check has run.

    ``add_done_callback`` runs the callback immediately when the future is
    already done. That can fire during registration, before
    ``run_post_session`` checks delivery. Bind the cleanup here, then
    :meth:`release` after that check (or on the execute_plan exception path).

    :meth:`release` also replays cleanup if the waiter already finished
    while the gate was closed, so a skip during post-session ``--cleanup``
    cannot drop a late ack.
    """

    def __init__(self) -> None:
        self._enable = threading.Event()
        self._lock = threading.Lock()
        self._ran = False
        self._cleanup: Callable[[float | None], object] | None = None
        self._future: Future[Any] | None = None
        self._done_before_caller_cleanup = False
        self._caller_cleanup_deadline: float | None = None

    def bind(
        self, future: Future[Any], cleanup: Callable[[float | None], object]
    ) -> None:
        self._future = future
        self._cleanup = cleanup

        def _on_done(_f: Future[Any], _self: LateAckCleanup = self) -> None:
            if _self._enable.is_set():
                _self._run_once()

        future.add_done_callback(_on_done)

    def _run_once(self, cleanup_deadline: float | None = None) -> None:
        with self._lock:
            if self._ran or self._cleanup is None:
                return
            self._ran = True
            cleanup = self._cleanup
        cleanup(cleanup_deadline)

    def note_caller_cleanup_start(self) -> None:
        """Record whether the waiter had finished before the caller's cleanup.

        A waiter that was already done is covered by that cleanup, so
        :meth:`release` must not run a second, redundant blocking cleanup.
        """
        self._caller_cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
        self._done_before_caller_cleanup = (
            self._future is not None and self._future.done()
        )

    def release(self) -> None:
        # While unwinding an interruption (SIGTERM arrives as SystemExit, or
        # KeyboardInterrupt), including one masked by a finalization error,
        # replay shares the preceding cleanup's stop budget.
        # An ordinary Exception has no stop deadline, so like normal completion
        # and off-thread callbacks it gets a fresh bounded attempt.
        self._enable.set()
        if (
            self._future is not None
            and self._future.done()
            and not self._done_before_caller_cleanup
        ):
            interrupted = _is_interrupted(sys.exc_info()[1])
            self._run_once(self._caller_cleanup_deadline if interrupted else None)


def release_late_ack_cleanup(holder: LateAckCleanup | None) -> None:
    if holder is not None:
        holder.release()


def cleanup_then_release(
    holder: LateAckCleanup | None, cleanup: Callable[[], object]
) -> None:
    """Run the caller's ``--cleanup`` and always release the late-ack gate."""
    if holder is not None:
        holder.note_caller_cleanup_start()
    try:
        cleanup()
    finally:
        release_late_ack_cleanup(holder)


# ``--cleanup`` only reads and removes the acknowledgement reaction, and it is
# also the interruption (SIGTERM) path. Leave five seconds for finalization under
# a 30s service stop timeout instead of inheriting the session budget. This bounds
# the cleanup attempt; a stalled hook may not finish removing the reaction.
CLEANUP_TIMEOUT_SECONDS = 25


def run_assigned_issue_ack(
    item: RunItem,
    plan: ItemPlan,
    config: RunItemConfig,
    hooks: RunItemHooks,
    latency_context_json: str = "[]",
    stop_file: Path | None = None,
    started_iso: str = "",
    cleanup_deadline: float | None = None,
) -> str:
    """Delegate first-response gating to the agent's acknowledgement hook."""
    if not plan.ack_intent or hooks.assigned_issue_ack is None:
        return ""
    timeout: float = (
        plan.timeout + 30
        if stop_file is not None
        else min(plan.timeout + 30, CLEANUP_TIMEOUT_SECONDS)
    )
    if stop_file is None and cleanup_deadline is not None:
        # Synchronous replay shares the caller's budget, not another 25s.
        timeout = min(timeout, max(0.0, cleanup_deadline - time.monotonic()))
        if timeout <= 0:
            logger.info("WARN: assigned-issue ack cleanup budget exhausted")
            return ""
    options = {
        "--repo-root": str(config.workspace),
        "--repo": item.repo,
        "--number": item.number_str,
        "--author": config.author,
        "--backend": plan.backend,
        "--session-id": plan.session_id,
        "--detail": item.detail,
        "--since": started_iso,
    }
    if stop_file is not None:
        options.update(
            {
                "--title": item.title,
                "--latency-context-json": latency_context_json,
                "--stop-file": str(stop_file),
                "--max-wait-seconds": str(plan.timeout),
            }
        )
    argv = [*hooks.assigned_issue_ack]
    argv.extend(part for pair in options.items() for part in pair)
    argv.append("--cleanup" if stop_file is None else "--await-response")
    try:
        proc = hooks.run_cmd(
            argv,
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
            timeout=timeout,
        )
        result = (proc.stdout or "").strip()
        if proc.returncode:
            logger.info(
                "WARN: assigned-issue ack exited %s: %s", proc.returncode, proc.stderr
            )
    except Exception as exc:
        # Optional acknowledgement/telemetry must not discard a completed run,
        # including when decoding hook output or a command adapter fails.
        logger.info("WARN: assigned-issue ack failed: %s", exc)
        result = ""
    if result:
        logger.info("Assigned-issue ack: %s", result)
    return result

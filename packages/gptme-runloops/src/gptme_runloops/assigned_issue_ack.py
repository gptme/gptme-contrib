"""Best-effort assigned-issue acknowledgement hook contract."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .run_item import ItemPlan, RunItem, RunItemConfig, RunItemHooks

logger = logging.getLogger(__name__)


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
        self._cleanup: Callable[[], object] | None = None
        self._future: Future[Any] | None = None

    def bind(self, future: Future[Any], cleanup: Callable[[], object]) -> None:
        self._future = future
        self._cleanup = cleanup

        def _on_done(_f: Future[Any], _self: LateAckCleanup = self) -> None:
            if _self._enable.is_set():
                _self._run_once()

        future.add_done_callback(_on_done)

    def _run_once(self) -> None:
        with self._lock:
            if self._ran or self._cleanup is None:
                return
            self._ran = True
            cleanup = self._cleanup
        cleanup()

    def release(self) -> None:
        self._enable.set()
        if self._future is not None and self._future.done():
            self._run_once()


def release_late_ack_cleanup(holder: LateAckCleanup | None) -> None:
    if holder is not None:
        holder.release()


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
) -> str:
    """Delegate first-response gating to the agent's acknowledgement hook."""
    if not plan.ack_intent or hooks.assigned_issue_ack is None:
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
            timeout=(
                plan.timeout + 30
                if stop_file is not None
                else min(plan.timeout + 30, CLEANUP_TIMEOUT_SECONDS)
            ),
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

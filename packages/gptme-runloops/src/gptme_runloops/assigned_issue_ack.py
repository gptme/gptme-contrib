"""Best-effort assigned-issue acknowledgement hook contract."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .run_item import ItemPlan, RunItem, RunItemConfig, RunItemHooks

logger = logging.getLogger(__name__)

ACK_CLEANUP_TIMEOUT_SECONDS = 30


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
    timeout = ACK_CLEANUP_TIMEOUT_SECONDS if stop_file is None else plan.timeout + 30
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

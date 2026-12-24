"""Closing a dispatched subagent's tool-call record when its task ends."""

from __future__ import annotations

import time
from typing import Any


def close_call_record(bridge: Any, task_id: str, status: str, pending: Any) -> None:
    """Give the dispatch's ``in_progress`` record its task's outcome and duration.

    ``status`` is the task outcome (``success``, ``error``, ``timed_out`` or
    ``cancelled``); ``pending`` is the task's ``PendingTask``, or None.
    """
    if pending is None:
        return
    for item in reversed(bridge._tool_calls):
        if item.get("task_id") == task_id and item.get("status") == "in_progress":
            item["status"] = "ok" if status == "success" else status
            item["duration_s"] = round(time.monotonic() - pending.started_at, 3)
            bridge._tool_calls_changed()
            return


def track_call_record(bridge: Any, item: dict[str, Any], pending: Any) -> None:
    """Mark a dispatch's record ``in_progress`` until its task ends, however it ends.

    ``_run_subagent`` closes the record when it reports an outcome. The done
    callback covers the ends it never reports: a runner that raises, or a task
    cancelled before it started.
    """
    item["status"] = "in_progress"

    def _close(task: Any) -> None:
        status = "cancelled" if task.cancelled() else "error"
        close_call_record(bridge, item["task_id"], status, pending)

    pending.task.add_done_callback(_close)

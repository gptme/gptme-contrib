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

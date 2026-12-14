"""Helpers for the archived call record's timing and tool-call fields.

Speech turns carry an ``at`` start time and each realtime tool call becomes a
bounded ``tool_calls`` item, so a record shows what the agent did between
turns, not only what was said (gptme-contrib#3221).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

# Bounds for each archived tool-call item: a large tool output must not bloat
# the call record.
MAX_TOOL_ARGUMENTS_CHARS = 2048
MAX_TOOL_RESULT_CHARS = 512
SUBAGENT_RESULT_KEYS = ("task_id", "mode", "model")


def utc_now_iso() -> str:
    """Current UTC time as an ISO string with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def bounded_json(value: object, limit: int) -> str:
    """JSON-encode ``value`` and cut it to ``limit`` characters."""
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def turn_payload(turn: Any) -> dict[str, object]:
    """A transcript turn as JSON; an untimed turn keeps the pre-``at`` shape."""
    payload: dict[str, object] = asdict(turn)
    if payload.get("at") is None:
        payload.pop("at", None)
    return payload

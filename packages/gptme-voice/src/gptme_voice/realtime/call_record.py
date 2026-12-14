"""Helpers for the archived call record's timing and tool-call fields.

Speech turns carry an ``at`` start time and each realtime tool call becomes a
bounded ``tool_calls`` item, so a record shows what the agent did between
turns, not only what was said (gptme-contrib#3221).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

# Bounds for each archived tool-call item: a large tool output must not bloat
# the call record.
MAX_TOOL_ARGUMENTS_CHARS = 2048
MAX_TOOL_RESULT_CHARS = 512
SUBAGENT_RESULT_KEYS = ("task_id", "mode", "model")

# Carry provider timing through callbacks without changing their public signatures.
_TRANSCRIPT_START: ContextVar[str | None] = ContextVar("transcript_start", default=None)


@contextmanager
def transcript_start(at: str | None):
    token = _TRANSCRIPT_START.set(at)
    try:
        yield
    finally:
        _TRANSCRIPT_START.reset(token)


def current_transcript_start() -> str:
    return _TRANSCRIPT_START.get() or utc_now_iso()


def utc_now_iso() -> str:
    """Current UTC time as an ISO string with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def bounded_json(value: object, limit: int) -> str:
    """Return bounded valid JSON, with an explicit envelope for truncated values."""
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = json.dumps(repr(value))
    if len(text) <= limit:
        return text
    # Bound the encoded preview, including escapes, not just its raw text.
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        encoded = json.dumps({"truncated": True, "preview": text[:mid]})
        if len(encoded) <= limit:
            low = mid
        else:
            high = mid - 1
    return json.dumps({"truncated": True, "preview": text[:low]})


def turn_payload(turn: Any) -> dict[str, object]:
    """A transcript turn as JSON; an untimed turn keeps the pre-``at`` shape."""
    payload: dict[str, object] = asdict(turn)
    if payload.get("at") is None:
        payload.pop("at", None)
    return payload

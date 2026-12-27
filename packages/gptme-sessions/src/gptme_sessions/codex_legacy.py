"""Project legacy flat Codex records into the current ``response_item`` shape.

Old Codex logs carried the same message/tool fields without the
``response_item`` envelope, and their timestamps could be epoch numbers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .trajectory import _parse_timestamp


def project_legacy_record(record: dict[str, Any]) -> dict[str, Any]:
    """Wrap a legacy message/tool record in a ``response_item`` envelope.

    Records of any other type are returned unchanged.
    """
    rec_type = record.get("type", "")
    call_id = record.get("call_id") or record.get("id")
    if rec_type == "message" and "role" in record and "content" in record:
        payload: dict[str, Any] = record
    elif rec_type == "tool_call":
        payload = {
            "type": "function_call",
            "name": record.get("name", "unknown"),
            "arguments": record.get("input", {}),
            "call_id": call_id,
        }
    elif rec_type == "tool_result":
        payload = {
            "type": "function_call_output",
            "output": record.get("output", ""),
            "call_id": call_id,
        }
    else:
        return record
    return {**record, "type": "response_item", "payload": payload}


def record_datetime(raw: Any) -> datetime | None:
    """Parse a record timestamp: ISO text, or epoch seconds or milliseconds."""
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw / 1000 if raw > 1e12 else raw, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    return _parse_timestamp(raw) if isinstance(raw, str) else None

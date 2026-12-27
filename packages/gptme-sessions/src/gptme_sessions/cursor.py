"""Cursor conversation files (transcript layer).

Cursor writes one JSON document per file, not JSONL, so these files are read
here instead of by :mod:`gptme_sessions.trajectory`. Two shapes are supported:

- ``{"title": ..., "messages": [{"role", "content", "timestamp"}]}``
- ``{"allConversations": [{"composerId", "bubbles": [...]}]}``, where one file
  holds several conversations

Cursor's SQLite store (``state.vscdb``) is not read.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .transcript import NormalizedMessage

_ROLES = {
    "user": "user",
    "human": "user",
    "assistant": "assistant",
    "ai": "assistant",
    "system": "system",
    "tool": "tool_result",
    "tool_result": "tool_result",
}


def load_cursor_document(path: Path, data: bytes | None = None) -> dict | None:
    """Return *path*'s Cursor document, or ``None`` if it is something else."""
    if path.suffix != ".json":
        return None
    raw = path.read_bytes() if data is None else data
    try:
        document = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    if any(isinstance(document.get(key), list) for key in ("messages", "allConversations")):
        return document
    return None


def cursor_rows(document: dict, path: Path) -> list[dict]:
    """Project a Cursor document onto one row per message with text.

    Each row has ``role``, ``content``, ``timestamp`` (ISO 8601 or ``None``),
    ``conversation_id`` and ``title``. A file with several conversations keeps
    them apart by ``conversation_id``. Malformed messages are skipped.
    """
    document_id = _label(document.get("id")) or cursor_file_id(path)
    title = _label(document.get("title"))

    rows = []
    for message in _dicts(document.get("messages")):
        raw_role = message.get("role", "user")
        # An unknown role is kept, but never as something the user or agent said.
        role = _ROLES.get(raw_role, "system") if isinstance(raw_role, str) else "system"
        rows.append(_row(role, message.get("content"), message, document_id, title))
    if not rows:
        for conversation in _dicts(document.get("allConversations")):
            conversation_id = _label(conversation.get("composerId")) or document_id
            name = _label(conversation.get("name")) or title
            for bubble in _dicts(conversation.get("bubbles")):
                response = bubble.get("rawResponse")
                content = bubble.get("text") or (
                    response.get("text") if isinstance(response, dict) else None
                )
                role = "user" if bubble.get("type") == "user" else "assistant"
                rows.append(_row(role, content, bubble, conversation_id, name))
    return [row for row in rows if row["content"]]


def normalize_cursor(rows: list[dict]) -> list[NormalizedMessage]:
    """Normalize the shared Cursor source rows into transcript messages."""
    from .transcript import NormalizedMessage

    return [
        NormalizedMessage(
            role=row["role"],
            content=row["content"],
            timestamp=row["timestamp"],
            tool_result=row["content"] if row["role"] == "tool_result" else None,
        )
        for row in rows
    ]


def cursor_title(rows: list[dict]) -> dict[str, Any]:
    """Return the title when every message in the file shares one."""
    titles = {row["title"] for row in rows}
    return {"title": titles.pop()} if len(titles) == 1 else {}


def cursor_session_id(rows: list[dict], path: Path) -> str:
    """A file can hold several conversations; only a lone one names the session."""
    ids = {row["conversation_id"] for row in rows}
    return ids.pop() if len(ids) == 1 else cursor_file_id(path)


def cursor_file_id(path: Path) -> str:
    """Name a file by its directory where every file of that kind is called the same."""
    per_directory = (
        path.name == "conversation.json" or path.parent.parent.name == "workspaceStorage"
    )
    return path.parent.name if per_directory else path.stem


def _row(role: str, content: object, source: dict, conversation_id: str, title: str | None) -> dict:
    from .transcript_source import message_text

    return {
        "role": role,
        "content": message_text(content),
        "timestamp": _timestamp(source.get("timestamp")),
        "conversation_id": conversation_id,
        "title": title,
    }


def _dicts(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _label(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else None


def _timestamp(value: object) -> str | None:
    """Normalize an ISO string or epoch seconds/milliseconds to ISO 8601 UTC."""
    try:
        if isinstance(value, str):
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            seconds = value / 1000 if value > 1e12 else value
            moment = datetime.fromtimestamp(seconds, timezone.utc)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return moment.isoformat()

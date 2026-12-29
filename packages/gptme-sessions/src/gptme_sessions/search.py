"""Full-text search over session transcripts.

Provides case-insensitive substring search across gptme and Claude Code session
transcripts, using ``read_transcript()`` for harness-agnostic normalization.

This is the fallback when no index has been built (see ``session_index``): a
linear scan, so it defaults to a recent window.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .discovery import (
    discover_agy_sessions,
    discover_cc_sessions,
    discover_codex_sessions,
    discover_copilot_sessions,
    discover_gptme_sessions,
    discover_pi_sessions,
)
from .transcript import SessionTranscript, read_transcript

logger = logging.getLogger(__name__)

SNIPPET_CONTEXT = 120  # chars of surrounding text to include around each match
MAX_SNIPPETS_PER_SESSION = 3
SUMMARY_MAX_LEN = 120  # chars for the session summary line
SUMMARY_MIN_LEN = 20  # min chars to treat a message as a useful summary


# Keeps \t and \n. Transcripts are untrusted and may carry terminal escapes,
# including the C1 range and session ids read from the file itself.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def strip_controls(text: str) -> str:
    """Drop terminal control characters from text that came from a transcript."""
    return _CONTROL_RE.sub("", text)


def citable_session_id(transcript: SessionTranscript, path: Path) -> str:
    """The session id used in citations."""
    # Every Copilot trajectory is named events.jsonl; its directory is the id.
    if path.name == "events.jsonl":
        return path.parent.name
    return transcript.session_id


@dataclass
class Snippet:
    """A text excerpt containing a search match."""

    role: str
    text: str
    citation: str | None = None  # "<session_id>:<seq>"


@dataclass
class SearchResult:
    """A session that contains at least one match for the query."""

    session_id: str
    harness: str
    path: str
    hit_count: int
    started_at: datetime | None
    snippets: list[Snippet] = field(default_factory=list)
    summary: str | None = None  # first substantial user/assistant message
    kind: str | None = None  # work, eval, test or unknown; None without the index
    parent_session_id: str | None = None

    @property
    def display_date(self) -> str:
        if self.started_at:
            return self.started_at.strftime("%Y-%m-%d %H:%M")
        return "unknown"


def _make_snippet(content: str, pattern: re.Pattern) -> str | None:
    """Return a context snippet around the first match, or None if no match."""
    m = pattern.search(content)
    if not m:
        return None
    start = max(0, m.start() - SNIPPET_CONTEXT)
    end = min(len(content), m.end() + SNIPPET_CONTEXT)
    snippet = content[start:end].replace("\n", " ").strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(content):
        snippet = snippet + "…"
    return snippet


def _value_mentions_file(value: object, file_pattern: re.Pattern) -> bool:
    """Return True when a structured tool input contains the file path."""
    if isinstance(value, str):
        return bool(file_pattern.search(value))
    if isinstance(value, dict):
        return any(_value_mentions_file(v, file_pattern) for v in value.values())
    if isinstance(value, list):
        return any(_value_mentions_file(v, file_pattern) for v in value)
    return False


def _message_mentions_file(msg, file_pattern: re.Pattern) -> bool:
    """Return True when a normalized message mentions the file path."""
    return bool(
        (msg.content and file_pattern.search(msg.content))
        or (msg.tool_input and _value_mentions_file(msg.tool_input, file_pattern))
    )


def _render_input(tool_input: dict[str, Any]) -> str:
    """Tool arguments as text, with every string leaf verbatim (not JSON-escaped).

    Nested strings stay literal so a query like ``print("hi")`` matches them.
    """
    lines: list[str] = []

    def walk(value: object, name: str) -> None:
        if isinstance(value, str):
            lines.append(f"{name}: {value}")
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{name}.{key}")
        elif isinstance(value, list):
            for item in value:
                walk(item, name)
        else:
            lines.append(f"{name}: {json.dumps(value, ensure_ascii=False)}")

    for key, value in tool_input.items():
        walk(value, key)
    return "\n".join(lines)


# Embedded images are unsearchable and can dwarf the rest of the session.
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{1000,}={0,2}")


def _message_text(msg) -> str:
    """Searchable text of one message: content, then tool arguments if any.

    Shared by the fallback scan and the session index, so both search the same
    text, including a token that appears only in a tool call's arguments
    (gptme/gptme-contrib#3403). Long base64 runs are replaced by a marker.
    """
    parts = [msg.content] if msg.content else []
    if msg.tool_input:
        parts.append(_render_input(msg.tool_input))
    text = "\n".join(parts)
    return _BASE64_RUN_RE.sub(lambda m: f"[{len(m.group())} base64 chars omitted]", text)


def _extract_summary(messages: list) -> str | None:
    """Extract a short summary from the first substantial user or assistant message.

    Skips system messages and very short messages (e.g. role markers). Returns
    the first line of the first qualifying message, truncated to SUMMARY_MAX_LEN.
    Prefers user messages since they typically state the task intent.
    """
    for role in ("user", "assistant"):
        for msg in messages:
            if msg.role != role:
                continue
            content = (msg.content or "").strip()
            if len(content) < SUMMARY_MIN_LEN:
                continue
            # Take the first non-empty line that is itself substantial enough to
            # be a meaningful summary.  A short opener like "Hi" followed by a
            # long body would otherwise produce a useless one-word summary.
            lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
            first_line = next((ln for ln in lines if len(ln) >= SUMMARY_MIN_LEN), None)
            if first_line is None:
                continue
            if len(first_line) > SUMMARY_MAX_LEN:
                return first_line[:SUMMARY_MAX_LEN] + "…"
            return first_line
    return None


def _search_path(
    path: Path,
    pattern: re.Pattern,
    file_pattern: re.Pattern | None = None,
) -> SearchResult | None:
    """Search a single session file and return a result, or None if no match."""
    try:
        transcript = read_transcript(path)
    except Exception as exc:
        logger.debug("skipping %s: %s", path, exc)
        return None

    # Pre-filter: if file_pattern specified, skip sessions that don't mention the file
    if file_pattern is not None:
        if not any(_message_mentions_file(msg, file_pattern) for msg in transcript.messages):
            return None

    session_id = citable_session_id(transcript, path)
    total_hits = 0
    snippets: list[Snippet] = []

    for seq, msg in enumerate(transcript.turns):
        haystack = _message_text(msg)
        if not haystack:
            continue
        matches = list(pattern.finditer(haystack))
        if not matches:
            continue
        total_hits += len(matches)
        if len(snippets) < MAX_SNIPPETS_PER_SESSION:
            text = _make_snippet(haystack, pattern)
            if text:
                snippets.append(Snippet(role=msg.role, text=text, citation=f"{session_id}:{seq}"))

    if total_hits == 0:
        return None

    started_at: datetime | None = None
    if transcript.started_at:
        try:
            started_at = datetime.fromisoformat(transcript.started_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            pass

    summary = _extract_summary(transcript.messages)

    return SearchResult(
        session_id=session_id,
        harness=transcript.harness,
        path=str(path),
        hit_count=total_hits,
        started_at=started_at,
        snippets=snippets,
        summary=summary,
    )


def search_sessions(
    query: str,
    harness: str | None = None,
    days: int = 30,
    max_results: int = 20,
    case_sensitive: bool = False,
    file_path: str | None = None,
) -> list[SearchResult]:
    """Search session transcripts and return results ranked by recency then hit count.

    Uses ``read_transcript()`` for harness-agnostic normalization across
    gptme, claude-code, codex, copilot, pi and agy sessions.

    Parameters
    ----------
    query:
        Substring to search for (case-insensitive by default).
    harness:
        Limit to a specific harness (``"gptme"``, ``"claude-code"``, ``"codex"``, ``"copilot"``,
        ``"pi"`` or ``"agy"``).
        ``None`` searches all supported harnesses.
    days:
        Search sessions from the last N days.
    max_results:
        Maximum number of sessions to return.
    case_sensitive:
        If True, perform a case-sensitive search.
    file_path:
        If provided, only return sessions that mention this file path in their
        transcript (catches Read, Edit, Write, and tool calls referencing the file).
    """
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(re.escape(query), flags)
    file_pattern = re.compile(re.escape(file_path), flags) if file_path else None

    today = date.today()
    start = today - timedelta(days=days)

    paths: list[Path] = []
    if harness in (None, "gptme"):
        paths.extend(discover_gptme_sessions(start, today))
    if harness in (None, "claude-code"):
        paths.extend(discover_cc_sessions(start, today))
    if harness in (None, "codex"):
        paths.extend(discover_codex_sessions(start, today))
    if harness in (None, "copilot"):
        paths.extend(discover_copilot_sessions(start, today))
    if harness in (None, "pi"):
        paths.extend(discover_pi_sessions(start, today))
    if harness in (None, "agy"):
        paths.extend(discover_agy_sessions(start, today))

    results: list[SearchResult] = []
    for path in paths:
        result = _search_path(path, pattern, file_pattern)
        if result is not None:
            results.append(result)

    def _sort_key(r: SearchResult) -> tuple[float, int]:
        ts = r.started_at.timestamp() if r.started_at else 0.0
        return (-ts, -r.hit_count)

    results.sort(key=_sort_key)
    return results[:max_results]

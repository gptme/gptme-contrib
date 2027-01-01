"""Shared transcript input, branch selection and recorded reasoning fields.

The transcript, prompt and reasoning views use the same parent records.
Keep the full Pi tree for session-wide cost accounting.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .compressed import decompress, is_compressed, read_session_bytes
from .cursor import cursor_rows, load_cursor_document
from .pi import active_pi_records
from .trajectory import _parse_trajectory_with_tail, detect_format


@dataclass
class TranscriptSource:
    path: Path
    format: str
    rows: list[dict]
    active_rows: list[dict]
    is_child: bool
    incomplete_trailing_row: bool = False

    @property
    def harness(self) -> str:
        return "claude-code" if self.format == "claude_code" else self.format


def _cc_trailing_row_is_ours(line: str, owner: str | None) -> bool:
    """Whether a partially written Claude Code trailing row can belong to ``owner``.

    A resumed transcript can end in a half-written row copied from the earlier
    session. That row is filtered out of the parse anyway, so it must not mark
    the transcript as having an incomplete trailing row for ``owner``. When the
    session id cannot be read from the fragment, assume it is ours.
    """
    if owner is None:
        return True
    row_owner = _top_level_session_id(line)
    return row_owner is None or row_owner == owner


_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_COLON_RE = re.compile(r"\s*:\s*")
_SESSION_KEYS = ("sessionId", "session_id")


def _decoded(literal: re.Match[str]) -> str | None:
    """The string a matched JSON literal stands for, as a complete row would have it."""
    try:
        value = json.loads(literal.group(0))
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def _top_level_session_id(fragment: str) -> str | None:
    """The complete string value of a top-level session id key, else None.

    Scans the fragment of a torn JSON object while tracking nesting, so a
    ``sessionId`` inside ``message`` or a tool ``input`` is never mistaken for
    the row's own. Returns None when the key is missing or its value is cut off.
    """
    depth = 0
    pos = 0
    n = len(fragment)
    while pos < n:
        ch = fragment[pos]
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == '"':
            m = _STRING_RE.match(fragment, pos)
            if m is None:
                return None  # string cut off by the tear
            pos = m.end()
            if depth == 1 and _decoded(m) in _SESSION_KEYS:
                colon = _COLON_RE.match(fragment, pos)
                if colon:  # a key; otherwise this string is a value
                    value = _STRING_RE.match(fragment, colon.end())
                    return _decoded(value) if value else None
            continue
        pos += 1
    return None


def read_transcript_source(
    path: Path, data: bytes | None = None, *, owner: str | None = None
) -> TranscriptSource:
    if data is None and path.is_dir():
        jsonl = path / "conversation.jsonl"
        if not jsonl.is_file():
            raise FileNotFoundError(
                f"{path} is a directory and does not contain conversation.jsonl"
            )
        path = jsonl
    if is_compressed(path):
        # Supplied bytes are the original source, including for sealed members.
        data = read_session_bytes(path) if data is None else decompress(data)
    # A Cursor file is one JSON document, so it never reaches the JSONL parser.
    cursor_document = load_cursor_document(path, data)
    if cursor_document is not None:
        messages = cursor_rows(cursor_document, path)
        return TranscriptSource(path, "cursor", messages, messages, False)
    rows, incomplete_trailing_line = _parse_trajectory_with_tail(path, data)
    no_complete_row = not rows
    # A fork's first header may omit originator, before a replayed parent header.
    fork = bool(rows and _is_codex_child(rows[0]))
    fmt = "codex" if fork else detect_format(rows)
    if fmt == "gptme" and rows and rows[0].get("type") == "session_meta":
        # Some rollouts lack originator. Require a second Codex signal.
        meta = rows[0].get("payload")
        if (
            isinstance(meta, dict)
            and meta.get("source") in ("cli", "vscode", "exec")
            and any(row.get("type") in ("event_msg", "response_item") for row in rows)
        ):
            fmt = "codex"
    child = fork or path.parent.name == "subagents"
    if fmt == "claude_code":
        # Explicit child reads (including read_session_tree) must keep the
        # child's own messages. In a parent, ignore interleaved child results
        # before computing adjacency, model identity or tool error state.
        # Foreign sessions' turns must not decide whether the owner's are a child's.
        turns = [
            r for r in rows if r.get("type") in ("user", "assistant") and _cc_row_is_owned(r, owner)
        ]
        child = child or (bool(turns) and all(_cc_child(r) for r in turns))
        kept = []
        seen: set[str] = set()
        for row in rows:
            if not child and _cc_child(row):
                continue
            if not _cc_row_is_owned(row, owner):
                continue
            uid = row.get("uuid")
            if (
                isinstance(uid, str)
                and uid
                and row.get("type") in ("assistant", "user", "attachment")
            ):
                if uid in seen:
                    continue
                seen.add(uid)
            kept.append(row)
        rows = kept
    if fmt == "codex":
        rows = _codex_messages(rows)
    active = active_pi_records(rows) if fmt == "pi" else rows
    incomplete = False
    if incomplete_trailing_line is not None:
        # Without a complete row the format is unknown, so the id decides if the
        # fragment has one.
        if fmt == "claude_code" or no_complete_row:
            incomplete = _cc_trailing_row_is_ours(incomplete_trailing_line, owner)
        else:
            incomplete = True
    return TranscriptSource(path, fmt, rows, active, child, incomplete_trailing_row=incomplete)


def _cc_row_is_owned(row: dict, owner: str | None) -> bool:
    if owner is None:
        return True
    # ``claude -p --output-format stream-json`` writes session_id.
    row_sid = row.get("sessionId") or row.get("session_id")
    if row.get("type") in ("user", "assistant"):
        return row_sid == owner
    return not (isinstance(row_sid, str) and row_sid and row_sid != owner)


def _cc_child(row: dict) -> bool:
    return bool(row.get("isSidechain") or row.get("agentId"))


def _is_codex_child(row: dict) -> bool:
    # Forked Codex transcripts can repeat the entire parent history.
    if row.get("type") != "session_meta":
        return False
    meta = row.get("payload")
    if not isinstance(meta, dict):
        return False
    source = meta.get("source")
    return bool(
        meta.get("parent_thread_id")
        or meta.get("agent_path")
        or (isinstance(source, dict) and "subagent" in source)
        or source == "subagent"
    )


def codex_fork_boundary(rows: list[dict]) -> int:
    """First ``ordinal`` a forked Codex sub-agent wrote itself, or 0 when nothing is copied.

    Codex starts such a rollout with the parent's rows, stamped with the time of the fork.
    """
    meta = rows[0] if rows else {}
    payload = meta.get("payload") if meta.get("type") == "session_meta" else None
    boundary = payload.get("subagent_history_start_ordinal") if isinstance(payload, dict) else None
    return boundary if isinstance(boundary, int) and not isinstance(boundary, bool) else 0


def codex_ordinal(row: dict, default: int) -> int:
    ordinal = row.get("ordinal")
    return ordinal if isinstance(ordinal, int) else default


def split_codex_fork(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(rows copied from the parent, the session's own rows)``; its header is its own."""
    boundary = codex_fork_boundary(rows)
    if boundary <= 0:
        return [], rows
    inherited: list[dict] = []
    own = rows[:1]
    for index, row in enumerate(rows[1:], 1):
        (inherited if codex_ordinal(row, index) < boundary else own).append(row)
    return inherited, own


def thinking_blocks(content: object) -> tuple[str, bool]:
    """Visible thinking and presence of any marker in Claude Code or Pi."""
    marked = False
    texts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "redacted_thinking" or block.get("redacted"):
            marked = True
        elif block.get("type") == "thinking":
            marked = True
            text = block.get("thinking")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
    return "\n".join(texts), marked


def codex_summary(payload: dict) -> str:
    """Only summary items, never encrypted content or event_msg mirrors."""
    blocks = payload.get("summary")
    return "\n".join(
        b["text"].strip()
        for b in (blocks if isinstance(blocks, list) else [])
        if isinstance(b, dict)
        and b.get("type") == "summary_text"
        and isinstance(b.get("text"), str)
        and b["text"].strip()
    )


def gptme_parts(row: dict, *, include_partial: bool = False) -> tuple[str, str, bool]:
    """Return assistant prose, recorded thinking and marker presence.

    Only explicit transcript reads may include unfinished thinking. A truncated block cannot
    safely supply prose or executable tool calls. Prefer a dedicated field
    over a serialized copy. Leave quoted examples in ordinary prose alone.
    """
    meta = row.get("metadata")
    fields = (
        row.get("reasoning_content"),
        meta.get("reasoning_content") if isinstance(meta, dict) else None,
    )
    explicit = next((f.strip() for f in fields if isinstance(f, str) and f.strip()), "")
    raw = row.get("content")
    prose = raw if isinstance(raw, str) else ""
    marked = prose.lstrip().startswith(("<think>", "<thinking>"))
    parts = []
    if marked:
        prose = prose.lstrip()
        while prose.startswith(("<think>", "<thinking>")):
            tag, _, rest = prose.partition(">")
            body, end, prose = rest.partition(f"</{tag[1:]}>")
            if end or include_partial:
                parts.append(body)
            if not end:
                break
            prose = prose.lstrip()
    text = re.sub(
        r"<!--\s*think-sig:.*?(?:-->|$)", "", explicit or "\n".join(parts), flags=re.DOTALL
    ).strip()
    return prose, text, marked or bool(explicit)


def record_timestamp(row: dict) -> str | None:
    sent = row.get("sentAtMs")
    if isinstance(sent, (float, int)):
        try:
            return datetime.fromtimestamp(sent / 1000, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return row.get("timestamp") or row.get("created_at")


def claude_injected(r: dict) -> bool:
    turn, source = r.get("turnOrigin"), r.get("promptSource")
    return bool(
        r.get("isCompactSummary")
        or r.get("isMeta")
        or r.get("isVisibleInTranscriptOnly")
        or r.get("scheduledTaskId")
        or source == "system"
        or turn in ("task_notification", "scheduled", "peer", "auto_continuation")
    )


def cc_origin(record: dict) -> str:
    """Who produced a Claude Code user record (see ``NormalizedMessage.origin``)."""
    origin = record.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind == "peer" or record.get("turnOrigin") == "peer":
        return "peer"
    if isinstance(kind, str) and kind and kind != "human":
        return kind
    if claude_injected(record):
        return "injected"
    return "human"


def message_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b["text"]
        for b in content
        if isinstance(b, dict)
        and b.get("type") in ("text", "input_text", "output_text")
        and isinstance(b.get("text"), str)
    ).strip()


def codex_source(payload: dict, interactive: bool) -> tuple[str, str]:
    meta = payload.get("internal_chat_message_metadata_passthrough")
    metadata = meta.get("content_item_metadata") if isinstance(meta, dict) else None
    provenance = set()
    for block in metadata if isinstance(metadata, list) else []:
        origin = block.get("provenance") if isinstance(block, dict) else None
        kind = origin.get("type") if isinstance(origin, dict) else None
        provenance.add(kind if isinstance(kind, str) else None)
    if provenance and provenance != {"user"}:
        return ("unknown", "mixed") if "user" in provenance else ("injected", "metadata")
    if not provenance:
        if message_text(payload.get("content")).startswith(
            ("# AGENTS.md instructions for ", "<environment_context>", "<permissions instructions>")
        ):
            return "injected", "format"
    if not interactive:
        return "unknown", "noninteractive"
    if provenance == {"user"}:
        return "human", "provenance"
    return "likely", "interactive"


def _codex_event(payload: dict) -> tuple[str | None, str]:
    kind = payload.get("type")
    item = payload.get("item")
    if kind == "item_completed" and isinstance(item, dict):
        role = {"UserMessage": "user", "AgentMessage": "assistant"}.get(str(item.get("type")))
        return role, message_text(item.get("content"))
    role = {"user_message": "user", "agent_message": "assistant"}.get(str(kind))
    text = payload.get("message")
    return role, text if isinstance(text, str) else ""


def _codex_messages(rows: list[dict]) -> list[dict]:
    """Use event text only when that role has no response-item stream.

    A normal rollout mirrors messages across streams. Preserve repeated
    submissions within a stream rather than deduplicating by text.
    """
    roles = set()
    injected = set()
    for r in rows:
        item = r.get("payload")
        if (
            r.get("type") == "response_item"
            and isinstance(item, dict)
            and item.get("type") == "message"
        ):
            if item.get("role") == "user" and codex_source(item, False)[0] == "injected":
                injected.add(message_text(item.get("content")))
                continue
            roles.add(item.get("role"))
    # Pair only across event shapes, one for one in the same recorded second.
    unmatched: Counter[tuple[str, str, str, bool]] = Counter()
    projected = []
    for r in rows:
        item = r.get("payload")
        if r.get("type") == "event_msg" and isinstance(item, dict):
            role, text = _codex_event(item)
            if role == "user" and text.strip() in injected:
                # A mirror cannot override explicit provenance on its source.
                projected.append(r)
                continue
            if role and role not in roles and text:
                second = str(r.get("timestamp") or "")[:19]
                completed = item.get("type") == "item_completed"
                mirror = (role, second, text.strip(), not completed)
                if unmatched[mirror]:
                    unmatched[mirror] -= 1
                    projected.append(r)
                    continue
                unmatched[role, second, text.strip(), completed] += 1
                r = {
                    **r,
                    "type": "response_item",
                    "payload": {"type": "message", "role": role, "content": text},
                }
        projected.append(r)
    return projected


def structured_questions(text: str) -> str | None:
    """Return echoed question text, or None for ordinary input.

    Empty and malformed replies are still structured. Never pass the
    serialized envelope or answers to prompt or keyword analysis.
    """
    tag = "<send_user_message_question_reply>"
    if not text.startswith(tag):
        return None
    raw = text.removeprefix(tag).split("</send_user_message_question_reply>", 1)[0]
    try:
        replies = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(replies, list):
        return ""
    return " ".join(
        item["question"].strip()
        for item in replies
        if isinstance(item, dict) and isinstance(item.get("question"), str)
    ).strip()

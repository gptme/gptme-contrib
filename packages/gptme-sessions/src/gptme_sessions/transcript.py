"""Normalized session transcript for external consumers.

Reads raw harness-specific JSONL files and produces a stable, version-tagged
JSON contract that external consumers (dashboards, fleet operators, analysis
tools) can depend on without parsing harness-specific formats directly.

Supported harnesses: gptme, claude-code, codex, copilot, grok, pi, agy.

Schema version: 1 (increment when breaking changes are made to the output shape).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Literal

from .agy import agy_session_id
from .cc_usage import token_counter
from .codex_legacy import project_legacy_record, record_datetime
from .codex_results import decode_codex_result
from .cursor import cursor_session_id, cursor_title, normalize_cursor
from .discovery import (
    extract_project,
    extract_session_name,
)
from .gptme_fences import CLOSE, JOIN, OPEN, fence_roles
from .pi import active_pi_records, extract_usage_pi
from .source_evidence import (
    CC_REASONING_FIELDS,
    CC_USAGE_FIELDS,
    CODEX_USAGE_FIELDS,
    annotate_compactions,
    merge_placeholders,
    merge_usage,
    shift_marks,
    annotate_models,
    cc_approval,
    codex_compaction,
    known,
    normalize_usage,
    parent_session,
)
from .trajectory import _parse_timestamp
from .transcript_metadata import extract_model as _extract_model
from .transcript_source import (
    cc_origin,
    message_text,
    codex_source,
    codex_summary,
    gptme_parts,
    read_transcript_source,
    record_timestamp,
    thinking_blocks,
)

TRANSCRIPT_SCHEMA_VERSION = 1

Role = Literal["user", "assistant", "system", "tool_result"]


@dataclass
class NormalizedMessage:
    """A single turn in a normalized session transcript.

    Fields
    ------
    role : str
        One of ``"user"``, ``"assistant"``, ``"system"``, ``"tool_result"``.
    content : str
        Human-readable text content of the message. For tool calls this is the
        text portion of the assistant turn. For tool results it is the raw
        result string.
    timestamp : str | None
        ISO 8601 timestamp if available in the source record.
    tool_name : str | None
        Name of the tool called (assistant turns with tool use only).
    tool_input : dict | None
        Structured input arguments to the tool call, if available.
    tool_result : str | None
        Text content of the tool result (tool_result role only).
    tool_call_id : str | None
        Harness call identifier linking a tool invocation and its result.
    is_reasoning : bool
        True for reasoning deltas, separate from user-facing assistant text.
    is_error : bool
        True when this message represents a tool error / failed tool result.
    origin : str | None
        Who produced a user-side turn, where the harness records it:
        ``"human"`` (typed), ``"peer"`` (delivered by another session),
        ``"injected"`` (caveats, compaction summaries, scheduled or
        auto-continuation prompts), or the harness's own ``origin.kind``
        (e.g. ``"task-notification"``). Every non-``"human"`` turn is
        emitted as ``system``: it is not the user's request.
    mid_turn : bool
        True for a message delivered while the agent was already working (a
        background job result, or something typed or sent by a peer). It did
        not start a turn, so it must not be counted as a wake or a new prompt.
    usage_carried : bool
        True for a fragment of one source record that was split into several
        messages when the record's usage sits on another fragment, and for a
        command the user ran. A missing ``usage`` here is not an unknown cost.
    usage_only : bool
        True for an empty message added only to hold the usage of a reply that
        showed nothing (hidden reasoning, an empty content list). The source
        record never was a message, so it is not a citable turn.
    model : str | None
        Model the harness recorded for this assistant message. ``None`` means
        not recorded, not "same as the session's".
    compaction : dict | None
        The context was compacted just before this message. Known keys only:
        ``trigger`` (the harness's word), ``tokens_before``, ``tokens_after``,
        ``summary`` (when it is not a message of its own), ``is_summary``
        (this message is the summary) and ``earlier`` (compactions before this
        one with no message between, oldest first). It annotates an existing message so row
        numbers, which citations use, do not move; a compaction with no later
        message is therefore not represented.
    approval : dict | None
        Permission decision recorded with a tool result: ``decision``
        (``"approved"``/``"rejected"``; any other word as recorded),
        ``authority`` (``"user"``/``"policy"``) and ``reason``, the harness's code.
    """

    role: str
    content: str
    timestamp: str | None = None
    tool_name: str | None = None
    tool_input: dict | None = None
    tool_result: str | None = None
    is_error: bool = False
    tool_call_id: str | None = None
    is_reasoning: bool = False
    usage: dict | None = None
    cwd: str | None = None
    origin: str | None = None
    usage_carried: bool = False
    usage_only: bool = False
    model: str | None = None
    compaction: dict | None = None
    approval: dict | None = None
    mid_turn: bool = False

    def to_dict(self) -> dict:
        """Serialize to JSON-compatible dict (omits ``None`` and ``False`` values)."""
        d = asdict(self)
        return {k: v for k, v in d.items() if v is not None and v is not False}


# Structured session-end block emitted by gptme's SESSION_END hook (see
# gptme/tools/complete.py). It is an HTML comment inside a ``ui_only`` system
# message, so it lives in the transcript but never reaches a provider request.
SESSION_END_BLOCK_OPEN = "<!-- gptme:session-end "
SESSION_END_BLOCK_CLOSE = " -->"


def parse_session_end_block(messages: list[dict]) -> dict[str, Any] | None:
    """Read hook metadata from raw gptme records, before normalization.

    Only ``ui_only`` system records can carry hook metadata; matching user,
    assistant or tool-result text is ordinary content, not a session outcome.
    Callers must restrict extraction to gptme trajectories.

    The newest block wins: a resumed log can carry the block from an earlier
    run, and only the last one describes the session that just finished.
    Malformed payloads are ignored rather than raised — a transcript reader
    must never fail because a diagnostic tail block was truncated.
    """
    for message in reversed(messages):
        if message.get("role") != "system" or message.get("ui_only") is not True:
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if not (
            content.startswith(SESSION_END_BLOCK_OPEN) and content.endswith(SESSION_END_BLOCK_CLOSE)
        ):
            continue
        raw = content[len(SESSION_END_BLOCK_OPEN) : -len(SESSION_END_BLOCK_CLOSE)]
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


@dataclass
class SessionTranscript:
    """Normalized, harness-agnostic session detail and transcript.

    This is the stable machine-readable contract for external consumers.
    The ``schema_version`` field lets consumers detect breaking changes.

    Fields
    ------
    schema_version : int
        Schema version. Currently ``1``.
    session_id : str
        Opaque session identifier (harness-specific, e.g. UUID or path stem).
    harness : str
        One of ``"gptme"``, ``"claude-code"``, ``"codex"``, ``"copilot"``,
        ``"grok"``, ``"pi"``, ``"agy"``, or ``"cursor"``.
    session_name : str | None
        Human-readable session name (e.g. ``"dancing-blue-fish"``).
    project : str | None
        Workspace / project path detected from session metadata.
    model : str | None
        Raw model string from the session (e.g. ``"claude-opus-4-6"``).
    started_at : str | None
        ISO 8601 timestamp of the first message.
    last_activity : str | None
        ISO 8601 timestamp of the last message.
    file_modified_at : str | None
        ISO 8601 modification time of the trajectory file, set only when the
        format records no message timestamps (Grok stream-json or Cursor). It is
        a recency proxy for indexing, not a measured session start: copying or
        touching the file moves it. ``started_at``/``last_activity`` stay
        ``None`` in that case.
    provider : str | None
        Provider recorded by the active Pi branch, when available.
    stop_reason : str | None
        Final assistant stop reason on the active Pi branch, when available.
    usage : dict | None
        Exact normalized Pi token/cache/cost metadata, when available.
    cost : float | None
        Exact total session cost recorded by Pi, when available.
    trajectory_path : str
        Absolute path to the source JSONL file.
    capabilities : list[str]
        Capabilities available for this session. Phase 1 always contains
        ``"view_transcript"`` when messages were successfully read.
    messages : list[NormalizedMessage]
        Normalized transcript messages in chronological order.
    title : str | None
        Session title shown in the harness UI (Claude Code, Cursor). A user-set
        ``custom-title`` wins over the generated ``ai-title``; the last record
        of the winning kind is used.
    title_source : str | None
        ``"custom"`` or ``"ai"``, matching ``title``.
    pr_links : list[dict]
        PRs the session linked (Claude Code ``pr-link`` records), deduplicated
        by URL in first-seen order: ``{"url", "number", "repo"}``.
    git_branch : str | None
        Latest ``gitBranch`` recorded on a message (Claude Code).
    parent_session_id : str | None
        Harness ID of the session this one was started from, when the
        transcript (Claude Code, Codex) or its sidecar (gptme) names it. Codex
        IDs are thread IDs, the last part of the rollout file name.
    parent_reason : str | None
        ``"subagent"`` or ``"fork"``, matching ``parent_session_id``.
    """

    schema_version: int
    session_id: str
    harness: str
    trajectory_path: str
    capabilities: list[str] = field(default_factory=list)
    messages: list[NormalizedMessage] = field(default_factory=list)
    session_name: str | None = None
    project: str | None = None
    model: str | None = None
    started_at: str | None = None
    last_activity: str | None = None
    file_modified_at: str | None = None
    provider: str | None = None
    stop_reason: str | None = None
    usage: dict[str, object] | None = None
    cost: float | None = None
    session_end: dict[str, Any] | None = None
    title: str | None = None
    title_source: str | None = None
    pr_links: list[dict[str, Any]] = field(default_factory=list)
    git_branch: str | None = None
    parent_session_id: str | None = None
    parent_reason: str | None = None
    incomplete_trailing_row: bool = False

    @property
    def turns(self) -> list[NormalizedMessage]:
        """The messages a ``SESSION#turn`` citation counts.

        A reply that showed nothing is kept as an empty ``usage_only`` message
        to hold its usage. It is not a turn: there is nothing to cite, and
        counting it would move every later citation. Empty messages the reader
        always emitted, such as a cut-off gptme reasoning turn, stay turns.
        """
        return [m for m in self.messages if not m.usage_only]

    def to_dict(self) -> dict:
        """Serialize to JSON-compatible dict."""
        d = asdict(self)
        d["messages"] = [m.to_dict() for m in self.messages]
        return d

    def to_json(self, indent: int | None = 2) -> str:
        """Serialize to JSON string."""
        return json.dumps(self.to_dict(), indent=indent, default=str)


# ---------------------------------------------------------------------------
# Format-specific normalizers
# ---------------------------------------------------------------------------


def _ts_str(ts: datetime | None) -> str | None:
    """Convert a datetime to ISO 8601 string, or None."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.isoformat()


# ---------------------------------------------------------------------------
# gptme tool-call parsers (inline — no gptme dependency)
# ---------------------------------------------------------------------------

# Native "tool" format:  @tool_name(call_id): {json}
# The tool name is bounded to one line rather than a word class: MCP tools are
# registered as ``server/tool name`` and gptme's own parser accepts any
# non-newline name before the call-ID suffix (``gptme.tools.base.toolcall_re``).
_NATIVE_TOOL_RE = re.compile(
    r"^@([^\r\n]+?)\(([\w\-:.]+)\):\s*(\{)",
    re.MULTILINE,
)

# Tools whose fence holds file content after a path: ```save path/to/file.py
_FILE_CONTENT_TOOLS = ("save", "append", "patch", "morph", "hashline_edit")


def fenced_blocks(content: str) -> list[tuple[int, int, str, str]]:
    """``(start, end, lang tag, body)`` of each closed top-level fenced block.

    Where a block ends follows gptme's own rule, so a block may be empty and may
    hold other fences.
    """
    blocks = []
    lines = content.split("\n")
    pos = start = first = 0
    tag = ""
    for i, (line, (role, info)) in enumerate(zip(lines, fence_roles(lines))):
        if role in (CLOSE, JOIN):
            # On a joined line the next block starts at its own three backticks.
            end = pos + (len(line) if role == CLOSE else line.index(info) - 3)
            blocks.append((start, end, tag, "\n".join(lines[first:i])))
            start = end
        if role == OPEN:
            start = pos
        if role in (OPEN, JOIN):
            first, tag = i + 1, info
        pos += len(line) + 1
    return blocks


# Harness-injected context blocks. gptme appends these as ``system`` records
# that are *not* tool results (token budget, elapsed time, workspace events,
# agent instructions). They trail a tool-calling turn, so an unlinked implicit
# result must exclude them or they get exported as fabricated tool results.
_INJECTED_CONTEXT_RE = re.compile(
    r"^<(?:budget:[\w-]+|system_info|system-info|system_warning"
    r"|workspace-agent[\w-]*|agent-instructions[\w-]*|agent-workspace[\w-]*"
    r"|role|current-date)[\s>/]"
)


def _is_injected_context(content: str, ui_only: bool = False) -> bool:
    """True for harness context blocks, which are never tool results."""
    content = content.lstrip()
    # The end-of-session record follows ``complete``, so it lands right behind a
    # call. Only a ``ui_only`` record is the hook's: a tool result that happens
    # to contain the same comment (a file that was read) is still a result.
    if ui_only and content.startswith(SESSION_END_BLOCK_OPEN):
        return True
    return bool(_INJECTED_CONTEXT_RE.match(content))


# Attributes of an XML call. gptme takes their values as the tool's arguments,
# e.g. <patch args="path/to/file">.
_XML_ATTRS = r"""((?:\s+[\w-]+=(?:"[^"]*"|'[^']*'))*)\s*"""
_XML_ATTR_VALUE_RE = re.compile(r"""=(?:"([^"]*)"|'([^']*)')""")

# gptme XML format: <tool-use><tool_name>body</tool_name></tool-use>
_XML_TOOLUSE_RE = re.compile(
    r"<tool-use>\s*<([\w-]+)" + _XML_ATTRS + r">(.*?)</\1>\s*</tool-use>",
    re.DOTALL,
)

# gptme Anthropic-style XML: <function_calls><invoke name="…">…</invoke></function_calls>
_FUNCTION_CALLS_RE = re.compile(r"<function_calls>(.*?)</function_calls>", re.DOTALL)
_INVOKE_RE = re.compile(
    r'<invoke\s+name="([\w-]+)"' + _XML_ATTRS + r">(.*?)</invoke>",
    re.DOTALL,
)

# Markdown lang tags that map to a different canonical tool name.
_LANG_TO_TOOL: dict[str, str] = {"py": "ipython"}
# Tags gptme ran until v0.20.0. Since then they are code samples in a reply.
_LEGACY_LANG_TO_TOOL: dict[str, str] = {"bash": "shell", "sh": "shell", "python": "ipython"}
_LEGACY_FENCES_UNTIL = "2024-10-10"

# First-word lang tags that are known gptme tools (the ``block_types`` of
# ``gptme/tools/*.py``).  Others are ignored.
_KNOWN_TOOL_LANGS: frozenset[str] = frozenset(
    {
        "shell",
        "ipython",
        "py",
        "save",
        "append",
        "patch",
        "computer",
        "browser",
        "read",
        "gptme_tool",
        "choice",
        "clarify",
        "complete",
        "elicit",
        "form",
        "gh",
        "hashline_edit",
        "mcp",
        "memory",
        "morph",
        "patch_many",
        "progress",
        "request_tool_change",
        "restart",
        "tmux",
        "todo",
        "vent",
        "watch",
        "yield",
    }
)


def _find_json_end(s: str, start: int) -> int | None:
    """Find the end of a JSON object at s[start:] by brace counting."""
    stack = 0
    in_string = False
    escape = False
    for i, c in enumerate(s[start:], start):
        if escape:
            escape = False
            continue
        if c == "\\":
            escape = True
        elif c == '"' and not escape:
            in_string = not in_string
        elif not in_string:
            if c == "{":
                stack += 1
            elif c == "}":
                stack -= 1
                if stack == 0:
                    return i + 1
    return None


def runs_legacy_fences(timestamp: object) -> bool:
    """Whether gptme still ran ``bash``/``sh``/``python`` fences at ``timestamp`` (ISO 8601)."""
    return isinstance(timestamp, str) and "" < timestamp < _LEGACY_FENCES_UNTIL


def _block_input(tool_name: str, args: str, body: str) -> dict[str, Any]:
    """Input of a call written as a block: a fence's info string or XML attributes."""
    args = args.strip()
    if not args:
        return {"content": body}
    if tool_name in _FILE_CONTENT_TOOLS:
        return {"path": args, "content": body}
    return {"args": args.split(), "content": body}


def _xml_args(attrs: str) -> str:
    """The attribute values of an XML call, as gptme's own output joins them.

    In an attribute, unlike in text, gptme's HTML parser leaves ``&copy=2`` alone:
    only entities that end in a semicolon count.
    """
    values = " ".join(a or b for a, b in _XML_ATTR_VALUE_RE.findall(attrs))
    return re.sub(r"&#?\w+;", lambda m: unescape(m.group()), values)


def parse_gptme_toolcalls(content: str, *, legacy_fences: bool = False) -> list[dict[str, Any]]:
    """Parse tool calls from a gptme assistant message.

    Handles three formats:

    * **Native** (``@tool(id): {json}``) — has explicit call IDs.
    * **Markdown** (fenced code blocks) — call IDs are ``None``.
    * **XML** (``<tool-use>`` or ``<function_calls>``) — call IDs are ``None``.

    ``legacy_fences`` also reads ``bash``, ``sh`` and ``python`` fences as calls,
    for messages from before gptme v0.20.0. gptme no longer runs those.

    Returns a list of dicts sorted by start position, each with keys:
    ``tool_name``, ``tool_input``, ``call_id``, ``start``, ``end``.

    Note: ``benchmark/pier-gptme/scripts/eval/pier_gptme.py`` implements the
    same three-format parsing by importing ``gptme.tools.base.ToolUse``.  That
    path requires a gptme install and is an offline smoke harness; this
    implementation is inline (no gptme dependency) and is used at runtime by
    the gptme-sessions ATIF adapter.
    """
    results: list[dict[str, Any]] = []

    # Every fenced block, including ones that are not tool calls. Native
    # ``@tool(id): {...}`` or XML syntax inside a fence is example text (docs, quoted
    # transcripts), not an invocation — gptme's own parser skips these ranges
    # too. Without this, a ```txt example would be exported as a real call.
    fence_ranges = [(start, end) for start, end, _, _ in fenced_blocks(content)]

    def in_fence(pos: int) -> bool:
        return any(start <= pos < end for start, end in fence_ranges)

    # --- Native @tool(id): {json} ---
    search_from = 0
    while m := _NATIVE_TOOL_RE.search(content, search_from):
        enclosing = next((end for start, end in fence_ranges if start <= m.start() < end), None)
        if enclosing is not None:
            search_from = enclosing
            continue
        tool_name = m.group(1)
        call_id = m.group(2)
        json_start = m.end() - 1  # the '{' captured in group 3
        json_end = _find_json_end(content, json_start)
        if json_end is None:
            search_from = m.end()
            continue
        raw_args = content[json_start:json_end]
        try:
            kwargs: dict[str, Any] = json.loads(raw_args, strict=False)
        except ValueError:
            # gptme repairs malformed arguments and runs the call anyway.
            kwargs = {"raw": raw_args}
        results.append(
            {
                "tool_name": tool_name,
                "tool_input": kwargs,
                "call_id": call_id,
                "start": m.start(),
                "end": json_end,
            }
        )
        search_from = json_end

    # --- Markdown fenced code blocks ---
    for start, end, lang_tag, body in fenced_blocks(content):
        if not lang_tag:
            continue
        lang_first = lang_tag.split()[0].lower()
        if lang_first in _KNOWN_TOOL_LANGS:
            tool_name = _LANG_TO_TOOL.get(lang_first, lang_first)
        elif legacy_fences and lang_first in _LEGACY_LANG_TO_TOOL:
            tool_name = _LEGACY_LANG_TO_TOOL[lang_first]
        else:
            continue
        tool_input = _block_input(tool_name, lang_tag[len(lang_first) :], body)
        results.append(
            {
                "tool_name": tool_name,
                "tool_input": tool_input,
                "call_id": None,
                "start": start,
                "end": end,
            }
        )

    # --- XML <tool-use> ---
    for m in _XML_TOOLUSE_RE.finditer(content):
        if in_fence(m.start()):
            continue
        tool_name = m.group(1)
        results.append(
            {
                "tool_name": tool_name,
                "tool_input": _block_input(
                    tool_name, _xml_args(m.group(2)), unescape(m.group(3).strip())
                ),
                "call_id": None,
                "start": m.start(),
                "end": m.end(),
            }
        )

    # --- XML <function_calls> (Anthropic-style used by some gptme sessions) ---
    for wrapper in _FUNCTION_CALLS_RE.finditer(content):
        if in_fence(wrapper.start()):
            continue
        invokes = list(_INVOKE_RE.finditer(wrapper.group(1)))
        for index, m in enumerate(invokes):
            tool_name = m.group(1)
            args = _xml_args(m.group(2))
            body = m.group(3).strip()
            # Extract simple <param>value</param> pairs inside invoke body. With
            # attributes, the body is the tool's content and may hold any tags.
            params: dict[str, Any] = {}
            if not args:
                for pm in re.finditer(r"<([\w]+)>(.*?)</\1>", body, re.DOTALL):
                    params[pm.group(1)] = unescape(pm.group(2).strip())
            results.append(
                {
                    "tool_name": tool_name,
                    "tool_input": params or _block_input(tool_name, args, unescape(body)),
                    "call_id": None,
                    # Consume wrapper tags with the first/last call so they
                    # do not become assistant prose during normalization.
                    "start": wrapper.start() if index == 0 else wrapper.start(1) + m.start(),
                    "end": (
                        wrapper.end() if index == len(invokes) - 1 else wrapper.start(1) + m.end()
                    ),
                }
            )

    results.sort(key=lambda x: x["start"])
    # Inner syntax belongs to the enclosing call's arguments, not the trace.
    outer_calls: list[dict[str, Any]] = []
    end = 0
    for call in results:
        if call["start"] < end:
            continue
        outer_calls.append(call)
        end = call["end"]
    return outer_calls


def _normalize_gptme(
    msgs: list[dict], *, include_reasoning: bool = False
) -> list[NormalizedMessage]:
    """Normalize gptme conversation.jsonl messages.

    gptme format: each record has top-level ``role``, ``content``, ``timestamp``.
    Role values: ``"user"``, ``"assistant"``, ``"system"``.

    Tool calls are embedded in assistant ``content`` in three formats:

    * **Markdown** fenced code blocks: `` ```shell\\nls -la\\n``` ``
    * **XML**: ``<tool-use><shell>ls -la</shell></tool-use>``
    * **Native** (@tool format): ``@shell(abc123): {"command": "ls -la"}``

    Tool results (``system`` records) are emitted as ``role="tool_result"``
    when ``call_id`` is set on the record (native format) or when the record
    immediately follows an assistant message that contained tool calls (implicit
    window). Harness-injected context (``<system_info>``, ``<system_warning>``,
    ``<budget:…>``, ``<workspace-agent-*>``, ``<agent-instructions>``) is never
    a result and stays ``role="system"``. Unlinked results remain unlinked
    (``tool_call_id=None``); they are never guessed.
    """
    normalized: list[NormalizedMessage] = []
    implicit_tool_window = False  # True after an assistant step with tool calls
    model_starts: list[tuple[int, object]] = []

    for msg in msgs:
        role = msg.get("role", "")
        if role not in ("user", "assistant", "system"):
            continue
        content = msg.get("content", "") or ""
        if not isinstance(content, str):
            content = json.dumps(content)
        ts = _ts_str(_parse_timestamp(msg.get("timestamp", "")))
        metadata = msg.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        usage = metadata.get("usage") or None
        # gptme records the cost next to the counters, not among them.
        reported_cost = metadata.get("cost")
        if (
            isinstance(reported_cost, (int, float))
            and not isinstance(reported_cost, bool)
            and (usage is None or isinstance(usage, dict))
            and not (isinstance(usage, dict) and "cost" in usage)
        ):
            usage = {**(usage or {}), "cost": reported_cost}
        model_starts.append((len(normalized), metadata.get("model")))
        call_id: str | None = msg.get("call_id") or None  # set on system msgs (native fmt)

        if role == "system":
            # Injected context is never a result, even when gptme's native tool
            # loop stamped a call ID onto every system record in the turn.
            if not _is_injected_context(content, msg.get("ui_only") is True) and (
                call_id or implicit_tool_window
            ):
                normalized.append(
                    NormalizedMessage(
                        role="tool_result",
                        content=content,
                        timestamp=ts,
                        tool_result=content,
                        tool_call_id=call_id,
                    )
                )
                if call_id:
                    # An explicit call-ID result closes the implicit window.
                    implicit_tool_window = False
            else:
                normalized.append(NormalizedMessage(role="system", content=content, timestamp=ts))
            continue

        implicit_tool_window = False

        if role == "user":
            normalized.append(NormalizedMessage(role="user", content=content, timestamp=ts))
            continue

        # Never interpret a tool example inside thinking as an actual call.
        if isinstance(msg.get("content"), str) or msg.get("content") is None:
            content, thought, marked = gptme_parts(msg, include_partial=include_reasoning)
            # Preserve the position, timestamp and usage of a reasoning-only
            # turn even when its text is hidden or the recording was cut off.
            if (include_reasoning and thought) or (marked and not content):
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content=thought if include_reasoning else "",
                        timestamp=ts,
                        is_reasoning=True,
                        usage=usage if not content else None,
                        usage_carried=bool(content),
                    )
                )
            if marked and not content:
                continue
        tool_calls = parse_gptme_toolcalls(content, legacy_fences=runs_legacy_fences(ts))
        if not tool_calls:
            normalized.append(
                NormalizedMessage(role="assistant", content=content, timestamp=ts, usage=usage)
            )
            continue

        # Preserve prose before, between, and after tool calls, carrying usage
        # only once even when the original message expands into several turns.
        cursor = 0
        pending_usage = usage
        emitted = 0
        for tc in tool_calls:
            text = content[cursor : tc["start"]].strip()
            if text:
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content=text,
                        timestamp=ts,
                        usage=pending_usage,
                        usage_carried=emitted > 0,
                    )
                )
                emitted += 1
                pending_usage = None
            normalized.append(
                NormalizedMessage(
                    role="assistant",
                    content="",
                    timestamp=ts,
                    tool_name=tc["tool_name"],
                    tool_input=tc["tool_input"],
                    tool_call_id=tc["call_id"],
                    usage=pending_usage,
                    usage_carried=emitted > 0,
                )
            )
            emitted += 1
            pending_usage = None
            cursor = tc["end"]
        text = content[cursor:].strip()
        if text:
            normalized.append(
                NormalizedMessage(
                    role="assistant", content=text, timestamp=ts, usage_carried=emitted > 0
                )
            )

        implicit_tool_window = True

    annotate_models(normalized, model_starts)
    return normalized


def cc_session_metadata(msgs: list[dict]) -> dict[str, Any]:
    """Title, linked PRs and latest git branch from Claude Code records. Pure."""
    titles: dict[str, str] = {}
    pr_links: list[dict[str, Any]] = []
    seen: set[str] = set()
    branch: str | None = None
    for record in msgs:
        rec_type = record.get("type")
        if rec_type == "custom-title" and isinstance(record.get("customTitle"), str):
            titles["custom"] = record["customTitle"]
        elif rec_type == "ai-title" and isinstance(record.get("aiTitle"), str):
            titles["ai"] = record["aiTitle"]
        elif rec_type == "pr-link" and isinstance(record.get("prUrl"), str):
            url = record["prUrl"]
            if url not in seen:
                seen.add(url)
                number = record.get("prNumber")
                pr_links.append(
                    {
                        "url": url,
                        "number": number if isinstance(number, int) else None,
                        "repo": record.get("prRepository")
                        if isinstance(record.get("prRepository"), str)
                        else None,
                    }
                )
        git_branch = record.get("gitBranch")
        if isinstance(git_branch, str) and git_branch:
            branch = git_branch
    source = "custom" if titles.get("custom") else ("ai" if titles.get("ai") else None)
    return {
        "title": titles[source] if source else None,
        "title_source": source,
        "pr_links": pr_links,
        "git_branch": branch,
    }


def _cc_queued_message(record: dict, ts: str | None) -> NormalizedMessage | None:
    """A message Claude Code delivered mid-turn, or None for other attachments.

    These are ``queued_command`` attachments; no user record repeats them.
    """
    att = record.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return None
    content = message_text(att.get("prompt"))
    if not content:
        return None
    origin = cc_origin(att)
    # Records without an origin still name the mode or carry the tag.
    if not att.get("origin") and (
        att.get("commandMode") == "task-notification" or content.startswith("<task-notification>")
    ):
        origin = "task-notification"
    return NormalizedMessage(
        role="user" if origin == "human" else "system",
        content=content,
        timestamp=ts,
        origin=origin,
        mid_turn=True,
    )


def _normalize_cc(msgs: list[dict], *, include_reasoning: bool = False) -> list[NormalizedMessage]:
    """Normalize Claude Code .jsonl messages.

    CC format: each record has ``type`` in (``"user"``, ``"assistant"``, ``"result"``).
    - assistant: message.content is a list of blocks (text or tool_use)
    - user: message.content is a prompt string, or a list of text/tool_result blocks
    - attachment: a ``queued_command`` is a message that arrived mid-turn
    """
    normalized: list[NormalizedMessage] = []
    model_starts: list[tuple[int, object]] = []
    model_by_msg_id: dict[str, object] = {}
    # Keep every boundary, including those between deferred hidden replies.
    compactions: list[tuple[int, dict[str, Any], frozenset[str]]] = []
    summaries_at: set[int] = set()
    usage_target_by_msg_id: dict[str, NormalizedMessage] = {}
    pending_usage_by_msg_id: dict[
        str, tuple[int, dict[str, int], str | None, str | None, bool]
    ] = {}

    for record in msgs:
        rec_type = record.get("type", "")
        ts = _ts_str(_parse_timestamp(record_timestamp(record) or ""))
        raw_cwd = record.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else None

        if rec_type == "assistant":
            msg_obj = record.get("message")
            if not isinstance(msg_obj, dict):
                continue
            content_list = msg_obj.get("content", [])
            if isinstance(content_list, str):
                content_list = [{"type": "text", "text": content_list}]
            if not isinstance(content_list, list):
                continue
            raw_usage = msg_obj.get("usage")
            usage = normalize_usage(raw_usage, CC_USAGE_FIELDS)
            details = (
                raw_usage.get("output_tokens_details") if isinstance(raw_usage, dict) else None
            )
            reasoning_usage = normalize_usage(details, CC_REASONING_FIELDS)
            if reasoning_usage is not None:
                usage = {**(usage or {}), **reasoning_usage}
            raw_msg_id = msg_obj.get("id")
            msg_id = raw_msg_id if isinstance(raw_msg_id, str) and raw_msg_id else None

            model_starts.append((len(normalized), msg_obj.get("model")))
            if msg_id is not None:
                model_by_msg_id[msg_id] = msg_obj.get("model")

            emitted: list[NormalizedMessage] = []
            thought, has_thinking = thinking_blocks(content_list)
            if include_reasoning and thought:
                emitted.append(
                    NormalizedMessage(
                        role="assistant",
                        content=thought,
                        timestamp=ts,
                        cwd=cwd,
                        is_reasoning=True,
                    )
                )
            # Combine assistant text into one turn, then emit tool calls after it.
            text_parts: list[str] = []
            tool_messages: list[NormalizedMessage] = []
            for item in content_list:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
                elif item.get("type") == "tool_use":
                    tool_name = item.get("name", "")
                    tool_input = item.get("input") or {}
                    tool_messages.append(
                        NormalizedMessage(
                            role="assistant",
                            content="",
                            timestamp=ts,
                            tool_name=tool_name,
                            tool_input=tool_input if isinstance(tool_input, dict) else {},
                            tool_call_id=item.get("id") or None,
                            cwd=cwd,
                        )
                    )
            # Emit the text turn before tool calls (if any text)
            text = "\n".join(p for p in text_parts if p).strip()
            if text:
                emitted.append(
                    NormalizedMessage(role="assistant", content=text, timestamp=ts, cwd=cwd)
                )
            emitted.extend(tool_messages)
            non_reasoning = next((m for m in emitted if not m.is_reasoning), None)
            if msg_id is not None and msg_id in usage_target_by_msg_id:
                prev_target = usage_target_by_msg_id[msg_id]
                latest_usage = merge_usage(prev_target.usage, usage)
                if prev_target.is_reasoning and non_reasoning is not None:
                    prev_target.usage = None
                    non_reasoning.usage = latest_usage
                    usage_target_by_msg_id[msg_id] = non_reasoning
                elif usage is not None:
                    prev_target.usage = latest_usage
            else:
                pending_entry = pending_usage_by_msg_id.get(msg_id) if msg_id is not None else None
                effective_usage = merge_usage(pending_entry[1] if pending_entry else None, usage)
                if effective_usage is not None:
                    if emitted:
                        target = non_reasoning if non_reasoning is not None else emitted[0]
                        target.usage = effective_usage
                        if msg_id is not None:
                            usage_target_by_msg_id[msg_id] = target
                            pending_usage_by_msg_id.pop(msg_id, None)
                    elif msg_id is not None:
                        if pending_entry is not None:
                            pending_usage_by_msg_id[msg_id] = (
                                pending_entry[0],
                                effective_usage,
                                pending_entry[2],
                                pending_entry[3],
                                pending_entry[4] or has_thinking,
                            )
                        else:
                            pending_usage_by_msg_id[msg_id] = (
                                len(normalized),
                                effective_usage,
                                ts,
                                cwd,
                                has_thinking,
                            )
                    else:
                        # Holds the usage of a reply that showed nothing. Before
                        # gptme-contrib#3917 no message stood here, so ``turns``
                        # skips it and citation numbers match that baseline.
                        emitted.append(
                            NormalizedMessage(
                                role="assistant",
                                content="",
                                timestamp=ts,
                                cwd=cwd,
                                is_reasoning=has_thinking,
                                usage=effective_usage,
                                usage_only=True,
                            )
                        )
            normalized.extend(emitted)

        elif rec_type == "system" and record.get("subtype") == "compact_boundary":
            raw_meta = record.get("compactMetadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            trigger = meta.get("trigger")
            compactions.append(
                (
                    len(normalized),
                    known(
                        trigger=trigger if isinstance(trigger, str) else None,
                        tokens_before=token_counter(meta.get("preTokens")),
                        tokens_after=token_counter(meta.get("postTokens")),
                    ),
                    frozenset(pending_usage_by_msg_id),
                )
            )

        elif rec_type == "user":
            if record.get("isCompactSummary") is True:
                summaries_at.add(len(normalized))
            approval = cc_approval(record)
            content_list = record.get("message", {}).get("content", [])
            origin = cc_origin(record)
            injected = origin != "human"
            if isinstance(content_list, str):
                # A typed prompt (and `claude -p` input) is a bare string.
                # Caveats and compaction summaries share the shape; nobody typed those.
                if content_list.strip():
                    normalized.append(
                        NormalizedMessage(
                            role="system" if injected else "user",
                            content=content_list,
                            timestamp=ts,
                            origin=origin,
                        )
                    )
                continue
            if not isinstance(content_list, list):
                continue
            for item in content_list:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_result":
                    result_content = item.get("content", "")
                    if isinstance(result_content, list):
                        result_str = " ".join(
                            c.get("text", str(c)) if isinstance(c, dict) else str(c)
                            for c in result_content
                        )
                    else:
                        result_str = str(result_content) if result_content else ""
                    normalized.append(
                        NormalizedMessage(
                            role="tool_result",
                            content=result_str,
                            timestamp=ts,
                            tool_result=result_str,
                            is_error=bool(item.get("is_error")),
                            tool_call_id=item.get("tool_use_id") or None,
                            approval=approval,
                        )
                    )
                elif item.get("type") == "text":
                    text = item.get("text", "")
                    if text:
                        normalized.append(
                            NormalizedMessage(
                                role="system" if injected else "user",
                                content=text,
                                timestamp=ts,
                                origin=origin,
                            )
                        )

        elif rec_type == "attachment":
            queued = _cc_queued_message(record, ts)
            if queued is not None:
                normalized.append(queued)

        elif rec_type == "result":
            # Final result record — emit as system message if it has content
            result = record.get("result", "")
            if result and isinstance(result, str):
                normalized.append(NormalizedMessage(role="system", content=result, timestamp=ts))

    # Before the inserts below, which move the recorded indexes.
    annotate_models(normalized, model_starts)

    placeholders: dict[int, list[tuple[str, NormalizedMessage]]] = {}
    for msg_id, (
        insert_idx,
        pending_usage,
        pending_ts,
        pending_cwd,
        is_reasoning,
    ) in pending_usage_by_msg_id.items():
        placeholder = NormalizedMessage(
            role="assistant",
            content="",
            timestamp=pending_ts,
            cwd=pending_cwd,
            is_reasoning=is_reasoning,
            usage=pending_usage,
            usage_only=True,
        )
        annotate_models([placeholder], [(0, model_by_msg_id.get(msg_id))])
        placeholders.setdefault(insert_idx, []).append((msg_id, placeholder))

    return merge_placeholders(normalized, placeholders, compactions, summaries_at)


def _codex_output_text(output: object) -> tuple[str, bool]:
    """The text of a Codex tool result, and whether a command in it failed."""
    result = decode_codex_result(output)
    lines: list[str] = []
    for part in result.parts:
        lines.append(part.text)
        if part.structured:
            # Keep async completion evidence when unwrapping the JSON output.
            lines += [
                f"Process running with session ID {handle.partition(':')[2]}"
                for handle in part.handles
            ]
    text = "\n".join(lines)
    if result.parts and not result.parts[-1].structured:
        text = text.removesuffix("\n")
    failed = result.exit_code not in (None, 0) or result.script_failed or result.could_not_run
    return text, failed


def _normalize_codex(
    msgs: list[dict], *, include_reasoning: bool = False
) -> list[NormalizedMessage]:
    """Normalize Codex CLI .jsonl messages.

    Codex format uses typed records:
    - ``response_item`` with payload.type == ``"message"``: assistant/user text
    - ``response_item`` with payload.type in function/custom_tool_call: tool call
    - ``response_item`` with payload.type in function/custom_tool_call_output: tool result
    Developer messages map to system instructions, never assistant actions.
    """
    normalized: list[NormalizedMessage] = []
    current_cwd: str | None = None
    pending_assistant_idx: int | None = None
    pending_hidden_reasoning: tuple[int, str | None, int, int] | None = None
    reply_ended = False
    last_total_usage: dict | None = None
    model_starts: list[tuple[int, object]] = []
    compactions: list[tuple[int, dict[str, Any]]] = []

    for record in msgs:
        record = project_legacy_record(record)
        rec_type = record.get("type", "")
        ts = _ts_str(record_datetime(record.get("timestamp", "")))

        if rec_type in ("session_meta", "turn_context"):
            payload = record.get("payload") or {}
            raw_cwd = payload.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd:
                current_cwd = raw_cwd
            if payload.get("model"):
                model_starts.append((len(normalized), payload["model"]))
            continue

        if rec_type == "compacted":
            compactions.append((len(normalized), codex_compaction(record)))
            continue

        if rec_type == "event_msg":
            payload = record.get("payload") or {}
            if payload.get("type") == "token_count":
                info = payload.get("info")
                if isinstance(info, dict):
                    total = info.get("total_token_usage")
                    if isinstance(total, dict) and total == last_total_usage:
                        continue
                    if isinstance(total, dict):
                        last_total_usage = total
                    usage = normalize_usage(info.get("last_token_usage"), CODEX_USAGE_FIELDS)
                    if usage is not None and (
                        pending_assistant_idx is not None or pending_hidden_reasoning is not None
                    ):
                        # Codex counts cached input inside input_tokens; gptme keeps them apart.
                        if "input_tokens" in usage:
                            cached = usage.get("cache_read_tokens", 0)
                            usage["input_tokens"] = max(0, usage["input_tokens"] - cached)
                        if pending_assistant_idx is not None:
                            normalized[pending_assistant_idx].usage = usage
                            pending_assistant_idx = None
                        elif pending_hidden_reasoning is not None:
                            idx, hidden_ts, n_models, n_compactions = pending_hidden_reasoning
                            shift_marks(model_starts, compactions, idx, n_models, n_compactions)
                            normalized.insert(
                                idx,
                                NormalizedMessage(
                                    role="assistant",
                                    content="",
                                    timestamp=hidden_ts or ts,
                                    is_reasoning=True,
                                    usage=usage,
                                    usage_only=True,
                                ),
                            )
                        pending_hidden_reasoning = None
                        reply_ended = False
            continue

        if rec_type == "response_item":
            payload = record.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            payload_type = payload.get("type", "")

            if payload_type == "reasoning":
                if reply_ended:
                    pending_assistant_idx = None
                    reply_ended = False
                summary = codex_summary(payload) if include_reasoning else ""
                if summary:
                    normalized.append(
                        NormalizedMessage(
                            role="assistant", content=summary, timestamp=ts, is_reasoning=True
                        )
                    )
                    if pending_assistant_idx is None:
                        pending_assistant_idx = len(normalized) - 1
                    pending_hidden_reasoning = None
                elif pending_assistant_idx is None and pending_hidden_reasoning is None:
                    pending_hidden_reasoning = (
                        len(normalized),
                        ts,
                        len(model_starts),
                        len(compactions),
                    )
            elif payload_type == "message":
                role = payload.get("role", "assistant")
                # content can be a list of content blocks or a plain string
                content_raw = payload.get("content", "")
                if isinstance(content_raw, list):
                    text_parts = [
                        c.get("text", "") if isinstance(c, dict) else str(c) for c in content_raw
                    ]
                    content = "\n".join(p for p in text_parts if p).strip()
                else:
                    content = str(content_raw) if content_raw else ""
                if role == "developer" or (
                    role == "user" and codex_source(payload, interactive=False)[0] == "injected"
                ):
                    role = "system"
                elif role not in ("user", "assistant", "system"):
                    role = "assistant"
                normalized.append(NormalizedMessage(role=role, content=content, timestamp=ts))
                if role == "user":
                    pending_assistant_idx = None
                    pending_hidden_reasoning = None
                    reply_ended = False
                elif role == "assistant":
                    if reply_ended:
                        pending_assistant_idx = None
                        reply_ended = False
                    if (
                        pending_assistant_idx is None
                        or normalized[pending_assistant_idx].is_reasoning
                    ):
                        pending_assistant_idx = len(normalized) - 1
                    pending_hidden_reasoning = None

            elif payload_type in ("function_call", "custom_tool_call"):
                tool_name = payload.get("name", "")
                args = (
                    payload.get("input", "")
                    if payload_type == "custom_tool_call"
                    else payload.get("arguments", "")
                )
                if isinstance(args, str):
                    try:
                        decoded = json.loads(args)
                        tool_input: dict = decoded if isinstance(decoded, dict) else {"raw": args}
                    except (json.JSONDecodeError, ValueError):
                        tool_input = {"raw": args}
                else:
                    tool_input = args if isinstance(args, dict) else {}
                call_cwd = tool_input.get("workdir")
                if not isinstance(call_cwd, str) or not call_cwd:
                    call_cwd = current_cwd
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        timestamp=ts,
                        tool_name=tool_name,
                        tool_input=tool_input,
                        tool_call_id=payload.get("call_id") or None,
                        cwd=call_cwd,
                    )
                )
                if reply_ended:
                    pending_assistant_idx = None
                    reply_ended = False
                if pending_assistant_idx is None or normalized[pending_assistant_idx].is_reasoning:
                    pending_assistant_idx = len(normalized) - 1
                pending_hidden_reasoning = None

            elif payload_type in ("function_call_output", "custom_tool_call_output"):
                output, is_error = _codex_output_text(payload.get("output") or "")
                normalized.append(
                    NormalizedMessage(
                        role="tool_result",
                        content=output,
                        timestamp=ts,
                        tool_result=output,
                        is_error=is_error,
                        tool_call_id=payload.get("call_id") or None,
                    )
                )
                reply_ended = True

    annotate_models(normalized, model_starts)
    annotate_compactions(normalized, compactions)
    return normalized


def _normalize_copilot(msgs: list[dict]) -> list[NormalizedMessage]:
    """Normalize Copilot CLI events.jsonl messages.

    Copilot format uses typed events:
    - ``assistant.message``: agent turn with toolRequests[]
    - ``tool.execution_complete``: tool result
    - ``user.message``: user input (if present)
    """
    normalized: list[NormalizedMessage] = []

    for record in msgs:
        rec_type = record.get("type", "")
        ts = _ts_str(_parse_timestamp(record.get("timestamp", "")))
        data = record.get("data") or {}

        if rec_type == "assistant.message":
            text = data.get("text", "") or ""
            tool_requests = data.get("toolRequests") or []
            if text:
                normalized.append(NormalizedMessage(role="assistant", content=text, timestamp=ts))
            for req in tool_requests:
                tool_name = req.get("name", "")
                args = req.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        tool_input = json.loads(args)
                    except (json.JSONDecodeError, ValueError):
                        tool_input = {"raw": args}
                else:
                    tool_input = args if isinstance(args, dict) else {}
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        timestamp=ts,
                        tool_name=tool_name,
                        tool_input=tool_input,
                        tool_call_id=req.get("toolCallId") or None,
                    )
                )

        elif rec_type == "tool.execution_complete":
            success = data.get("success", True)
            result = data.get("result") or {}
            content = result.get("detailedContent", "") or result.get("content", "") or ""
            if isinstance(content, list):
                content = " ".join(str(c) for c in content)
            if not content and not success:
                # Failed calls carry no `result`, only `error: {message, code}`.
                error = data.get("error") or {}
                content = error.get("message", "") if isinstance(error, dict) else str(error)
            normalized.append(
                NormalizedMessage(
                    role="tool_result",
                    content=str(content),
                    timestamp=ts,
                    tool_result=str(content),
                    is_error=not success,
                    tool_call_id=data.get("toolCallId") or None,
                )
            )

        elif rec_type == "user.message":
            text = data.get("text", "") or ""
            if text:
                normalized.append(NormalizedMessage(role="user", content=text, timestamp=ts))

    return normalized


def _normalize_pi(msgs: list[dict]) -> list[NormalizedMessage]:
    """Normalize the active branch of a Pi native v3 tree session."""
    from .pi_transcript import normalize_pi_active

    return normalize_pi_active(active_pi_records(msgs))


# Nested Grok variants (FileContent, TodosUpdated) put the prompt text on
# these keys next to metadata such as absolute_path. Prefer them so a
# multi-string payload is not dropped by the unique-string fallback.
_GROK_VARIANT_CONTENT_KEYS = (
    "output_for_prompt",
    "tool_output_for_prompt",
    "content",
    "raw_output",
    "content_concise",
    "tool_output_for_prompt_concise",
    "summary_for_prompt",
)


def _grok_coerce_text(value: object) -> str:
    """Return prompt text, including Grok's byte-ordinal lists for stdout."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if (
        isinstance(value, list)
        and value
        and all(isinstance(item, int) and 0 <= item <= 255 for item in value)
    ):
        return bytes(value).decode("utf-8", errors="replace")
    return ""


def _grok_output(raw: dict) -> tuple[str, bool]:
    """Read inline, polled, or variant output, including nested exit status."""
    output = _grok_coerce_text(raw.get("output_for_prompt")) or _grok_coerce_text(raw.get("output"))
    if not output:
        output = _grok_coerce_text(raw.get("stdout")) or _grok_coerce_text(raw.get("stderr"))
    exit_code = raw.get("exit_code")
    is_error = isinstance(exit_code, int) and exit_code != 0
    result = raw.get("Result")
    results = result if isinstance(result, list) else [result]
    parts = []
    for item in results:
        if not isinstance(item, dict):
            continue
        text, failed = _grok_output(item)
        if text:
            parts.append(text)
        is_error |= failed
    output = output or "\n".join(parts)
    if not output:
        preferred = []
        for key, variant in raw.items():
            if key == "Result" or not isinstance(variant, dict):
                continue
            for field in _GROK_VARIANT_CONTENT_KEYS:
                text = _grok_coerce_text(variant.get(field))
                if text:
                    preferred.append(text)
                    break
        if len(preferred) == 1:
            output = preferred[0]
        elif not preferred:
            # Variant payloads such as TodosUpdated carry a summary next to
            # structured state. Only use a single direct string field; descending
            # into state or choosing among several strings would invent output.
            # ImageContent strings are image metadata, not prompt text.
            candidates = [
                value
                for key, variant in raw.items()
                if key not in ("Result", "ImageContent") and isinstance(variant, dict)
                for value in variant.values()
                if isinstance(value, str)
            ]
            if len(candidates) == 1:
                output = candidates[0]
    return str(output), is_error


def _normalize_grok(msgs: list[dict]) -> list[NormalizedMessage]:
    """Normalize Grok deltas and consolidate updates by toolCallId.

    Results retain their first update position; later snapshots enrich that
    result. Completed inline output replaces progress, even when shorter.
    Background output can arrive after the completed BackgroundTaskStarted
    envelope or through a later TaskOutput poll.
    """
    normalized: list[NormalizedMessage] = []
    results: dict[str, NormalizedMessage] = {}
    background: dict[str, str] = {}
    background_calls: set[str] = set()
    background_pending: set[str] = set()
    finalized: set[str] = set()
    placeholder_results: set[str] = set()
    delta_type: str | None = None
    pending_assistant_idx: int | None = None
    reply_ended = False

    def put_result(
        call_id: str,
        text: str,
        ts: str | None,
        is_error: bool,
        authoritative: bool,
        final: bool = False,
        placeholder: bool = False,
    ) -> None:
        previous = results.get(call_id) if call_id else None
        if previous is None:
            previous = NormalizedMessage(
                role="tool_result",
                content=text,
                timestamp=ts,
                tool_result=text,
                tool_call_id=call_id or None,
                is_error=is_error,
            )
            normalized.append(previous)
            if call_id:
                results[call_id] = previous
        else:
            if placeholder and previous.content and call_id not in placeholder_results:
                previous.is_error = is_error if authoritative else (previous.is_error or is_error)
                return
            if authoritative or (text and not placeholder and call_id in placeholder_results):
                previous.content = text
                previous.tool_result = text
            elif call_id not in finalized and len(text) > len(previous.content):
                # A late progress snapshot may enrich a non-final result, but it
                # must never overwrite output already finalized by a completion.
                previous.content = text
                previous.tool_result = text
            # An authoritative snapshot supersedes every prior flag; a
            # non-authoritative progress snapshot may only add an error.
            previous.is_error = is_error if authoritative else (previous.is_error or is_error)
        if call_id:
            if placeholder:
                placeholder_results.add(call_id)
            elif text:
                placeholder_results.discard(call_id)
        if final and call_id:
            finalized.add(call_id)

    for record in msgs:
        rec_type = record.get("type", "")
        ts = _ts_str(_parse_timestamp(record.get("timestamp", "")))
        if rec_type in ("thought", "text"):
            content = record.get("data") or record.get("content") or ""
            if content:
                if delta_type == rec_type:
                    normalized[-1].content += str(content)
                else:
                    normalized.append(
                        NormalizedMessage(
                            role="assistant",
                            content=str(content),
                            timestamp=ts,
                            is_reasoning=rec_type == "thought",
                        )
                    )
                    if reply_ended:
                        pending_assistant_idx = None
                        reply_ended = False
                    if pending_assistant_idx is None or (
                        rec_type == "text" and normalized[pending_assistant_idx].is_reasoning
                    ):
                        pending_assistant_idx = len(normalized) - 1
                delta_type = rec_type
            continue
        delta_type = None

        if rec_type == "usage":
            usage = normalize_usage(record.get("usage"), CC_USAGE_FIELDS)
            if usage is not None and pending_assistant_idx is not None:
                normalized[pending_assistant_idx].usage = usage
                pending_assistant_idx = None
                reply_ended = False
            continue

        if rec_type == "error":
            message = record.get("message") or record.get("data") or record.get("content")
            if message:
                normalized.append(
                    NormalizedMessage(
                        role="system",
                        content=str(message),
                        timestamp=ts,
                        is_error=True,
                    )
                )
        elif rec_type == "tool_call":
            tool_name = record.get("toolName", "")
            raw_input = record.get("rawInput") or {}
            if tool_name:
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        timestamp=ts,
                        tool_name=tool_name,
                        tool_input=raw_input if isinstance(raw_input, dict) else {},
                        tool_call_id=record.get("toolCallId") or None,
                    )
                )
                if reply_ended:
                    pending_assistant_idx = None
                    reply_ended = False
                if pending_assistant_idx is None or normalized[pending_assistant_idx].is_reasoning:
                    pending_assistant_idx = len(normalized) - 1
        elif rec_type == "tool_call_update":
            status = record.get("status")
            if status not in ("completed", "in_progress"):
                continue
            call_id = record.get("toolCallId") or ""
            raw = record.get("rawOutput") or {}
            if not isinstance(raw, dict):
                raw = {}
            output, is_error = _grok_output(raw)
            parts = []
            images = []
            for block in record.get("content") or []:
                inner = block.get("content") if isinstance(block, dict) else None
                if isinstance(inner, dict) and inner.get("text"):
                    parts.append(str(inner["text"]))
                elif isinstance(inner, dict) and inner.get("type") == "image":
                    # Keep image-only reads nonempty without hiding real text.
                    images.append(f"[image: {inner.get('mimeType') or 'unknown type'}]")
            text = "\n".join(parts) or output
            placeholder = not text and bool(images)
            text = text or "\n".join(images)
            if raw.get("type") == "BackgroundTaskStarted":
                task_id = raw.get("task_id")
                if task_id and call_id:
                    background[str(task_id)] = call_id
                    background_calls.add(call_id)
                    background_pending.add(call_id)
            if text or status == "completed":
                # Background output streams as a series of growing, cumulative
                # ``in_progress`` snapshots (empirically ~38.7k growing vs 770
                # shrinking transitions across the corpus; background calls never
                # emit a ``completed`` update). ``first_background_output`` is the
                # *first* partial snapshot, not the final output, so it must stay
                # non-final: later, longer snapshots legitimately enrich it. Only
                # an explicit completion (or a TaskOutput restore) is final.
                first_background_output = (
                    bool(text)
                    and call_id in background_pending
                    and raw.get("type") != "BackgroundTaskStarted"
                )
                is_final = status == "completed" and call_id not in background_calls
                if is_final or not (call_id and call_id in results):
                    reply_ended = True
                put_result(
                    call_id,
                    text,
                    ts,
                    is_error,
                    first_background_output or is_final,
                    # Only a completion that actually carries output finalizes
                    # the result. Grok also emits empty ``completed`` envelopes
                    # (e.g. Monitor calls) whose real output arrives afterwards
                    # as ``in_progress``; those must stay enrichable.
                    is_final and bool(text) and not placeholder,
                    placeholder=placeholder,
                )
                if first_background_output:
                    background_pending.discard(call_id)
            if raw.get("type") == "TaskOutput":
                result = raw.get("Result")
                items = result if isinstance(result, list) else [result]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    original_id = background.get(str(item.get("task_id", "")))
                    if original_id:
                        task_text, failed = _grok_output(item)
                        if task_text:
                            # A poll restores authoritative output but is not
                            # a terminal state: later, longer in_progress
                            # snapshots for the original call may still enrich
                            # it, so do not finalize here.
                            put_result(original_id, task_text, ts, failed, True)
    return normalized


# ---------------------------------------------------------------------------
# Letta trajectory-v1 ingest
# ---------------------------------------------------------------------------


def normalize_letta(
    records: list[dict],
    *,
    session_id: str | None = None,
    trajectory_path: str = "<letta-ingest>",
) -> SessionTranscript:
    """Parse a Letta trajectory-v1 record list into a SessionTranscript.

    This is the reverse of :func:`.letta.session_transcript_to_letta`.  A
    Letta trajectory is a flat list of dicts; the first record has
    ``role == "meta"`` and carries session metadata.  Supported message records
    map to :class:`NormalizedMessage` instances, one per tool call when present.

    Parameters
    ----------
    records:
        Letta trajectory-v1 records, e.g. the output of
        ``session_transcript_to_letta()`` or a record list from
        Letta's ``normalizeTranscript()``.
    session_id:
        Opaque session identifier.  Defaults to ``"letta-ingest"`` when
        ``None``.
    trajectory_path:
        Source path to embed in the transcript (informational only).

    Returns
    -------
    SessionTranscript
        Normalized transcript.  ``harness`` is set from the ``meta`` record's
        ``source`` field (``"unknown"`` when absent).  ``model`` and ``project``
        come from metadata; session bounds use the earliest/latest valid timestamp
        across all records.  ``usage`` is always ``None`` because
        the Letta format omits token metrics by design.

    Notes
    -----
    Tool-call records: each call in a Letta ``assistant`` record's ``tool_calls``
    becomes a separate message, preserving call order and result-link IDs.  Any
    text content on that record is emitted once as its own assistant message
    before the calls, so it is not repeated per call.
    ``args`` is a JSON-encoded string in the Letta format; it is
    decoded to a dict here.  Malformed JSON is replaced with ``{"_raw": args}``.

    ``observation`` records (environment feedback) are skipped: they have no
    ``NormalizedMessage`` equivalent, and mapping them onto ``user`` would
    misreport environment output as human input.  Their timestamps still count
    toward ``started_at``/``last_activity``.  Records with an unrecognized role
    are skipped for the same reason, as are empty records (``user``/``system``/
    ``reasoning`` without content, and ``tool`` without content or a
    ``tool_call_id``).
    """
    meta = next((r for r in records if r.get("role") == "meta"), {})
    harness: str = meta.get("source") or "unknown"
    project: str | None = meta.get("cwd") or None
    model: str | None = meta.get("model") or None

    messages: list[NormalizedMessage] = []
    timestamps: list[datetime] = []

    for rec in records:
        role = rec.get("role")
        parsed_ts = _parse_timestamp(rec.get("timestamp") or "")
        ts = _ts_str(parsed_ts)
        if parsed_ts is not None:
            timestamps.append(parsed_ts)

        if role == "meta":
            continue

        if role == "reasoning":
            content = rec.get("content") or ""
            if content:
                messages.append(
                    NormalizedMessage(
                        role="assistant",
                        content=content,
                        is_reasoning=True,
                        timestamp=ts,
                    )
                )

        elif role == "assistant":
            tool_calls = rec.get("tool_calls") or []
            if tool_calls:
                # Emit the text turn once, before the calls (matching
                # ``_normalize_cc``); repeating it on every call message would
                # duplicate the same text per tool call.
                content = rec.get("content") or ""
                if content:
                    messages.append(
                        NormalizedMessage(role="assistant", content=content, timestamp=ts)
                    )
                for tc in tool_calls:
                    raw_args = tc.get("args")
                    if isinstance(raw_args, str):
                        try:
                            tool_input: dict = json.loads(raw_args)
                            if not isinstance(tool_input, dict):
                                tool_input = {"_raw": raw_args}
                        except (json.JSONDecodeError, ValueError):
                            tool_input = {"_raw": raw_args}
                    elif isinstance(raw_args, dict):
                        tool_input = raw_args
                    else:
                        tool_input = {}
                    messages.append(
                        NormalizedMessage(
                            role="assistant",
                            content="",
                            tool_name=tc.get("name") or "",
                            tool_input=tool_input,
                            tool_call_id=tc.get("id") or None,
                            timestamp=ts,
                        )
                    )
            else:
                content = rec.get("content") or ""
                if content:
                    messages.append(
                        NormalizedMessage(role="assistant", content=content, timestamp=ts)
                    )

        elif role == "tool":
            content = rec.get("content") or ""
            tool_call_id = rec.get("tool_call_id") or None
            # An empty tool record carries neither a result nor a link; emitting
            # it would show up downstream as a blank activity entry.
            if content or tool_call_id:
                ok = rec.get("ok")
                messages.append(
                    NormalizedMessage(
                        role="tool_result",
                        content=content,
                        tool_result=content,
                        tool_call_id=tool_call_id,
                        is_error=(not ok) if ok is not None else False,
                        timestamp=ts,
                    )
                )

        elif role in ("user", "system"):
            content = rec.get("content") or ""
            if content:
                messages.append(NormalizedMessage(role=role, content=content, timestamp=ts))

    return SessionTranscript(
        schema_version=TRANSCRIPT_SCHEMA_VERSION,
        session_id=session_id or "letta-ingest",
        harness=harness,
        trajectory_path=trajectory_path,
        project=project,
        model=model,
        started_at=_ts_str(min(timestamps)) if timestamps else None,
        last_activity=_ts_str(max(timestamps)) if timestamps else None,
        capabilities=["view_transcript"] if messages else [],
        messages=messages,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def read_transcript(
    path: Path,
    *,
    include_reasoning: bool = False,
    data: bytes | None = None,
    mtime_ns: int | None = None,
    owner: str | None = None,
) -> SessionTranscript:
    """Read a trajectory file and return a normalized SessionTranscript.

    Auto-detects the harness format (gptme, claude-code, codex, copilot, grok, pi, agy,
    cursor).
    The ``messages`` list is in chronological order as they appear in the
    source file — no resorting is applied.

    Parameters
    ----------
    path:
        Path to a harness JSONL file (conversation.jsonl, session UUID.jsonl,
        codex rollout.jsonl, or copilot events.jsonl), a Cursor ``.json``
        conversation file, or a gptme session
        directory containing ``conversation.jsonl``.
    data, mtime_ns:
        Content and modification time of a transcript that is no longer on disk
        (a sealed bundle member). *path* then only names it, so every field
        derived from the path stays what it was.
    include_reasoning:
        Include available thinking text for gptme, Claude Code and Pi, or
        summary text for Codex. Existing agy and Grok events are unchanged.
    owner:
        When set for Claude Code transcripts, drop rows whose ``sessionId``
        differs from ``owner`` (e.g. rows copied from an earlier session into a
        resumed transcript) and ignore incomplete trailing rows belonging to
        another session.

    Returns
    -------
    SessionTranscript
        Normalized transcript with schema_version=1.
    """
    source = read_transcript_source(path, data, owner=owner)
    path, fmt, msgs, harness = source.path, source.format, source.rows, source.harness

    # Normalize messages
    if fmt == "claude_code":
        norm_msgs = _normalize_cc(msgs, include_reasoning=include_reasoning)
    elif fmt == "pi":
        from .pi_transcript import normalize_pi_active

        norm_msgs = normalize_pi_active(source.active_rows, include_reasoning=include_reasoning)
    elif fmt == "codex":
        norm_msgs = _normalize_codex(msgs, include_reasoning=include_reasoning)
    elif fmt == "copilot":
        norm_msgs = _normalize_copilot(msgs)
    elif fmt == "grok":
        norm_msgs = _normalize_grok(msgs)
    elif fmt == "agy":
        from .agy_transcript import normalize_agy

        norm_msgs = normalize_agy(msgs)
    elif fmt == "cursor":
        norm_msgs = normalize_cursor(msgs)
    else:
        norm_msgs = _normalize_gptme(msgs, include_reasoning=include_reasoning)

    # Extract timestamps for started_at / last_activity
    timestamps: list[datetime] = []
    for nm in norm_msgs:
        if nm.timestamp:
            ts = _parse_timestamp(nm.timestamp)
            if ts is not None:
                timestamps.append(ts)

    started_at = _ts_str(min(timestamps)) if timestamps else None
    last_activity = _ts_str(max(timestamps)) if timestamps else None
    # Captured Grok stream-json normally has no event timestamps. Expose the
    # file's last write separately so indexed recency queries can still find
    # it, without presenting it as a measured first/last-message time.
    file_modified_at = None
    if fmt in ("grok", "cursor") and not timestamps:
        modified = mtime_ns / 1e9 if mtime_ns is not None else path.stat().st_mtime
        file_modified_at = _ts_str(datetime.fromtimestamp(modified, timezone.utc))

    # Extract session metadata from path
    session_name = extract_session_name(harness, path)
    project = extract_project(harness, path)

    pi_usage: dict[str, object] | None = None
    pi_active_records: list[dict] | None = None
    provider: str | None = None
    stop_reason: str | None = None
    cost: float | None = None
    if fmt == "pi":
        pi_active_records = source.active_rows
        header = pi_active_records[0]
        project = str(header.get("cwd")) if header.get("cwd") else None
        for entry in pi_active_records:
            if entry.get("type") == "session_info" and isinstance(entry.get("name"), str):
                session_name = entry["name"]
        pi_usage = extract_usage_pi(msgs)
        raw_provider = pi_usage.get("provider")
        provider = str(raw_provider) if raw_provider else None
        raw_stop_reason = pi_usage.get("stop_reason")
        stop_reason = str(raw_stop_reason) if raw_stop_reason else None
        raw_cost = pi_usage.get("cost")
        cost = float(raw_cost) if isinstance(raw_cost, (int, float)) else None

    if pi_usage is not None:
        raw_model = pi_usage.get("model")
        model = str(raw_model) if raw_model else None
    else:
        model = _extract_model(fmt, msgs, path)

    # Session ID: use path stem (UUID for CC, session dir name for gptme, etc.)
    # For gptme directories, path.stem will be "conversation" after conversion,
    # so use the parent directory name instead.
    if fmt == "pi":
        assert pi_active_records is not None
        session_id = str(pi_active_records[0]["id"])
    elif fmt == "agy":
        session_id = agy_session_id(msgs, path)
    elif fmt == "cursor":
        session_id = cursor_session_id(msgs, path)
    elif path.suffix == ".jsonl" and fmt == "gptme":
        session_id = path.parent.name
    else:
        session_id = path.stem if path.suffix == ".jsonl" else path.name

    capabilities: list[str] = []
    if norm_msgs:
        capabilities.append("view_transcript")

    parent_session_id, parent_reason = parent_session(fmt, msgs, path)

    return SessionTranscript(
        schema_version=TRANSCRIPT_SCHEMA_VERSION,
        session_id=session_id,
        harness=harness,
        parent_session_id=parent_session_id,
        parent_reason=parent_reason,
        session_name=session_name,
        project=project,
        model=model,
        started_at=started_at,
        last_activity=last_activity,
        file_modified_at=file_modified_at,
        provider=provider,
        stop_reason=stop_reason,
        usage=pi_usage,
        cost=cost,
        trajectory_path=str(path.resolve()),
        capabilities=capabilities,
        messages=norm_msgs,
        session_end=parse_session_end_block(msgs) if fmt == "gptme" else None,
        incomplete_trailing_row=source.incomplete_trailing_row,
        **(cc_session_metadata(msgs) if fmt == "claude_code" else {}),
        **(cursor_title(msgs) if fmt == "cursor" else {}),
    )


# ---------------------------------------------------------------------------
# Subagent & teammate tree resolution (implemented in session_tree.py)
# ---------------------------------------------------------------------------
from .session_tree import (  # noqa: E402, F401
    SessionTree,
    SubagentNode,
    _codex_rollout_linkage,
    _codex_subagent_tree_entries,
    _find_subagents_dir,
    _native_subagents,
    claude_teammate_metadata,
    codex_subagent_rollouts,
    read_session_tree,
    read_subagent_metadata,
    subagent_record_files,
    subagent_record_metadata,
)

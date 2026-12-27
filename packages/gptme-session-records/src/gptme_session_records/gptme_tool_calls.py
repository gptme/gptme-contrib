"""Tool calls in gptme ``conversation.jsonl`` assistant messages.

gptme writes calls in one of two formats: ``@tool(call_id): {...}`` lines
(tool format) or fenced blocks named after the tool (markdown format). Both
parsers return ``(tool, call_id, args_str)`` tuples with JSON ``args_str``.
"""

from __future__ import annotations

import json
import re

from gptme_sessions.gptme_fences import BODY, CLOSE, OPEN, OUT, fence_roles

# gptme markdown tool format: a fenced block whose info string names the tool,
# e.g. ```shell or ```save path/to/file. Only tools gptme runs from a block.
_GPTME_MARKDOWN_TOOLS = frozenset(
    {"shell", "ipython", "save", "append", "patch", "gh", "tmux", "read", "complete"}
)
_CALL_LINE_RE = re.compile(r"@(\w+)\(([^)]+)\):\s*(.*)")


def _fenced(lines: list[str]) -> list[bool]:
    """Whether each line is a fence or inside a fenced block (``fence_roles``)."""
    return [role != OUT for role, _ in fence_roles(lines)]


def has_tool_format_call(content: str) -> bool:
    """Whether ``content`` has an ``@tool(call_id):`` line outside fenced blocks.

    The same text inside a block (a saved README, a quoted example) is file
    content, not a call.
    """
    lines = content.split("\n")
    return any(
        not fenced and _CALL_LINE_RE.match(line) for line, fenced in zip(lines, _fenced(lines))
    )


def tool_format_calls(content: str) -> list[tuple[str, str, str]]:
    """``(tool, call_id, args_str)`` for each ``@tool(call_id): {...}`` call.

    A call starts at an ``@tool(call_id):`` line outside fenced blocks and its
    args run to the next call.
    """
    calls: list[tuple[str, str, list[str]]] = []
    lines = content.split("\n")
    for line, fenced in zip(lines, _fenced(lines)):
        m = None if fenced else _CALL_LINE_RE.match(line)
        if m:
            calls.append((m.group(1), m.group(2), [m.group(3)]))
        elif calls:
            calls[-1][2].append(line)
    return [(tool, call_id, "\n".join(args)) for tool, call_id, args in calls]


def markdown_format_calls(
    content: str, id_prefix: str, *, require_alignment: bool = False
) -> list[tuple[str, str, str]]:
    """``(tool, call_id, args_str)`` for each closed top-level tool block.

    Markdown-format calls carry no call id, so a synthetic one is used. Nested
    fences (a ```shell block inside a saved markdown file) are not calls; see
    ``fence_roles`` for how block boundaries are found.

    ``require_alignment`` returns no calls if any closed top-level block has
    an unrecognised tool name. Such blocks may execute through gptme aliases
    (e.g. python -> ipython) or plugins, shifting result indices even if
    execution stops before the last call. Do not infer alignment from results.
    """
    calls: list[tuple[str, str, str]] = []
    aligned = True
    tool = arg = ""
    body: list[str] = []
    lines = content.split("\n")
    for line, (role, info) in zip(lines, fence_roles(lines)):
        if role == OPEN:
            name, _, arg = info.partition(" ")
            tool = name if name in _GPTME_MARKDOWN_TOOLS else ""
            arg = arg.strip()
            body = []
        elif role == BODY:
            body.append(line)
        elif role == CLOSE:
            if tool:
                text = "\n".join(body)
                if tool in ("shell", "gh", "tmux"):
                    args: dict[str, str] = {"command": text}
                elif tool == "ipython":
                    args = {"code": text}
                elif arg:
                    args = {"path": arg}
                else:
                    args = {}
                calls.append((tool, f"{id_prefix}-{len(calls)}", json.dumps(args)))
            else:
                aligned = False
    return calls if aligned or not require_alignment else []


def result_call_index(msg: dict) -> int | None:
    """Index of the call a gptme tool result belongs to.

    gptme stamps a tool's own output with ``metadata["tool_call"]``, the call's
    position among the tool calls of its assistant message. Hook messages are
    not stamped.
    """
    meta = msg.get("metadata")
    index = meta.get("tool_call") if isinstance(meta, dict) else None
    if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
        return index
    return None

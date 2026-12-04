"""Tool calls in gptme ``conversation.jsonl`` assistant messages.

gptme writes calls in one of two formats: ``@tool(call_id): {...}`` lines
(tool format) or fenced blocks named after the tool (markdown format). Both
parsers return ``(tool, call_id, args_str)`` tuples with JSON ``args_str``.
"""

from __future__ import annotations

import json
import re

# gptme markdown tool format: a fenced block whose info string names the tool,
# e.g. ```shell or ```save path/to/file. Only tools gptme runs from a block.
_GPTME_MARKDOWN_TOOLS = frozenset(
    {"shell", "ipython", "save", "append", "patch", "gh", "tmux", "read", "complete"}
)
_FENCE_RE = re.compile(r"^\s*(`{3,})(.*)$")
_CALL_LINE_RE = re.compile(r"@(\w+)\(([^)]+)\):\s*(.*)")
# Block languages with no fence syntax of their own: a bare fence always closes
# them. Mirrors gptme.codeblock._EXEC_LANGS.
_EXEC_LANGS = frozenset(
    {"shell", "sh", "bash", "zsh", "fish", "ksh", "nu", "ps1", "powershell", "ipython"}
)
# How far gptme looks for the closer of a nested bare-fenced block, and for
# content after that closer (gptme.codeblock._extract_codeblocks).
_NESTED_CLOSER_LOOKAHEAD = 20
_AFTER_CLOSER_LOOKAHEAD = 4

# Per-line roles from ``_fence_roles``.
_OUT, _OPEN, _BODY, _CLOSE = "out", "open", "body", "close"


def _opens_nested_bare_block(lines: list[str], i: int) -> bool:
    """Whether the bare fence at ``lines[i]`` (depth 1) opens a nested block.

    gptme's rule: it does when the next line has content and the following
    lines hold another bare fence (before any tagged fence) that content
    follows, i.e. the shape opener / body / closer / more of the outer block.
    """
    nxt = lines[i + 1] if i + 1 < len(lines) else ""
    if not nxt.strip() or _FENCE_RE.match(nxt):
        return False
    for j in range(i + 1, min(i + _NESTED_CLOSER_LOOKAHEAD, len(lines))):
        m = _FENCE_RE.match(lines[j])
        if m is None:
            continue
        if m.group(2).strip():
            return False
        after = lines[j + 1 : j + 1 + _AFTER_CLOSER_LOOKAHEAD]
        return any(line.strip() for line in after)
    return False


def _fence_roles(lines: list[str]) -> list[tuple[str, str]]:
    """``(role, info)`` per line for gptme's top-level fenced blocks.

    ``role`` is ``open``/``close`` for a top-level block's fences, ``body``
    for lines inside it (nested fences included) and ``out`` otherwise;
    ``info`` is the open block's info string. Nested blocks follow gptme:
    a tagged fence opens one; a bare fence closes the innermost one, except
    that at the top level it opens one when ``_opens_nested_bare_block``
    says so (never in shell/ipython blocks), and only a bare fence at least
    as long as the opener closes the block. Shared by the tool-format and
    markdown-format parsers so both agree on block boundaries.
    """
    roles: list[tuple[str, str]] = []
    depth = fence_len = 0
    info = ""
    for i, line in enumerate(lines):
        m = _FENCE_RE.match(line)
        if depth == 0:
            if m is None:
                roles.append((_OUT, ""))
            else:
                depth, fence_len, info = 1, len(m.group(1)), m.group(2).strip()
                roles.append((_OPEN, info))
            continue
        if m is None:
            roles.append((_BODY, info))
        elif m.group(2).strip():
            depth += 1
            roles.append((_BODY, info))
        elif depth > 1:
            depth -= 1
            roles.append((_BODY, info))
        elif len(m.group(1)) < fence_len:
            roles.append((_BODY, info))
        elif info.split(" ")[0] not in _EXEC_LANGS and _opens_nested_bare_block(lines, i):
            depth += 1
            roles.append((_BODY, info))
        else:
            depth = 0
            roles.append((_CLOSE, info))
    return roles


def _fenced(lines: list[str]) -> list[bool]:
    """Whether each line is a fence or inside a fenced block (``_fence_roles``)."""
    return [role != _OUT for role, _ in _fence_roles(lines)]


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
    ``_fence_roles`` for how block boundaries are found.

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
    for line, (role, info) in zip(lines, _fence_roles(lines)):
        if role == _OPEN:
            name, _, arg = info.partition(" ")
            tool = name if name in _GPTME_MARKDOWN_TOOLS else ""
            arg = arg.strip()
            body = []
        elif role == _BODY:
            body.append(line)
        elif role == _CLOSE:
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

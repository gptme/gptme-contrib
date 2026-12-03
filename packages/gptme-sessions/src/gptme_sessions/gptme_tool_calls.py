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
_FENCE_RE = re.compile(r"^\s*`{3,}(.*)$")
TOOL_CALL_LINE_RE = re.compile(r"(?m)^@\w+\([^)]+\):")


def tool_format_calls(content: str) -> list[tuple[str, str, str]]:
    """``(tool, call_id, args_str)`` for each ``@tool(call_id): {...}`` call."""
    calls = []
    for block in re.split(r"(?=\n@\w+\()", "\n" + content):
        m = re.match(r"\n@(\w+)\(([^)]+)\):\s*(.*)", block, re.DOTALL)
        if m:
            calls.append((m.group(1), m.group(2), m.group(3)))
    return calls


def markdown_format_calls(content: str, id_prefix: str) -> list[tuple[str, str, str]]:
    """``(tool, call_id, args_str)`` for each closed top-level tool block.

    Markdown-format calls carry no call id, so a synthetic one is used. Nested
    fences (a ```shell block inside a saved markdown file) are not calls: a
    fence with an info string opens a level, a bare fence closes one.
    """
    calls: list[tuple[str, str, str]] = []
    depth = 0
    tool = arg = ""
    body: list[str] = []
    for line in content.split("\n"):
        m = _FENCE_RE.match(line)
        if m is None:
            if depth:
                body.append(line)
            continue
        info = m.group(1).strip()
        if depth == 0:
            name, _, arg = info.partition(" ")
            tool = name if name in _GPTME_MARKDOWN_TOOLS else ""
            arg = arg.strip()
            body = []
            depth = 1
        elif info:
            depth += 1
            body.append(line)
        else:
            depth -= 1
            if depth:
                body.append(line)
            elif tool:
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
    return calls

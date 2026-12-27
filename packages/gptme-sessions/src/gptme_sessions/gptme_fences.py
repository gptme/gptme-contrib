"""Where gptme's fenced blocks begin and end in an assistant message."""

from __future__ import annotations

import re

_FENCE_RE = re.compile(r"^\s*(`{3,})(.*)$")
# Block languages with no fence syntax of their own: a bare fence always closes
# them. Mirrors gptme.codeblock._EXEC_LANGS.
_EXEC_LANGS = frozenset(
    {"shell", "sh", "bash", "zsh", "fish", "ksh", "nu", "ps1", "powershell", "ipython"}
)
# How far gptme looks for the closer of a nested bare-fenced block, and for
# content after that closer (gptme.codeblock._extract_codeblocks).
_NESTED_CLOSER_LOOKAHEAD = 20
_AFTER_CLOSER_LOOKAHEAD = 4

# A closer that runs straight into the next opener: the opener part, after the
# closer's own backticks (gptme.codeblock._JOINED_FENCE).
_JOINED_OPENER_RE = re.compile(r"^(`{3,})([^\s`].*)$")

# Per-line roles from ``fence_roles``. ``JOIN`` closes one block and opens the next.
OUT, OPEN, BODY, CLOSE, JOIN = "out", "open", "body", "close", "join"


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


def fence_roles(lines: list[str]) -> list[tuple[str, str]]:
    """``(role, info)`` per line for gptme's top-level fenced blocks.

    ``role`` is ``open``/``close`` for a top-level block's fences, ``body``
    for lines inside it (nested fences included) and ``out`` otherwise;
    ``info`` is the open block's info string. ``join`` is a closer and the next
    block's opener on one line (six backticks, then ``shell``), with the new
    block's ``info``. Nested blocks follow gptme:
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
                roles.append((OUT, ""))
            else:
                depth, fence_len, info = 1, len(m.group(1)), m.group(2).strip()
                roles.append((OPEN, info))
            continue
        joined = None
        if depth == 1 and line.startswith("`" * fence_len):
            joined = _JOINED_OPENER_RE.match(line[fence_len:])
        if m is None:
            roles.append((BODY, info))
        elif joined:
            fence_len, info = len(joined.group(1)), joined.group(2).strip()
            roles.append((JOIN, info))
        elif m.group(2).strip():
            depth += 1
            roles.append((BODY, info))
        elif depth > 1:
            depth -= 1
            roles.append((BODY, info))
        elif len(m.group(1)) < fence_len:
            roles.append((BODY, info))
        elif info.split(" ")[0].lower() not in _EXEC_LANGS and _opens_nested_bare_block(lines, i):
            depth += 1
            roles.append((BODY, info))
        else:
            depth = 0
            roles.append((CLOSE, info))
    return roles

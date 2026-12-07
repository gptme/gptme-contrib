#!/usr/bin/env python3
"""Deny gh calls whose double-quoted body/comment text bash would rewrite.

Inside a double-quoted ``--body``/``--comment``/``--title`` argument, bash runs
every backtick span as command substitution and expands ``$1``-style
positionals. The comment is posted with those spans silently blanked, and the
span text is executed as a command. Example (gptme/gptme#4264, 2026-10-14):
``--comment "Fixed by #4265 (merged `a8a9feeac`)"`` published
``Fixed by #4265 (merged )``. A 14-day trajectory scan found about a dozen such
public comments despite an advisory lesson.

The damage happens inside the same tool call, so a warning is too late: deny,
and point at the safe forms (single quotes, a quoted heredoc, ``--body-file``).
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Mapping

_GH_RE = re.compile(
    r"\bgh\s+(?:(?:-R\s*|--repo(?:\s+|=))"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s;|&]+)\s+)*"
    r"(?:issue|pr|release|api|discussion)\b"
)
# Text-carrying flags followed by an opening double quote.
_FLAG_RE = re.compile(
    r"(?:--(?:body|comment|title|notes)|(?<=\s)-[btn]|(?<=\s)-[fF]\s+(?:body|title|message)=)"
    r"(?:\s+|=)?\""
)
_POSITIONAL_ONLY_RE = re.compile(r"\$(?:\d|\{\d+\})")

_REASON = (
    "Blocked: this gh call has {what} inside a double-quoted body/comment/title. "
    "Bash would run `...` spans as commands (posting them blank) or expand $N "
    "to empty before gh sees the text: {snippet!r}.\n"
    "Use one of: single quotes; --body-file with a file written via a QUOTED "
    "heredoc (cat > f <<'EOF'); or --body \"$(cat <<'EOF' ... EOF)\"; or escape "
    "each backtick as \\`.\n"
    "Pass prose through --body-file or a quoted heredoc."
)


def _unquoted_positions(command: str) -> set[int]:
    """Positions outside shell quotes, for recognizing real flag starts."""
    positions: set[int] = set()
    quote: str | None = None
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        else:
            positions.add(i)
        i += 1
    return positions


def _skip_substitution(command: str, start: int) -> int:
    """Skip a deliberate $(...) argument fragment, including quoted heredocs."""
    depth, i = 1, start + 2
    quote: str | None = None
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif command.startswith("<<", i):
            heredoc = re.match(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n", command[i:])
            if heredoc:
                end = re.search(
                    rf"(?m)^\s*{re.escape(heredoc[2])}\s*$",
                    command[i + heredoc.end() :],
                )
                if end:
                    i += heredoc.end() + end.end()
                    continue
        elif char in "'\"`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(command)


def find_unsafe_span(command: str) -> tuple[str, str] | None:
    """Return (kind, snippet) for the first unsafe double-quoted gh text arg."""
    if not _GH_RE.search(command):
        return None
    unquoted = _unquoted_positions(command)
    for match in _FLAG_RE.finditer(command):
        if match.start() not in unquoted:
            continue
        start = match.end()
        i = start
        quote: str | None = '"'
        while i < len(command):
            char = command[i]
            if char == "\\" and quote != "'":
                i += 2
                continue
            if quote == "'":
                if char == "'":
                    quote = None
                i += 1
                continue
            if char == quote:
                quote = None
                i += 1
                continue
            if quote is None:
                if char.isspace() or char in ";|&<>()":
                    break  # Only an unquoted word boundary ends the argument.
                if char in "'\"":
                    quote = char
                    i += 1
                    continue
            if command.startswith("$(", i):
                i = _skip_substitution(command, i)
                continue
            snippet = command[max(start, i - 30) : i + 30]
            if char == "`":
                return "a backtick", snippet
            if char == "$":
                positional = _POSITIONAL_ONLY_RE.match(command, i)
                if positional:
                    end = positional.end()
                    whole_arg = (
                        i == start
                        and command.startswith('"', end)
                        and (
                            end + 1 == len(command)
                            or command[end + 1].isspace()
                            or command[end + 1] in ";|&<>()"
                        )
                    )
                    if not whole_arg:  # "$3" forwarding a function arg is fine
                        return "a $N positional", snippet
            i += 1
    return None


def check(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command", "")
    if not isinstance(command, str):
        return None
    found = find_unsafe_span(command)
    if found is None:
        return None
    what, snippet = found
    reason = _REASON.format(what=what, snippet=snippet)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        result = check(payload) if isinstance(payload, dict) else None
        if result is not None:
            json.dump(result, sys.stdout)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

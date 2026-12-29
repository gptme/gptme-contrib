"""Bounded data-reader recognition for transcript write-signal extraction."""

import re
from collections.abc import Collection


def is_syntax_only_shell(words: list[str], shells: Collection[str]) -> bool:
    """Recognize noexec options before the script operand, never its arguments."""
    if not words or words[0].rsplit("/", 1)[-1] not in shells:
        return False
    i = 1
    while i < len(words):
        opt = words[i]
        if opt == "--" or not opt.startswith(("-", "+")):
            break
        if opt in ("-o", "+o", "-O", "+O"):
            if opt == "-o" and words[i + 1 : i + 2] == ["noexec"]:
                return True
            i += 2
            continue
        if opt.startswith("-") and not opt.startswith("--") and "n" in opt[1:]:
            return True
        i += 1
    return False


def head_preserves_body(words: list[str], body: str | None) -> bool:
    """Whether head forwards an entire literal heredoc body on stdin.

    ``body`` excludes the newline preceding the heredoc terminator. Do not
    propagate unknown/truncated content or invocations with file operands.
    """
    if body is None or not words or words[0].rsplit("/", 1)[-1] != "head":
        return False
    unit, count = "n", 10
    if words[1:]:
        match = re.fullmatch(r"-(n|c)\s*(\d+)", " ".join(words[1:]))
        if match is None:
            return False
        unit, number = match.groups()
        count = int(number)
    size = len(body.splitlines()) if unit == "n" else len((body + "\n").encode())
    return count > 0 and count >= size

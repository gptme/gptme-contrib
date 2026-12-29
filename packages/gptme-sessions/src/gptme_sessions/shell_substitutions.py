"""Locate shell substitutions without interpreting their output.

``shell_parse`` re-exports these scanners for existing callers.
"""

from __future__ import annotations


def _subst_end(cmd: str, i: int) -> int:
    """Index just past the substitution starting at ``cmd[i]``.

    ``cmd[i]`` is ``$``/``<``/``>`` followed by ``(``, or a backtick.
    Quotes inside the body are honoured when matching the closing paren.
    """
    n = len(cmd)
    if cmd[i] == "`":
        end = cmd.find("`", i + 1)
        return n if end < 0 else end + 1
    j, depth, inner = i + 2, 1, None
    while j < n:
        d = cmd[j]
        if d == "\\" and inner != "'":
            j += 2
            continue
        if inner:
            if d == inner:
                inner = None
        elif d in "'\"":
            inner = d
        elif d == "(":
            depth += 1
        elif d == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _command_substitution_positions(cmd: str, *, heredoc: bool = False) -> list[tuple[int, str]]:
    """Bodies of ``$(...)``, backtick and ``<(...)``/``>(...)`` substitutions
    that bash would execute.

    Substitutions run unquoted and inside double quotes
    (``x="$(gh api ... -f body=x)"``) but not inside single quotes or shell
    comments, so ``printf '$(gh api ... -f x)'`` yields nothing. Process
    substitution only happens unquoted. Only
    outermost bodies are returned; callers recurse for nested ones.
    In an unquoted heredoc, quotes and comment markers are literal and only
    command substitutions (not process substitutions) expand.
    """
    bodies: list[tuple[int, str]] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if heredoc:
            if c == "`" or cmd.startswith("$(", i):
                end = _subst_end(cmd, i)
                offset, closing = (1, "`") if c == "`" else (2, ")")
                body_end = end - 1 if cmd[end - 1 : end] == closing else end
                bodies.append((i, cmd[i + offset : body_end]))
                i = end
                continue
            i += 1
            continue
        if quote == "'":
            if c == "'":
                quote = None
        elif (c == "$" or (c in "<>" and quote is None)) and cmd[i + 1 : i + 2] == "(":
            end = _subst_end(cmd, i)
            body_end = end - 1 if cmd[end - 1 : end] == ")" else end
            bodies.append((i, cmd[i + 2 : body_end]))
            i = end
            continue
        elif c == "`":
            end = _subst_end(cmd, i)
            body_end = end - 1 if cmd[end - 1 : end] == "`" else end
            bodies.append((i, cmd[i + 1 : body_end]))
            i = end
            continue
        elif quote == '"':
            if c == '"':
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n(;|&"):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        i += 1
    return bodies

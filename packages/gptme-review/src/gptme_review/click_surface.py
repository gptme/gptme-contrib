"""Tell a new Click command or option apart from an edited decorator line.

The gptme/gptme self-merge gate asks a person about new CLI surface. Changing
`@click.command("stats")` to `@click.command("stats", cls=X)` adds none
(gptme/gptme#7093).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

_KINDS = {"@click.command(": "command", "@click.option(": "option"}
_DEF_RE = re.compile(r"\s*(?:async\s+)?def\s+(\w+)")


@dataclass(frozen=True)
class _Decorator:
    kind: str
    names: frozenset[str]  # empty when they can't be read
    hidden: str  # source of `hidden=`, "" when absent


def _kind(line: str) -> str | None:
    return next((kind for text, kind in _KINDS.items() if text in line), None)


def _parse(kind: str, lines: list[str]) -> _Decorator:
    """Read the decorator that starts at `lines[0]`, one side of a hunk."""
    unreadable = _Decorator(kind, frozenset(), "")
    source = lines[0][lines[0].index("@click.") + 1 :]
    end = 1
    while True:
        try:
            call = ast.parse(source, mode="eval").body
            break
        except (SyntaxError, ValueError):
            if end == len(lines):
                return unreadable
            source += "\n" + lines[end]
            end += 1
    if not isinstance(call, ast.Call):
        return unreadable
    keywords = {kw.arg: kw.value for kw in call.keywords}
    args = list(call.args)
    if kind == "command":
        args = args[:1] or [keywords[key] for key in ("name",) if key in keywords]
    names = {
        arg.value
        for arg in args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    }
    if None in keywords or len(names) != len(args):
        return unreadable
    if kind == "command" and not args:
        # Click takes the name from the function.
        found = next((m for m in map(_DEF_RE.match, lines[end:]) if m), None)
        names = {f"def {found[1]}"} if found else set()
    hidden = keywords.get("hidden")
    return _Decorator(kind, frozenset(names), ast.dump(hidden) if hidden else "")


def _hunk_adds_surface(lines: list[str]) -> bool:
    lines = [line for line in lines if not line.startswith("\\")]
    removed: list[_Decorator] = []
    added: list[_Decorator] = []
    for i, line in enumerate([*lines, " "]):
        sign = line[:1]
        if sign not in ("+", "-"):
            # End of a run of changed lines: an edit replaces a decorator here.
            for new in added:
                old = next(
                    (
                        old
                        for old in removed
                        if new.names
                        and (new.kind, new.hidden) == (old.kind, old.hidden)
                        and new.names <= old.names
                    ),
                    None,
                )
                if old is None:
                    return True
                removed.remove(old)
            removed, added = [], []
            continue
        kind = _kind(line)
        if kind is None:
            continue
        if sign == "-" and not line[1:].lstrip().startswith("@click."):
            continue  # commented out: bringing it back adds surface
        other = "-" if sign == "+" else "+"
        side = [text[1:] for text in lines[i:] if not text.startswith(other)]
        (added if sign == "+" else removed).append(_parse(kind, side))
    return False


def adds_click_surface(patch: str | None) -> bool:
    """True when a file's patch adds a `@click.command` or `@click.option`.

    An added decorator is an edit, not an addition, when the same run of changed
    lines removes one with the same names. A new name or alias, a decorator moved
    to another place, a changed `hidden=` and a name that can't be read all count
    as added.
    """
    hunks: list[list[str]] = [[]]
    for line in (patch or "").splitlines():
        if line.startswith("@@"):
            hunks.append([])
        elif not line.startswith(("+++", "---")):
            hunks[-1].append(line)
    return any(_hunk_adds_surface(hunk) for hunk in hunks)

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
# Keywords that can add an option, an alias or an environment variable, or show
# a hidden one, while the names stay the same.
_SURFACE_KEYWORDS = ("hidden", "params", "context_settings", "envvar", "aliases")
_DEF_RE = re.compile(r"\s*(?:async\s+)?def\s+(\w+)")


@dataclass(frozen=True)
class _Decorator:
    kind: str
    names: frozenset[str]  # empty when they can't be read
    surface: str  # source of its `_SURFACE_KEYWORDS`, "" when it has none
    command: str = ""  # function an option sits on, "" when out of the hunk
    function: str = ""  # def below the decorator, "" when out of the hunk


def _kind(line: str) -> str | None:
    return next((kind for text, kind in _KINDS.items() if text in line), None)


def _decorator_kind(line: str) -> str | None:
    """Kind when the line itself starts a click decorator, not a comment."""
    if not line[1:].lstrip().startswith("@click."):
        return None
    return _kind(line)


def _parse(kind: str, lines: list[str]) -> tuple[_Decorator, int]:
    """Read the decorator that starts at `lines[0]`, one side of a hunk.

    Also returns how many lines its call spans.
    """
    source = lines[0][lines[0].index("@click.") + 1 :]
    call: ast.expr | None = None
    end = 1
    while True:
        try:
            call = ast.parse(source, mode="eval").body
            break
        except (SyntaxError, ValueError):
            if end == len(lines):
                break
            source += "\n" + lines[end]
            end += 1
    if call is None:
        # The hunk ends inside the call. What it cuts off is unchanged.
        try:
            call = ast.parse(source + "\n)", mode="eval").body
        except (SyntaxError, ValueError):
            pass
    unreadable = _Decorator(kind, frozenset(), "")
    if not isinstance(call, ast.Call):
        return unreadable, end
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
        return unreadable, end
    found = next((m for m in map(_DEF_RE.match, lines[end:]) if m), None)
    function = found[1] if found else ""
    if kind == "command" and not args:
        # Click takes the name from the function.
        names = {f"def {function}"} if found else set()
    surface = [
        f"{key}={ast.dump(keywords[key])}"
        for key in _SURFACE_KEYWORDS
        if key in keywords
    ]
    return (
        _Decorator(
            kind,
            frozenset(names),
            " ".join(surface),
            function if kind == "option" else "",
            function,
        ),
        end,
    )


def _decorators(lines: list[str], other: str) -> dict[int, tuple[_Decorator, int]]:
    """Each decorator on one side of a hunk: start index -> (it, last index)."""
    indexes = [i for i, line in enumerate(lines) if not line.startswith(other)]
    side = [lines[i][1:] for i in indexes]
    found = {}
    for pos, start in enumerate(indexes):
        if kind := _decorator_kind(lines[start]):
            decorator, span = _parse(kind, side[pos:])
            found[start] = decorator, indexes[pos + span - 1]
    return found


def _renames_a_command(
    new: dict[int, tuple[_Decorator, int]], old: dict[int, tuple[_Decorator, int]]
) -> bool:
    """True when an unchanged decorator reads another command name below it.

    A nameless `@click.command()` takes its CLI name from the function.
    """
    command_functions = {
        d.function for d, _ in new.values() if d.kind == "command" and d.function
    }
    for start in new.keys() & old.keys():
        now, before = new[start][0], old[start][0]
        if now.kind == "command" and now.names != before.names:
            return True
        # Its command sits above the hunk and may be nameless.
        if now.command != before.command and now.command not in command_functions:
            return True
    return False


def _hunk_adds_surface(lines: list[str]) -> bool:
    lines = [line for line in lines if not line.startswith("\\")]
    sides = {"+": _decorators(lines, "-"), "-": _decorators(lines, "+")}
    if _renames_a_command(sides["+"], sides["-"]):
        return True
    removed: list[_Decorator] = []
    added: list[_Decorator] = []
    seen: set[int] = set()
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
                        and (new.kind, new.surface, new.command)
                        == (old.kind, old.surface, old.command)
                        and new.names <= old.names
                    ),
                    None,
                )
                if old is None:
                    return True
                removed.remove(old)
            removed, added = [], []
            continue
        if "@click." in line and i not in sides[sign]:
            # A commented-out decorator is no surface, and bringing one back is
            # new surface; neither has a call of its own.
            continue
        # A changed argument carries no `@click.`; it belongs to the innermost
        # decorator whose call spans it.
        start = max(
            (s for s, (_, last) in sides[sign].items() if s <= i <= last), default=None
        )
        if start is None or start in seen:
            continue  # outside any decorator, or one with several changed lines
        seen.add(start)
        # An unchanged first line starts the decorator on both sides.
        if start in sides["+"]:
            added.append(sides["+"][start][0])
        if start in sides["-"]:
            removed.append(sides["-"][start][0])
    return False


def adds_click_surface(patch: str | None) -> bool:
    """True when a file's patch adds a `@click.command` or `@click.option`.

    An added decorator is an edit, not an addition, when the same run of changed
    lines removes one with the same names. A new name or alias, a decorator moved
    to another place, a changed `_SURFACE_KEYWORDS` value and a name that can't be
    read all count as added.
    """
    hunks: list[list[str]] = [[]]
    for line in (patch or "").splitlines():
        if line.startswith("@@"):
            hunks.append([])
        elif not line.startswith(("+++", "---")):
            hunks[-1].append(line)
    return any(_hunk_adds_surface(hunk) for hunk in hunks)

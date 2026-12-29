"""Tell a new Click command or option apart from an edited decorator line.

The gptme/gptme self-merge gate asks a person about new CLI surface. Changing
the help text of `@click.command("stats")` adds none.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

_TRIPLE_RE = re.compile(r"\"{3}|'{3}")
_DECORATOR_RE = re.compile(r"\s*@click\.(?:command|option)\b")
# Keywords that can add an option, an alias or an environment variable, or show
# a hidden one, while the names stay the same. A class can add parameters.
_SURFACE_KEYWORDS = (
    "hidden",
    "params",
    "context_settings",
    "envvar",
    "aliases",
    "cls",
    "add_help_option",
)
# A call that runs longer is unreadable. Each line of it costs another parse.
_MAX_CALL_LINES = 60
_DEF_RE = re.compile(r"\s*(?:async\s+)?def\s+(\w+)")


@dataclass(frozen=True)
class _Decorator:
    kind: str  # "command", "option", or "" when the call can't be read
    names: frozenset[str]  # empty when they can't be read
    surface: str  # source of its `_SURFACE_KEYWORDS`, "" when it has none
    function: str = ""  # def below the decorator, "" when out of the hunk


def _parse(lines: list[str]) -> tuple[_Decorator, int]:
    """Read the decorator that starts at `lines[0]`, one side of a hunk.

    Also returns how many lines its call spans.
    """
    source = lines[0][lines[0].index("@click.") + 1 :]
    call: ast.expr | None = None
    end = 1
    unreadable = _Decorator("", frozenset(), "")
    while True:
        try:
            call = ast.parse(source, mode="eval").body
            break
        except (SyntaxError, ValueError):
            if end == len(lines):
                break
            if end == _MAX_CALL_LINES:
                return unreadable, len(lines)
            source += "\n" + lines[end]
            end += 1
    if call is None:
        # The hunk ends inside the call. What it cuts off is unchanged.
        try:
            call = ast.parse(source + "\n)", mode="eval").body
        except (SyntaxError, ValueError):
            pass
    if isinstance(call, ast.Attribute):
        call = ast.Call(call, [], [])  # a bare `@click.command`
    found = next((m for m in map(_DEF_RE.match, lines[end:]) if m), None)
    function = found[1] if found else ""
    unreadable = _Decorator("", frozenset(), "", function)
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
    ):
        return unreadable, end
    kind = call.func.attr
    keywords = {kw.arg: kw.value for kw in call.keywords}
    args = list(call.args)
    if kind == "command":
        # click.command(name=None, cls=None, **attrs)
        if len(args) > 1:
            keywords["cls"] = args[1]
        args = args[:1] or [keywords[key] for key in ("name",) if key in keywords]
    names = {
        arg.value
        for arg in args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    }
    if None in keywords or len(names) != len(args):
        return unreadable, end
    if kind == "command" and not args:
        # Click takes the name from the function.
        names = {f"def {function}"} if found else set()
    surface = [
        f"{key}={ast.dump(keywords[key])}"
        for key in _SURFACE_KEYWORDS
        if key in keywords
    ]
    return _Decorator(kind, frozenset(names), " ".join(surface), function), end


def _decorators(lines: list[str], other: str) -> dict[int, tuple[_Decorator, int]]:
    """Each decorator on one side of a hunk: start index -> (it, last index)."""
    indexes = [i for i, line in enumerate(lines) if not line.startswith(other)]
    side = [lines[i][1:] for i in indexes]
    found = {}
    for pos, start in enumerate(indexes):
        if _DECORATOR_RE.match(lines[start][1:]):
            decorator, span = _parse(side[pos:])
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
        # An option, or a decorator that can't be read: the command may be
        # nameless, and above the hunk.
        if (
            now.kind != "command"
            and now.function != before.function
            and now.function not in command_functions
        ):
            return True
    return False


def _moves_a_string_end(line: str) -> bool:
    """True for a changed line that opens or closes a triple-quoted string."""
    quotes = line.count('"""') + line.count("'''")
    return line[:1] in ("+", "-") and quotes % 2 == 1


def _quotes_are_unclear(line: str) -> bool:
    """True for a diff line where the count of triple quotes tells nothing.

    A line like `s = '<3 quotes>' + <3 quotes>` has two, yet it opens a string:
    one set is text in a literal. A comment or an escape before the first set says
    as little. Text after it is the string's own body, where an apostrophe or a
    quote is just text and changes nothing about the count.
    """
    if line[:1] not in ("+", "-", " "):
        return False
    firsts = [i for i in (line.find('"""'), line.find("'''")) if i >= 0]
    if not firsts:
        return False
    before = line[: min(firsts)]
    return any(c in before for c in "'\"#\\")


def _in_string(lines: list[str], quotes: str) -> list[bool] | None:
    """Whether each line starts inside a triple-quoted string.

    `quotes` is the string that is open above the first line, if any. None when
    the lines can't be read that way: a plain string never ends on its line.
    """
    starts = []
    for line in lines:
        starts.append(len(quotes) == 3)
        i = 0
        while i < len(line):
            if quotes:
                if line[i] == "\\":
                    i += 2
                elif line.startswith(quotes, i):
                    i += len(quotes)
                    quotes = ""
                else:
                    i += 1
            elif line[i] == "#":
                break
            elif line[i] in "'\"":
                quotes = line[i] * (3 if line.startswith(line[i] * 3, i) else 1)
                i += len(quotes)
            else:
                i += 1
        if len(quotes) == 1 and not line.endswith("\\"):
            return None
    return starts


def _moves_a_decorator_across_quotes(lines: list[str]) -> bool:
    """True when an unchanged decorator is in a string on one side only.

    The quotes around it changed, so neither side's changed lines show it.
    """
    if not any(line[:1] in ("+", "-") and _TRIPLE_RE.search(line) for line in lines):
        return False
    old = [i for i, line in enumerate(lines) if not line.startswith("+")]
    new = [i for i, line in enumerate(lines) if not line.startswith("-")]
    # The hunk may begin inside a string, and more than one reading can work: any
    # that moves a decorator counts.
    readable = False
    for quotes in ("", '"""', "'''"):
        before = _in_string([lines[i][1:] for i in old], quotes)
        after = _in_string([lines[i][1:] for i in new], quotes)
        if before is None or after is None:
            continue
        readable = True
        was, now = dict(zip(old, before)), dict(zip(new, after))
        if any(
            was[i] != now[i] and _DECORATOR_RE.match(lines[i][1:])
            for i in was.keys() & now.keys()
        ):
            return True
    return not readable and any(
        line.startswith(" ") and _DECORATOR_RE.match(line[1:]) for line in lines
    )


def _hunk_adds_surface(lines: list[str]) -> bool:
    lines = [line for line in lines if not line.startswith("\\")]
    sides = {"+": _decorators(lines, "-"), "-": _decorators(lines, "+")}
    if _renames_a_command(sides["+"], sides["-"]):
        return True
    if _moves_a_decorator_across_quotes(lines):
        return True
    # A decorator may have left or entered a string, so a removed one is no proof.
    # That holds for its own run of changed lines, and after a run that leaves a
    # string open on one side only. With both kinds of quotes, one may be text
    # inside the other, so counting doesn't tell. The same goes for a line whose
    # quotes may be text in a literal. A hunk that leaves a string open at its end
    # moved one that began or ends outside it, where no run shows it.
    changed = "\n".join(line for line in lines if line[:1] in ("+", "-"))
    quoted = "\n".join(lines)
    # Context can have different meanings after a changed string boundary.
    # Without a quote edit, context alone does not make an option edit new.
    ambiguous = ('"""' in changed or "'''" in changed) and (
        ('"""' in quoted and "'''" in quoted) or any(map(_quotes_are_unclear, lines))
    )
    both_kinds = ambiguous or sum(map(_moves_a_string_end, lines)) % 2 == 1
    string_moved = both_kinds
    run_string_ends = 0
    removed: list[_Decorator] = []
    added: list[_Decorator] = []
    seen: set[int] = set()
    for i, line in enumerate([*lines, " "]):
        sign = line[:1]
        if sign not in ("+", "-"):
            # End of a run of changed lines: an edit replaces a decorator here.
            requoted = string_moved or run_string_ends > 0
            for new in added:
                old = next(
                    (
                        old
                        for old in removed
                        if new.names
                        and (new.kind, new.surface, new.function)
                        == (old.kind, old.surface, old.function)
                        and new.names <= old.names
                    ),
                    None,
                )
                if old is None or requoted:
                    return True
                removed.remove(old)
            removed, added = [], []
            if run_string_ends % 2:
                string_moved = not string_moved or both_kinds
            run_string_ends = 0
            continue
        run_string_ends += _moves_a_string_end(line)
        # A changed argument belongs to the innermost decorator whose call spans
        # it. A commented-out decorator is in no call, so it is no surface.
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
    to another function, a changed `_SURFACE_KEYWORDS` value, and a decorator that
    can't be read all count as added.

    A change more than three lines below the start of a decorator is not seen: the
    patch doesn't show which call it is in.
    """
    hunks: list[list[str]] = [[]]
    # Not splitlines(): git ends a line only at a newline, not at a form feed.
    for line in (patch or "").split("\n"):
        if line.startswith("@@"):
            hunks.append([])
        elif not line.startswith(("+++", "---")):
            hunks[-1].append(line)
    try:
        return any(_hunk_adds_surface(hunk) for hunk in hunks)
    except Exception:  # e.g. RecursionError on deep nesting: a person looks
        return True

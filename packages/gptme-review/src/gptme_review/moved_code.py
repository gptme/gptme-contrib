"""Tell a new gptme/cli file that only holds moved code from new CLI surface.

`gptme/cli/main.py` is at its size limit, so helpers move out of it. Such a file
adds no command or flag, and the gptme/gptme self-merge gate need not ask a person.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from typing import Any

_CLI_DIR = "gptme/cli/"


def _path(entry: Mapping[str, Any]) -> str:
    return str(entry.get("path", "")).replace("\\", "/").removeprefix("./")


def _removed_runs(patch: str) -> list[list[str | None]]:
    """The removed lines of a patch, split where an unchanged line stays between.

    A removed blank line is kept as "": it matters inside a multi-line string.
    Git may show a blank line of a moved block as unchanged, and then it is missing.
    """
    runs: list[list[str | None]] = [[]]
    for line in patch.split("\n"):  # splitlines() also cuts at a form feed
        if line.startswith("-"):
            runs[-1].append(line[1:])
        elif line.startswith("@@") or (line.startswith(" ") and line.strip()):
            runs.append([])
    return [run for run in runs if any(x and x.strip() for x in run)]


def _is_setup(node: ast.stmt) -> bool:
    """An import or the usual logger, which a split-off file needs anew."""
    if isinstance(node, ast.Import | ast.ImportFrom):
        return True
    if isinstance(node, ast.If):
        return (
            ast.unparse(node.test) == "TYPE_CHECKING"
            and not node.orelse
            and all(isinstance(n, ast.Import | ast.ImportFrom) for n in node.body)
        )
    return ast.unparse(node) == "logger = logging.getLogger(__name__)"


def _has_multiline_string(node: ast.stmt) -> bool:
    """True when a string literal spans lines, so its blank lines are part of its value."""
    return any(
        n.end_lineno != n.lineno
        for n in ast.walk(node)
        if isinstance(n, ast.JoinedStr)
        or (isinstance(n, ast.Constant) and isinstance(n.value, str | bytes))
    )


def _take(block: list[str], exact: bool, runs: list[list[str | None]]) -> bool:
    """Find `block` in one run and use it up, so it can't count as moved twice.

    Blank lines are ignored unless `exact`: then the removed lines must hold the
    same blank lines, as they are in a string's value.
    """
    code = [line for line in block if line.strip()]
    size = len(code)
    if not size:
        return False
    for run in runs:
        where = [i for i, line in enumerate(run) if line is not None and line.strip()]
        for start in range(len(where) - size + 1):
            first, last = where[start], where[start + size - 1]
            if [run[i] for i in where[start : start + size]] != code:
                continue
            if exact and run[first : last + 1] != block:
                continue
            run[first : last + 1] = [None] * (last + 1 - first)
            return True
    return False


def is_moved_cli_code(path: str, file_shapes: Sequence[Mapping[str, Any]]) -> bool:
    """True when the added file `path` only holds code this PR removes from gptme/cli/.

    Every top-level statement must match a block of removed lines, unchanged and
    in one piece. Only a docstring, comments, imports and a logger may be new.
    Fails closed when the file can't be read in full.
    """
    entry = next((e for e in file_shapes if _path(e) == path), None)
    patch = entry.get("patch") if entry else None
    if entry is None or not isinstance(patch, str) or not path.endswith(".py"):
        return False
    added = [line[1:] for line in patch.split("\n") if line.startswith("+")]
    if entry.get("additions") != len(added):
        return False
    # Python ends a line at a lone one too, and its line numbers must fit `added`.
    if any("\r" in line for line in added):
        return False
    try:
        body = ast.parse("\n".join(added)).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
    ):
        body = body[1:]
    runs = [
        run
        for other in file_shapes
        if _path(other).startswith(_CLI_DIR)
        for run in _removed_runs(other.get("patch") or "")
    ]
    moved = False
    for node in body:
        if _is_setup(node):
            continue
        decorators = getattr(node, "decorator_list", [])
        first = min([node.lineno, *(d.lineno for d in decorators)])
        block = added[first - 1 : node.end_lineno]
        if not _take(block, _has_multiline_string(node), runs):
            return False
        moved = True
    return moved

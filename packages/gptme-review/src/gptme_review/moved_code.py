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

    Blank lines are left out: git may show one inside a moved block as unchanged.
    """
    runs: list[list[str | None]] = [[]]
    for line in patch.split("\n"):  # splitlines() also cuts at a form feed
        if line.startswith("-"):
            if line[1:].strip():
                runs[-1].append(line[1:])
        elif line.startswith("@@") or (line.startswith(" ") and line.strip()):
            runs.append([])
    return [run for run in runs if run]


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


def _take(block: list[str], runs: list[list[str | None]]) -> bool:
    """Find `block` in one run and use it up, so it can't count as moved twice."""
    size = len(block)
    for run in runs:
        for start in range(len(run) - size + 1):
            if run[start : start + size] == block:
                run[start : start + size] = [None] * size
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
        block = [line for line in added[first - 1 : node.end_lineno] if line.strip()]
        if not block or not _take(block, runs):
            return False
        moved = True
    return moved

"""Tell a new gptme/cli file that only holds moved code from new CLI surface.

`gptme/cli/main.py` is at its size limit, so helpers move out of it. Such a file
adds no command or flag, and the gptme/gptme self-merge gate need not ask a person.
"""

from __future__ import annotations

import ast
import io
import tokenize
from collections.abc import Mapping, Sequence
from typing import Any

_CLI_DIR = "gptme/cli/"


def _path(entry: Mapping[str, Any]) -> str:
    return str(entry.get("path", "")).replace("\\", "/").removeprefix("./")


_QUOTES = ('"""', "'''")


def _hunks(patch: str) -> list[list[tuple[str, str]]] | None:
    """The old side of each hunk, as ('del' or 'ctx', text). None if it is not a diff.

    Added lines belong to the new side. A ``\\ No newline`` marker is not source.
    ``split('\\n')`` rather than ``splitlines()``: a form feed must stay in the line.
    """
    hunks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] | None = None
    for line in patch.split("\n"):
        if line.startswith("@@"):
            current = []
            hunks.append(current)
            continue
        if current is None or line.startswith(("+", "\\")) or line == "":
            continue
        if line.startswith("-"):
            current.append(("del", line[1:]))
        elif line.startswith(" "):
            current.append(("ctx", line[1:]))
        else:
            return None
    return hunks


def _string_left_open(lines: list[str]) -> bool:
    """True when a quote in `lines` is still open at the end.

    Indentation is removed first. The tail of a function does not tokenize while
    it stays indented, and a comment's quotes are not a string.
    """
    source = "\n".join(line.lstrip() for line in lines) + "\n"
    try:
        list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return True
    return False


def _is_header(line: str) -> bool:
    """A def, class or decorator line, which may be the unfinished next statement."""
    text = line.lstrip()
    return text.startswith(("def ", "class ", "async def ", "@"))


def _is_continuation(line: str) -> bool:
    """A wrapped signature's closing line, not a new statement and not prose."""
    text = line.lstrip()
    return text[:1] in ")]}:," or text.startswith("->")


def _parses(lines: list[tuple[str, str]]) -> bool:
    try:
        ast.parse("\n".join(text for _, text in lines))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _trim_trailing(body: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop the unfinished next statement so the removed one can be parsed.

    A bare closing quote stays, and so does column-0 prose. Either may be what
    shows that the removed lines sit inside a string. A docstring we have
    already read past (its first lines, then the opener) does not.
    """
    candidate = body
    dropped_body = False
    while candidate and not _parses(candidate) and candidate[-1][0] == "ctx":
        texts = [text for _, text in candidate]
        last = texts[-1]
        if any(quote in last for quote in _QUOTES) and _string_left_open(texts[:-1]):
            break
        if last.strip() in _QUOTES and not dropped_body:
            break
        if (
            last.strip()
            and not last[:1].isspace()
            and not _is_header(last)
            and not _is_continuation(last)
            and not any(quote in last for quote in _QUOTES)
        ):
            break
        indented_plain = bool(
            last[:1].isspace()
            and last.strip()
            and not any(quote in last for quote in _QUOTES)
        )
        if indented_plain:
            dropped_body = True
        elif last.strip():
            dropped_body = False
        candidate = candidate[:-1]
    return candidate


def _surrounded_only_by_blanks(hunk: list[tuple[str, str]]) -> bool:
    """True when every context line outside the removed run is blank."""
    deleted = [index for index, (kind, _) in enumerate(hunk) if kind == "del"]
    if not deleted:
        return False
    around = hunk[: deleted[0]] + hunk[deleted[-1] + 1 :]
    return bool(around) and all(not text.strip() for _, text in around)


def _blocks_of_hunk(hunk: list[tuple[str, str]]) -> list[list[str]]:
    """Top-level statements of the hunk's old text that this PR removes whole.

    Boundaries come from that old text, not from the removed lines alone. The
    indented tail of the function above is not part of them, unless a quote
    there is still open: the lines below may be the inside of that string.
    The unfinished next statement is not part of them either. A closing quote
    and column-0 prose stay, so a sample cut out of a string does not parse as
    its own statement. A statement that still holds a non-blank unchanged line
    was not moved.
    """
    if any("\r" in text for _, text in hunk):
        return []
    # Blanks around the cut carry no lexical state, so the quotes of a string
    # can sit just outside them. A blank git shows inside the statement is not
    # that: it sits between removed lines.
    if _surrounded_only_by_blanks(hunk):
        return []
    skip = 0
    for kind, text in hunk:
        if kind != "ctx":
            break
        if text.strip() and not text[0].isspace() and not text.lstrip().startswith("#"):
            break
        skip += 1
    if _string_left_open([text for _, text in hunk[:skip]]):
        return []
    body = _trim_trailing(hunk[skip:])
    if not body:
        return []
    try:
        parsed = ast.parse("\n".join(text for _, text in body)).body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    blocks = []
    for node in parsed:
        decorators = getattr(node, "decorator_list", [])
        first = min([node.lineno, *(d.lineno for d in decorators)]) - 1
        last = (node.end_lineno or node.lineno) - 1
        if first < 0 or last >= len(body):
            return []
        span = body[first : last + 1]
        if any(kind != "del" and text.strip() for kind, text in span):
            continue
        if not any(kind == "del" and text.strip() for kind, text in span):
            continue
        blocks.append([text for _, text in span])
    return blocks


def _removed_blocks(patch: str) -> list[list[str]]:
    """Removed top-level statements, read from the old side of each hunk."""
    hunks = _hunks(patch)
    if hunks is None:
        return []
    return [block for hunk in hunks for block in _blocks_of_hunk(hunk)]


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


def _take(block: list[str], exact: bool, blocks: list[list[str] | None]) -> bool:
    """Find `block` as one removed statement and use it up, so it can't count twice.

    Blank lines are ignored unless `exact`: then the statement must hold the same
    blank lines, as they are in a string's value.
    """
    code = [line for line in block if line.strip()]
    if not code:
        return False
    for index, candidate in enumerate(blocks):
        if candidate is None:
            continue
        if exact:
            if candidate != block:
                continue
        elif [line for line in candidate if line.strip()] != code:
            continue
        blocks[index] = None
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
    blocks: list[list[str] | None] = []
    for other in file_shapes:
        if not _path(other).startswith(_CLI_DIR):
            continue
        source = other.get("patch")
        if isinstance(source, str):
            blocks.extend(_removed_blocks(source))
    moved = False
    for node in body:
        if _is_setup(node):
            continue
        decorators = getattr(node, "decorator_list", [])
        first = min([node.lineno, *(d.lineno for d in decorators)])
        block = added[first - 1 : node.end_lineno]
        if not _take(block, _has_multiline_string(node), blocks):
            return False
        moved = True
    return moved

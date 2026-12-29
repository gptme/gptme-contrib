#!/usr/bin/env python3
"""Reject ``.read_text()`` and ``.write_text(x)`` calls without ``encoding=``.

Without it Python uses the machine's locale, so a file written on one machine
can fail to load on another. Ruff's PLW1514 has the same aim, but it only
reports receivers it can infer to be a ``Path`` and misses ``self.path``,
``tmp`` and most function results. These two method names need no inference.

Tests are not checked: their fixtures are written and read on one machine.
"""

import ast
import sys
from pathlib import Path

# Positional arguments that come before ``encoding`` in each signature.
ARGS_BEFORE_ENCODING = {"read_text": 0, "write_text": 1}


def missing_encoding(source: str | bytes) -> list[tuple[int, str]]:
    """Return (line, method) for every call that leaves the encoding out."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name = node.func.attr
        # ``*args`` may carry the encoding positionally, like ``**kwargs`` below.
        if any(isinstance(a, ast.Starred) for a in node.args):
            continue
        # ``write_text(data=...)`` fills the positional slot by keyword.
        positional = len(node.args) + (
            name == "write_text" and any(kw.arg == "data" for kw in node.keywords)
        )
        if positional != ARGS_BEFORE_ENCODING.get(name):
            continue
        # ``**kwargs`` (arg is None) may carry the encoding.
        if any(kw.arg in ("encoding", None) for kw in node.keywords):
            continue
        found.append((node.lineno, name))
    return sorted(found)


def main(argv: list[str]) -> int:
    failed = False
    for name in argv:
        try:
            # Bytes: the parser then honours a BOM and a PEP 263 coding cookie.
            found = missing_encoding(Path(name).read_bytes())
        except (SyntaxError, ValueError) as exc:  # other hooks report these
            print(f"{name}: skipped, cannot parse: {exc}", file=sys.stderr)
            continue
        for line, method in found:
            print(f'{name}:{line}: pass encoding="utf-8" to {method}()')
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

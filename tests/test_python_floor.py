"""Packages that declare Python 3.10 must not import names added in 3.11.

The shared lock needs 3.11, so the package test matrix never runs on 3.10 and a
3.11-only import passes CI while breaking every 3.10 install.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Names added to existing stdlib modules in 3.11.
ADDED_IN_311 = {
    "datetime": {"UTC"},
    "enum": {
        "StrEnum",
        "ReprEnum",
        "EnumCheck",
        "FlagBoundary",
        "verify",
        "member",
        "nonmember",
    },
    "typing": {
        "LiteralString",
        "Never",
        "NotRequired",
        "Required",
        "Self",
        "TypeVarTuple",
        "Unpack",
        "assert_never",
        "assert_type",
        "reveal_type",
    },
    "asyncio": {"TaskGroup", "Runner", "timeout", "timeout_at"},
}


def _packages_with_310_floor() -> list[Path]:
    return [
        pyproject.parent
        for pyproject in sorted(ROOT.glob("packages/*/pyproject.toml"))
        if re.search(r'^requires-python\s*=\s*">=3\.10"', pyproject.read_text(), re.M)
    ]


def _is_compat_if(node: ast.If) -> bool:
    """``if`` on the Python version, or ``if TYPE_CHECKING``."""
    names = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(node.test) if isinstance(n, ast.Attribute)}
    return bool(names & {"version_info", "TYPE_CHECKING"})


def _catches_import_error(node: ast.Try) -> bool:
    for handler in node.handlers:
        if handler.type is None:
            return True
        caught = {n.id for n in ast.walk(handler.type) if isinstance(n, ast.Name)}
        if caught & {"ImportError", "Exception", "BaseException"}:
            return True
    return False


def _unguarded_311_imports(source: str) -> list[str]:
    """3.11-only ``from X import Y`` names outside a compatibility guard."""
    found: list[str] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_compat_if(node):
            return
        if isinstance(node, ast.Try) and _catches_import_error(node):
            # Only the try body is protected; else and finally are not.
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child)
            return
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            added = ADDED_IN_311.get(node.module or "", set())
            found.extend(
                f"{node.lineno}: {node.module}.{alias.name}"
                for alias in node.names
                if alias.name in added
            )
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(ast.parse(source))
    return found


@pytest.mark.parametrize("package", _packages_with_310_floor(), ids=lambda p: p.name)
def test_no_311_only_imports(package: Path) -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{hit}"
        for path in sorted((package / "src").rglob("*.py"))
        for hit in _unguarded_311_imports(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize(
    "source",
    [
        "from datetime import UTC, datetime\n",
        "def f():\n    from datetime import UTC\n",
        "if __name__ == '__main__':\n    from datetime import UTC\n",
        "if args.verbose:\n    from datetime import UTC\n",
        "try:\n    from datetime import UTC\nfinally:\n    pass\n",
        "try:\n    from datetime import UTC\nexcept ValueError:\n    pass\n",
        "try:\n    pass\nexcept ImportError:\n    from datetime import UTC\n",
    ],
)
def test_detects_unguarded(source: str) -> None:
    hits = _unguarded_311_imports(source)
    assert [hit.split(": ")[1] for hit in hits] == ["datetime.UTC"]


@pytest.mark.parametrize(
    "source",
    [
        "try:\n    from datetime import UTC\nexcept ImportError:\n    UTC = None\n",
        "try:\n    from datetime import UTC\nexcept (ImportError, OSError):\n    UTC = None\n",
        "if sys.version_info >= (3, 11):\n    from datetime import UTC\n",
        "if TYPE_CHECKING:\n    from typing import Self\n",
        "from datetime import datetime, timezone\n",
    ],
)
def test_ignores_guarded(source: str) -> None:
    assert _unguarded_311_imports(source) == []

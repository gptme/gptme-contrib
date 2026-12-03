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


def _unguarded_311_imports(source: str) -> list[str]:
    """3.11-only ``from X import Y`` names outside a ``try`` or ``if`` guard."""
    found: list[str] = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Try | ast.If):
                continue  # ImportError fallback, TYPE_CHECKING, version check
            if isinstance(child, ast.ImportFrom) and child.level == 0:
                added = ADDED_IN_311.get(child.module or "", set())
                found.extend(
                    f"{child.lineno}: {child.module}.{alias.name}"
                    for alias in child.names
                    if alias.name in added
                )
            walk(child)

    walk(ast.parse(source))
    return found


@pytest.mark.parametrize("package", _packages_with_310_floor(), ids=lambda p: p.name)
def test_no_311_only_imports(package: Path) -> None:
    offenders = [
        f"{path.relative_to(ROOT)}:{hit}"
        for path in sorted((package / "src").rglob("*.py"))
        for hit in _unguarded_311_imports(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, "\n".join(offenders)


def test_detects_unguarded_and_ignores_guarded() -> None:
    assert _unguarded_311_imports("from datetime import UTC, datetime\n") == [
        "1: datetime.UTC"
    ]
    assert _unguarded_311_imports("def f():\n    from enum import StrEnum\n") == [
        "2: enum.StrEnum"
    ]
    guarded = (
        "try:\n    from datetime import UTC\nexcept ImportError:\n    UTC = None\n"
    )
    assert _unguarded_311_imports(guarded) == []

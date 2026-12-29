#!/usr/bin/env python3
"""Print the given packages plus every package that imports them.

Packages ship py.typed, so mypy checks each importer against the real
signatures: a change in one package can break the typecheck of another that
the PR never touched. Reads the import statements rather than pyproject.toml,
because optional imports are not always declared as dependencies.

Usage: typecheck_dependents.py PACKAGE...
"""

import ast
import sys
from collections.abc import Iterator
from pathlib import Path


def _literal_dynamic_import(node: ast.Call) -> str | None:
    """The module named by importlib.import_module("x") or __import__("x")."""
    func = node.func
    if not (
        (isinstance(func, ast.Attribute) and func.attr == "import_module")
        or (isinstance(func, ast.Name) and func.id == "__import__")
    ):
        return None
    if not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def imported_modules(source: str) -> Iterator[str]:
    """Top-level names of the modules a file imports, at any nesting depth."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import (level > 0) stays inside the same package, so
            # it cannot make this package an importer of another one.
            if node.module and not node.level:
                yield node.module.split(".")[0]
        elif isinstance(node, ast.Call):
            # mypy does not follow importlib.import_module("x") or
            # __import__("x"), but the package that names another workspace
            # package this way is still an importer we must typecheck.
            name = _literal_dynamic_import(node)
            if name and not name.startswith("."):
                yield name.split(".")[0]


def importers(packages_dir: Path) -> dict[str, set[str]]:
    """Map each package to the packages whose src/ imports it."""
    sources = {
        pkg.name: pkg / "src"
        for pkg in packages_dir.iterdir()
        if (pkg / "src").is_dir() and not pkg.is_symlink()
    }
    # An import names a top-level module, which is a direct child of src/, so
    # modules nested deeper are reached through their top-level name. Two
    # packages can ship the same top-level name; treat both as imported rather
    # than picking whichever came last.
    owners: dict[str, set[str]] = {}
    for name, src in sources.items():
        for entry in src.iterdir():
            if entry.is_dir() or entry.suffix == ".py":
                owners.setdefault(entry.stem, set()).add(name)
    result: dict[str, set[str]] = {name: set() for name in sources}
    for name, src in sources.items():
        for path in src.rglob("*.py"):
            for imported in imported_modules(path.read_text(encoding="utf-8")):
                for owner in owners.get(imported, ()):
                    if owner != name:
                        result[owner].add(name)
    return result


def with_dependents(changed: list[str], packages_dir: Path) -> list[str]:
    graph = importers(packages_dir)
    found: set[str] = set()
    todo = list(changed)
    while todo:
        name = todo.pop()
        if name not in found:
            found.add(name)
            todo.extend(graph.get(name, ()))
    return sorted(found)


if __name__ == "__main__":
    packages = Path(__file__).resolve().parents[1] / "packages"
    print(" ".join(with_dependents(sys.argv[1:], packages)))

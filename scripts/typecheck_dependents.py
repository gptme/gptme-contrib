#!/usr/bin/env python3
"""Print the given packages plus every package that imports them.

Packages ship py.typed, so mypy checks each importer against the real
signatures: a change in one package can break the typecheck of another that
the PR never touched. Reads the import statements rather than pyproject.toml,
because optional imports are not always declared as dependencies.

Usage: typecheck_dependents.py PACKAGE...
"""

import re
import sys
from pathlib import Path

IMPORT = re.compile(r"^\s*(?:from|import)\s+(\w+)", re.MULTILINE)


def importers(packages_dir: Path) -> dict[str, set[str]]:
    """Map each package to the packages whose src/ imports it."""
    sources = {
        pkg.name: pkg / "src"
        for pkg in packages_dir.iterdir()
        if (pkg / "src").is_dir() and not pkg.is_symlink()
    }
    owner = {
        module.stem: name
        for name, src in sources.items()
        for module in src.iterdir()
        if module.is_dir() or module.suffix == ".py"
    }
    result: dict[str, set[str]] = {name: set() for name in sources}
    for name, src in sources.items():
        for path in src.rglob("*.py"):
            for module in IMPORT.findall(path.read_text(encoding="utf-8")):
                if owner.get(module, name) != name:
                    result[owner[module]].add(name)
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

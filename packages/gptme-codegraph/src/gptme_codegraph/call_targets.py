"""Find what a call refers to: the caller's own method, or an imported definition."""

from __future__ import annotations

import functools
import re
import sys
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import ImportInfo, Symbol

_OWN_CALL_RE = re.compile(r"(?P<receiver>self|cls|this)(?:\.|->)(?P<method>\w+)")


def _is_python(path: str | Path) -> bool:
    return Path(path).suffix == ".py"


def own_method_call(call: str, sym: Symbol) -> str | None:
    """Return ``Class.method`` for a call ``sym`` makes on its own instance.

    Covers ``self.m()`` / ``cls.m()`` in Python and ``this.m()`` / ``this->m()``
    in the other languages. Only the receiver is known here, so a caller must
    check that the class defines the method itself (it may be inherited).
    """
    if not sym.parent_class:
        return None
    match = _OWN_CALL_RE.fullmatch(call)
    if match is None:
        return None
    if _is_python(sym.file) != (match["receiver"] in ("self", "cls")):
        return None
    return f"{sym.parent_class}.{match['method']}"


def iter_python_imports(node):
    """Yield the import statements in a function body, in any block.

    An import in a nested function or class binds only there, so it is left out.
    """
    for child in node.named_children:
        if child.type in ("import_statement", "import_from_statement"):
            yield child
        elif child.type not in ("function_definition", "class_definition"):
            yield from iter_python_imports(child)


def visible_imports(
    local: list[ImportInfo], module_level: list[ImportInfo]
) -> list[ImportInfo]:
    """Return the imports a function sees: its own hide module-level ones.

    ``import pkg.a`` and ``import pkg.b`` both bind ``pkg`` without hiding
    each other.
    """

    def plain(imp: ImportInfo) -> bool:
        return not imp.is_from and not imp.alias

    return local + [
        imp
        for imp in module_level
        if not any(
            (own.alias or own.name) == (imp.alias or imp.name)
            and not (plain(own) and plain(imp))
            for own in local
        )
    ]


class ImportedDefinitions:
    """Looks up the definitions an import can mean in an indexed directory.

    ``files`` holds one pseudo-symbol per source file. ``matches(candidates,
    module, importer)`` returns the candidates defined in ``module``.
    """

    def __init__(
        self,
        files: list[Symbol],
        defs_by_name: dict[str, list[Symbol]],
        imports_of: Callable[[str], list[ImportInfo]],
        matches: Callable[[list[Symbol], str, Path], list[Symbol]],
    ) -> None:
        self._defs_by_name = defs_by_name
        self._imports_of = imports_of
        self._matches = matches
        # Keyed by the last part of the module path, because scanning every file
        # for every import is slow; ``""`` holds the packages (``from . import``).
        python_files: dict[str, list[Symbol]] = defaultdict(list)
        for file in files:
            path = Path(file.file)
            if _is_python(path):
                if path.stem == "__init__":
                    python_files[""].append(file)
                    python_files[path.parent.name].append(file)
                else:
                    python_files[path.stem].append(file)

        self._python_files = python_files

        @functools.cache
        def files_for(module: str, importer: Path) -> list[Symbol]:
            tail = module.rpartition(".")[2]
            found = matches(python_files.get(tail, []), module, importer)

            # Select the module before looking for a definition in it. A deeper
            # suffix match must not hide a re-export in the actual package.
            def depth(file: Symbol) -> tuple[int, bool]:
                path = Path(file.file)
                package = path.stem == "__init__"
                # Python prefers pkg/__init__.py over a sibling pkg.py.
                return len(path.parts) - package, not package

            best = min(map(depth, found), default=(0, False))
            return [file for file in found if depth(file) == best]

        self._files_for = files_for

    def find(
        self,
        name: str,
        module: str,
        importer: Path,
        candidates: list[Symbol] | None = None,
        seen: frozenset[tuple[str, str]] = frozenset(),
    ) -> list[Symbol]:
        """Return the definitions ``from module import name`` can mean.

        ``candidates`` are the definitions to choose from when the caller has
        narrowed them already; the default is every definition of ``name``.

        A Python module that only imports ``name`` itself (``__init__.py``)
        passes it on, so the search continues with that import.
        """
        if candidates is None:
            candidates = self._defs_by_name.get(name, [])
        hubs = self._files_for(module, importer) if _is_python(importer) else []
        if hubs:
            module_files = {hub.file for hub in hubs}
            found = [c for c in candidates if c.file in module_files]
        else:
            found = self._matches(candidates, module, importer)
        # An import names a top-level symbol; a method is the last resort.
        top_level = [c for c in found if c.parent_class is None]
        if top_level or not _is_python(importer):
            return top_level or found
        for hub in hubs:
            if (hub.file, name) in seen:
                continue
            # Named imports first; ``import *`` leaves out private names.
            for imp in sorted(self._imports_of(hub.file), key=lambda i: i.name == "*"):
                star = imp.name == "*" and not name.startswith("_")
                if (
                    imp.is_from
                    and imp.module
                    and (star or (imp.alias or imp.name) == name)
                ):
                    passed_on = self.find(
                        name if star else imp.name,
                        imp.module,
                        Path(hub.file),
                        seen=seen | {(hub.file, name)},
                    )
                    if passed_on:
                        return passed_on
        return found

    def is_stdlib(self, modules: list[str], importer: Path) -> bool:
        """Whether a Python call goes to the standard library, not to this code."""
        return (
            bool(modules)
            and _is_python(importer)
            and all(m.split(".")[0] in sys.stdlib_module_names for m in modules)
            and not any(
                _shadows(file, m, importer)
                for m in modules
                # Not ``_files_for``: it keeps the shallowest matches only, and
                # an unrelated shallower file must not hide the shadowing one.
                for file in self._matches(
                    self._python_files.get(m.rpartition(".")[2], []), m, importer
                )
            )
        )


def _shadows(file: Symbol, module: str, importer: Path) -> bool:
    """Whether ``file`` hides the standard library's ``module`` from ``importer``.

    An absolute import finds a local file only from an import root: the
    directory ``module`` starts in must hold the importer, as the indexed
    root or a script's own directory does. ``formats/json.py`` does not hide
    ``json`` from a file outside ``formats/``. A package is never an import
    root: ``pkg/json.py`` in a package ``pkg`` does not hide ``json`` from
    ``pkg/sub/mod.py``, which imports the standard library.
    """
    path = Path(file.file)
    path = path.parent if path.stem == "__init__" else path.with_suffix("")
    wanted = tuple(module.split("."))
    if path.parts[-len(wanted) :] != wanted:
        return False
    root = path.parents[len(wanted) - 1]
    # An empty ``__init__.py`` has no symbols, so the index does not list it.
    if (root / "__init__.py").exists():
        return False
    return importer.parent.is_relative_to(root)

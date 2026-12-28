"""Report unused-function candidates in a git repository.

Vulture gives unreferenced functions 60% confidence: a static non-reference,
not proof of dead code. Every tracked Python file in scope is scanned together,
so test and cross-module callers suppress candidates; test files themselves are
never reported. Submodules, symlinked packages, external/plugin callers and
dynamically constructed names are outside coverage. Never delete on this report
alone; verify callers with the owning subsystem first.

Framework callbacks are counted under ``skipped``, not reported: dunders,
decorated functions (routes, MCP tools, registries) and methods of classes that
inherit from a base not defined in the scanned tree (``do_GET`` on
``BaseHTTPRequestHandler``, ``visit_*`` on ``ast.NodeVisitor``, plugin hooks).
A subclass of a base that lives in an unscanned package is therefore out of
coverage too.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import TypedDict

from .codesize import _is_test_path

MIN_CONFIDENCE = 60

# Bases whose subclasses are ordinary code, not framework hooks.
PLAIN_BASES = frozenset(
    {"object", "ABC", "Protocol", "Generic", "TypedDict", "NamedTuple", "Enum"}
    | {"IntEnum", "StrEnum", "Exception", "BaseException"}
)

FuncNode = ast.FunctionDef | ast.AsyncFunctionDef


class Candidate(TypedDict):
    path: str
    line: int
    name: str
    confidence: int


class Report(TypedDict):
    checked_files: int
    min_confidence: int
    candidates: list[Candidate]
    skipped: dict[str, int]
    unparsed: list[str]


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _functions(
    tree: ast.AST, owner: ast.ClassDef | None = None
) -> list[tuple[FuncNode, ast.ClassDef | None]]:
    found: list[tuple[FuncNode, ast.ClassDef | None]] = []
    for child in ast.iter_child_nodes(tree):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            found.append((child, owner))
            found.extend(_functions(child, None))
        elif isinstance(child, ast.ClassDef):
            found.extend(_functions(child, child))
        else:
            found.extend(_functions(child, owner))
    return found


def _external_bases(
    name: str,
    class_bases: dict[str, set[str]],
    cache: dict[str, bool],
    active: frozenset[str] = frozenset(),
) -> bool:
    """Whether local class ``name`` derives, at any depth, from an unscanned base."""
    if name in cache:
        return cache[name]
    if name in active:  # inheritance cycle through same-named classes
        return False
    result = False
    for base in class_bases.get(name, ()):
        if base == name:
            # ``class Formatter(logging.Formatter)``: a class cannot subclass itself,
            # so the base is the external class of the same name.
            result = True
        elif base in class_bases:
            result = _external_bases(base, class_bases, cache, active | {name})
        else:
            result = base not in PLAIN_BASES and not base.endswith("Error")
        if result:
            break
    if not active:  # an answer cut short by the cycle guard is not final
        cache[name] = result
    return result


def framework_reason(
    func: FuncNode,
    owner: ast.ClassDef | None,
    class_bases: dict[str, set[str]],
    cache: dict[str, bool] | None = None,
) -> str | None:
    """Why a statically unreferenced function is still called by a framework."""
    if func.name.startswith("__") and func.name.endswith("__"):
        return "dunder"
    if func.decorator_list:
        return "decorated"
    if owner is not None and _external_bases(
        owner.name, class_bases, {} if cache is None else cache
    ):
        return "external_override"
    return None


def scan(root: Path, pathspecs: tuple[str, ...] = ()) -> Report:
    """Scan tracked Python under ``pathspecs`` without importing or executing it."""
    from vulture import Vulture  # type: ignore[import-untyped]  # no type metadata

    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *pathspecs],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    analyzer = Vulture()
    checked = 0
    unparsed: list[str] = []
    class_bases: dict[str, set[str]] = {}
    for rel in sorted(filter(None, listed.split("\0"))):
        path = root / rel
        if path.suffix != ".py" or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(text, filename=rel, type_comments=True)
        except (OSError, UnicodeError, SyntaxError, ValueError):
            unparsed.append(rel)
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                class_bases.setdefault(node.name, set()).update(
                    name for name in map(_base_name, node.bases) if name
                )
        analyzer.scan(text, filename=rel)
        checked += 1

    external_cache: dict[str, bool] = {}
    candidates: list[Candidate] = []
    skipped = {"dunder": 0, "decorated": 0, "external_override": 0}
    defs: dict[str, dict[tuple[int, str], tuple[FuncNode, ast.ClassDef | None]]] = {}
    for item in analyzer.get_unused_code(min_confidence=MIN_CONFIDENCE):
        rel = str(item.filename)
        if item.typ not in {"function", "method"} or _is_test_path(rel):
            continue
        if rel not in defs:
            tree = ast.parse((root / rel).read_text(encoding="utf-8-sig"), filename=rel)
            # Vulture reports a decorated function at its first decorator line.
            defs[rel] = {
                (min([func.lineno, *(d.lineno for d in func.decorator_list)]), func.name): (
                    func,
                    owner,
                )
                for func, owner in _functions(tree)
            }
        found = defs[rel].get((item.first_lineno, item.name))
        reason = framework_reason(*found, class_bases, external_cache) if found else None
        if reason:
            skipped[reason] += 1
            continue
        candidates.append(
            {
                "path": rel,
                "line": item.first_lineno,
                "name": item.name,
                "confidence": item.confidence,
            }
        )
    return {
        "checked_files": checked,
        "min_confidence": MIN_CONFIDENCE,
        "candidates": candidates,
        "skipped": skipped,
        "unparsed": unparsed,
    }


def render_text(report: Report) -> str:
    lines = [
        f"Unused-function candidates: {len(report['candidates'])} "
        f"({report['checked_files']} Python files scanned; "
        f"{len(report['unparsed'])} unreadable/unparsed; "
        f"framework callbacks skipped: {sum(report['skipped'].values())} "
        f"{report['skipped']})"
    ]
    lines += [
        f"  {item['path']}:{item['line']}: {item['name']} ({item['confidence']}%)"
        for item in report["candidates"]
    ]
    lines.append("Candidates only: verify dynamic and external callers before deletion.")
    return "\n".join(lines)

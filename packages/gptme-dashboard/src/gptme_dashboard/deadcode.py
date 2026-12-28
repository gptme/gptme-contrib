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
ClassIndex = dict[str, list[tuple[str, ast.ClassDef]]]
ClassKey = tuple[str, int]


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
    owner: ast.ClassDef,
    rel: str,
    classes: ClassIndex,
    cache: dict[ClassKey, bool],
    active: frozenset[ClassKey] = frozenset(),
) -> bool:
    """Follow this definition's bases, never a union of same-named classes' bases."""
    key = (rel, owner.lineno)
    if key in cache:
        return cache[key]
    if key in active:  # inheritance cycle through local classes
        return False
    result = False
    for expression in owner.bases:
        base = _base_name(expression)
        if not base:
            continue
        if base == owner.name:
            # An unqualified name can refer to an earlier local definition;
            # a qualified name such as logging.Formatter is not this class.
            previous = [
                entry
                for entry in classes[base]
                if entry[0] == rel and entry[1].lineno < owner.lineno
            ]
            if isinstance(expression, ast.Name) and previous:
                if len(previous) == 1:
                    base_rel, base_class = previous[0]
                    result = _external_bases(base_class, base_rel, classes, cache, active | {key})
            else:
                result = True
        elif base in classes:
            matches = classes[base]
            local = [entry for entry in matches if entry[0] == rel]
            matches = local or matches
            # Prefer the same file, otherwise follow only a globally unique name.
            # Ambiguous names stay reportable: this scan does not resolve imports.
            if len(matches) == 1:
                base_rel, base_class = matches[0]
                result = _external_bases(base_class, base_rel, classes, cache, active | {key})
        else:
            result = base not in PLAIN_BASES and not base.endswith("Error")
        if result:
            break
    if not active:  # an answer cut short by the cycle guard is not final
        cache[key] = result
    return result


def framework_reason(
    func: FuncNode,
    owner: ast.ClassDef | None,
    rel: str,
    classes: ClassIndex,
    cache: dict[ClassKey, bool] | None = None,
) -> str | None:
    """Why a statically unreferenced function is still called by a framework."""
    if func.name.startswith("__") and func.name.endswith("__"):
        return "dunder"
    if func.decorator_list:
        return "decorated"
    if owner is not None and _external_bases(owner, rel, classes, {} if cache is None else cache):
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
    classes: ClassIndex = {}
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
                classes.setdefault(node.name, []).append((rel, node))
        analyzer.scan(text, filename=rel)
        checked += 1

    external_cache: dict[ClassKey, bool] = {}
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
        reason = framework_reason(*found, rel, classes, external_cache) if found else None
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

"""Python definitions under if/try/with/loop blocks: tell the arms apart."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import Symbol

# Statements whose blocks can hold definitions at the enclosing scope, e.g. a
# platform-dependent ``def`` under ``if`` or a fallback under ``except``.
PYTHON_COMPOUND_NODES = frozenset(
    {
        "if_statement",
        "elif_clause",
        "else_clause",
        "try_statement",
        "except_clause",
        "except_group_clause",
        "finally_clause",
        "with_statement",
        "for_statement",
        "while_statement",
        "match_statement",
        "case_clause",
        "block",
    }
)


def iter_python_module_statements(root):
    """Yield module-level statements, then those inside if/try/loop blocks.

    Plain statements come first, so an unconditional import keeps winning over
    a conditional one of the same name.
    """
    nested = []
    for node in root.named_children:
        if node.type in PYTHON_COMPOUND_NODES:
            nested.append(node)
        else:
            yield node
    for node in nested:
        yield from iter_python_module_statements(node)


def drop_repeated_branch_definitions(symbols: list[Symbol]) -> list[Symbol]:
    """Keep one symbol where different arms of an if/try define the same thing.

    A fallback defined in both arms is one symbol to a reader. Definitions in
    the same block stay separate (``@overload`` stubs, property setters), as do
    plain redefinitions, ones in separate statements that all run, and overloads
    in other languages.
    """
    kept: list[Symbol] = []
    seen: dict[str, set[tuple[tuple[int, int], ...]]] = {}
    for sym in symbols:
        qid = f"{sym.kind}:{sym.qualified_id()}"
        arms = seen.setdefault(qid, set())
        # Arms of one statement share their outermost block span.
        if any(a != sym.branch and a[:1] == sym.branch[:1] != () for a in arms):
            continue
        arms.add(sym.branch)
        kept.append(sym)
    return kept


def symbol_dict(sym: Symbol) -> dict[str, object]:
    """JSON-ready view of a symbol, without internal flags."""
    data = asdict(sym)
    data.pop("branch", None)
    data.pop("local_imports", None)
    return data


def record_calls(
    callees: dict[str, set[str]],
    callers: dict[str, set[str]],
    sym: Symbol,
    calls: set[str],
    *,
    replace: bool,
) -> None:
    """Record a symbol's calls. Branch definitions add; with ``replace``, a plain one replaces."""
    qid = sym.qualified_id()
    if replace and not sym.branch:
        for old in callees.get(qid, set()) - calls:
            callers[old].discard(qid)
        callees[qid] = set()
    callees.setdefault(qid, set()).update(calls)
    for called in calls:
        callers[called].add(qid)

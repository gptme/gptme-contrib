"""The transcript layer must stay separable from the ledger and analytics.

gptme core and the session adapters depend on the transcript reader
(discovery, parsing, normalization, session trees, search, export). It must
not pull in the session-record ledger, grading or run-loop ops, so those can
later move to their own package (gptme/gptme-contrib#3328).

Checked statically over every import spelling in a module (``from .x``,
``from gptme_sessions import``, ``import gptme_sessions`` plus attribute
access, literal ``import_module``), including function-level imports, because the package ``__init__`` imports everything
eagerly and a runtime ``sys.modules`` check would see all of it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "src" / "gptme_sessions"

TRANSCRIPT_LAYER = {
    "agy",
    "agy_transcript",
    "pi_transcript",
    "source_evidence",
    "archive",
    "archived_rows",
    "continued_rows",
    "index_stage",
    "index_schema",
    "index_stats",
    "index_upgrade",
    "atif",
    "cc_usage",
    "codex_legacy",
    "codex_exec",
    "codex_results",
    "compressed",
    "cursor",
    "config",
    "discovery",
    "gh_api_args",
    "github_refs",
    "gptme_fences",
    "gptme_xml",
    "launch",
    "launch_index",
    "letta",
    "lineage",
    "pi",
    "search",
    "session_index",
    "session_tree",
    "shell_dirs",
    "shell_parse",
    "shell_readers",
    "shell_substitutions",
    "source_stat",
    "stored_turns",
    "trajectory",
    "trajectory_identity",
    "transcript",
    "transcript_metadata",
    "transcript_source",
}

# Ledger, analytics/grading and run-loop ops.
FORBIDDEN = {
    "attribution",
    "blame",
    "classification",
    "cost",
    "dispatch_cause",
    "harm_detect",
    "journal_path",
    "judge",
    "lesson_events",
    "post_session",
    "record",
    "signals",
    "spans",
    "store",
    "thompson_sampling",
}


def _reexports() -> dict[str, str]:
    """Names the package ``__init__`` re-exports, mapped to their defining module."""
    init = PKG / "__init__.py"
    if not init.exists():
        return {}
    return {
        alias.asname or alias.name: node.module.split(".")[0]
        for node in ast.walk(ast.parse(init.read_text()))
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
        for alias in node.names
    }


def _package_imports(module: str) -> set[str]:
    tree = ast.parse((PKG / f"{module}.py").read_text())
    found: set[str] = set()
    reexports = _reexports()
    # Names bound to the package itself by ``import gptme_sessions [as x]``;
    # ``x.signals`` or ``x.SessionStore`` through them is an edge too.
    package_names: set[str] = set()
    # Local names bound to ``importlib.import_module`` by
    # ``from importlib import import_module [as x]``.
    loaders: set[str] = {"import_module"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            loaders.update(a.asname or a.name for a in node.names if a.name == "import_module")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            # A sibling is reached only at level 1; anything deeper cannot be
            # resolved here, so refuse it rather than drop the edge.
            assert node.level <= 1, f"{module}.py: unsupported relative import level {node.level}"
            if node.level == 1 and node.module:
                found.add(node.module.split(".")[0])
            elif node.level == 1:
                found.update(reexports.get(a.name, a.name) for a in node.names)
            elif node.module == "gptme_sessions":
                found.update(reexports.get(a.name, a.name) for a in node.names)
            elif node.module and node.module.startswith("gptme_sessions."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("gptme_sessions."):
                    found.add(alias.name.split(".")[1])
                    # Without ``as``, this also binds the package name itself.
                    if alias.asname is None:
                        package_names.add("gptme_sessions")
                elif alias.name == "gptme_sessions":
                    package_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Call) and _is_import_module(node.func, loaders):
            found.add(_import_module_target(module, node))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in package_names
        ):
            found.add(reexports.get(node.attr, node.attr))
    return {name for name in found if (PKG / f"{name}.py").exists()}


def _is_import_module(func: ast.expr, loaders: set[str]) -> bool:
    """``importlib.import_module`` or a name bound to it (``loaders``)."""
    if isinstance(func, ast.Attribute):
        return func.attr == "import_module"
    return isinstance(func, ast.Name) and func.id in loaders


def _import_module_target(module: str, call: ast.Call) -> str:
    """The sibling an ``import_module`` call names; refuse what can't be resolved."""
    arg = call.args[0] if call.args else None
    if arg is None:
        arg = next((kw.value for kw in call.keywords if kw.arg == "name"), None)
    assert isinstance(arg, ast.Constant) and isinstance(
        arg.value, str
    ), f"{module}.py: import_module with a non-literal name cannot be checked"
    name = arg.value
    assert not name.startswith(".."), f"{module}.py: unsupported import_module({name!r})"
    if name.startswith("gptme_sessions."):
        return name.split(".")[1]
    if name.startswith("."):
        return name[1:].split(".")[0]
    return ""


def _closure(start: set[str]) -> dict[str, str]:
    """Every package module reachable from ``start``, mapped to one importer."""
    reached: dict[str, str] = {name: name for name in start}
    queue = list(start)
    while queue:
        module = queue.pop()
        for dep in _package_imports(module):
            if dep not in reached:
                reached[dep] = module
                queue.append(dep)
    return reached


def test_forbidden_covers_documented_write_side() -> None:
    readme = (PKG.parents[1] / "README.md").read_text()
    write_side = readme.split("**Records, analytics and run-loop ops (write).**", 1)[1]
    write_side = write_side.split("Every command that writes lives", 1)[0]
    documented = set(re.findall(r"`([a-z_]+)`", write_side))
    assert documented <= FORBIDDEN, f"unguarded write-side modules: {documented - FORBIDDEN}"


def test_transcript_layer_modules_exist() -> None:
    missing = sorted(m for m in TRANSCRIPT_LAYER if not (PKG / f"{m}.py").exists())
    assert not missing, f"stale TRANSCRIPT_LAYER entries: {missing}"


def test_transcript_layer_does_not_import_ledger_or_analytics() -> None:
    reached = _closure(TRANSCRIPT_LAYER)
    leaks = {name: reached[name] for name in FORBIDDEN if name in reached}
    assert (
        not leaks
    ), f"transcript layer reaches ledger/analytics modules (module: importer): {leaks}"


def test_closure_detects_a_forbidden_edge(tmp_path, monkeypatch) -> None:
    """Guard the guard: a layer module importing signals must be reported."""
    (tmp_path / "a.py").write_text("def f():\n    from .signals import x\n")
    (tmp_path / "signals.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert "signals" in _closure({"a"})


def test_closure_detects_absolute_package_import(tmp_path, monkeypatch) -> None:
    """``from gptme_sessions import store`` (level 0, bare package) is an edge too."""
    (tmp_path / "a.py").write_text("from gptme_sessions import store, trajectory\n")
    (tmp_path / "store.py").write_text("")
    (tmp_path / "trajectory.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert {"store", "trajectory"} <= set(_closure({"a"}))


def test_closure_resolves_package_reexports(tmp_path, monkeypatch) -> None:
    """``from gptme_sessions import SessionStore`` reaches the module defining it."""
    (tmp_path / "__init__.py").write_text("from .store import SessionStore\n")
    (tmp_path / "a.py").write_text("from gptme_sessions import SessionStore\n")
    (tmp_path / "store.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert "store" in _closure({"a"})


def test_closure_resolves_relative_package_reexports(tmp_path, monkeypatch) -> None:
    """``from . import SessionStore`` is the relative spelling of the same edge."""
    (tmp_path / "__init__.py").write_text("from .store import SessionStore\n")
    (tmp_path / "a.py").write_text("from . import SessionStore\n")
    (tmp_path / "store.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert "store" in _closure({"a"})


def test_closure_detects_bare_package_import_attribute(tmp_path, monkeypatch) -> None:
    """``import gptme_sessions`` then ``gptme_sessions.signals`` is an edge."""
    (tmp_path / "__init__.py").write_text("from .store import SessionStore\n")
    (tmp_path / "a.py").write_text(
        "import gptme_sessions as gs\n"
        "def f():\n    gs.signals.extract()\n    return gs.SessionStore\n"
    )
    (tmp_path / "signals.py").write_text("")
    (tmp_path / "store.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert {"signals", "store"} <= set(_closure({"a"}))


def test_closure_detects_literal_import_module(tmp_path, monkeypatch) -> None:
    """``import_module`` with a literal absolute or one-dot name is an edge."""
    (tmp_path / "a.py").write_text(
        "import importlib\n"
        "def f():\n"
        "    importlib.import_module('gptme_sessions.signals')\n"
        "    importlib.import_module('.store', __package__)\n"
    )
    (tmp_path / "signals.py").write_text("")
    (tmp_path / "store.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert {"signals", "store"} <= set(_closure({"a"}))


@pytest.mark.parametrize(
    "source",
    [
        # ``import a.b`` without ``as`` also binds the package name.
        "import gptme_sessions.transcript\ngptme_sessions.signals.extract()\n",
        "from importlib import import_module as load\nload('gptme_sessions.signals')\n",
        "from importlib import import_module\nimport_module('.signals', __package__)\n",
        "import importlib\nimportlib.import_module(name='gptme_sessions.signals')\n",
    ],
)
def test_closure_detects_remaining_edge_spellings(tmp_path, monkeypatch, source) -> None:
    """Each of these reaches ``signals`` and must be reported as an edge."""
    (tmp_path / "a.py").write_text(source)
    (tmp_path / "transcript.py").write_text("")
    (tmp_path / "signals.py").write_text("")
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    assert "signals" in _closure({"a"})


@pytest.mark.parametrize(
    "source",
    [
        "from ..signals import x\n",
        "import importlib\nimportlib.import_module(name)\n",
    ],
)
def test_closure_refuses_unresolvable_imports(tmp_path, monkeypatch, source) -> None:
    """Spellings the static graph cannot resolve fail loudly instead of dropping the edge."""
    (tmp_path / "a.py").write_text(source)
    monkeypatch.setitem(globals(), "PKG", tmp_path)
    with pytest.raises(AssertionError):
        _closure({"a"})

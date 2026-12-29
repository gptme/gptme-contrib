"""Importing the transcript reader must not load the ledger or analytics.

gptme core vendors ``gptme_sessions`` and the session adapters depend on it only
to read transcripts. ``test_transcript_layer_imports`` checks the reader modules
statically; these tests check the package ``__init__`` at runtime, which is what
lets the records side move to its own package (gptme/gptme-contrib#3328).
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import gptme_sessions
import pytest

PKG = Path(gptme_sessions.__file__).parent

# Every module outside the reader is refused, as if it were not installed.
_READER_ONLY = """
import importlib, importlib.abc, pathlib, sys

allowed = {allowed!r}

class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.startswith("gptme_sessions.") and name.split(".")[1] not in allowed:
            raise ModuleNotFoundError(name)

sys.meta_path.insert(0, Refuse())
"""


def _reader_modules() -> set[str]:
    """``TRANSCRIPT_LAYER`` from the static guard (plus the alias), so the lists cannot drift."""
    tree = ast.parse((Path(__file__).parent / "test_transcript_layer_imports.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "TRANSCRIPT_LAYER":
            layer: set[str] = ast.literal_eval(node.value)
            # The package init installs the moved-module alias; it imports nothing itself.
            return layer | {"_moved"}
    raise AssertionError("TRANSCRIPT_LAYER not found")


def _run(code: str) -> None:
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_reader_loads_with_every_other_module_absent() -> None:
    reader = _reader_modules()
    _run(
        _READER_ONLY.format(allowed=reader)
        + f"for name in {sorted(reader)!r}:\n"
        + "    importlib.import_module('gptme_sessions.' + name)\n"
        # The names gptme core and the adapters import.
        + "from gptme_sessions import discover_cc_sessions, read_transcript, session_index\n"
        + "from gptme_sessions import detect_format, extract_usage_pi\n"
    )


def test_lazy_table_matches_type_checking_imports() -> None:
    tree = ast.parse((PKG / "__init__.py").read_text())
    block = next(
        n for n in tree.body if isinstance(n, ast.If) and ast.unparse(n.test) == "TYPE_CHECKING"
    )
    declared = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in block.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert declared == gptme_sessions._LAZY_EXPORTS


@pytest.mark.parametrize("name", gptme_sessions.__all__)
def test_public_name_resolves(name: str) -> None:
    assert getattr(gptme_sessions, name) is not None
    assert name in dir(gptme_sessions)


def test_unknown_name_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        gptme_sessions.no_such_name
    with pytest.raises(ImportError):
        from gptme_sessions import no_such_name  # noqa: F401


@pytest.mark.parametrize(
    "first",
    [
        "from gptme_sessions import post_session",
        "import gptme_sessions.post_session",
        "from gptme_sessions.post_session import PostSessionResult",
        "from gptme_sessions import PostSessionResult",
        "import gptme_sessions.cli",
    ],
)
def test_post_session_is_the_function_whatever_is_imported_first(first: str) -> None:
    _run(
        f"{first}\n"
        "import inspect, gptme_sessions\n"
        "from gptme_sessions import post_session\n"
        "assert inspect.isfunction(post_session), post_session\n"
        "assert gptme_sessions.post_session is post_session\n"
    )


def test_submodules_stay_reachable_as_attributes() -> None:
    _run("import gptme_sessions\nassert gptme_sessions.store.SessionStore\n")


def test_every_lazy_module_resolves() -> None:
    _run(
        "import gptme_sessions\n"
        "for name in gptme_sessions._LAZY_MODULES:\n"
        "    assert getattr(gptme_sessions, name) is not None, name\n"
    )


@pytest.mark.parametrize("name", ["cli", "judge", "x.y", "store.SessionStore"])
def test_probing_another_name_imports_nothing(name: str) -> None:
    """``hasattr`` and ``getattr`` with a default must neither raise nor load a module."""
    _run(
        "import sys, gptme_sessions\n"
        "before = set(sys.modules)\n"
        f"assert getattr(gptme_sessions, {name!r}, None) is None\n"
        "assert set(sys.modules) == before, set(sys.modules) - before\n"
    )


def test_from_import_still_loads_any_submodule() -> None:
    _run("from gptme_sessions import judge\nassert judge.judge_session\n")

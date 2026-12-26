"""Python defs nested in compound statements are extracted (gptme/gptme-contrib#2356, C5)."""

import os
import time
from pathlib import Path

import pytest
from gptme_codegraph import core
from gptme_codegraph.core import (
    SqliteIndexCache,
    build_call_graph,
    build_cross_file_call_graph,
    build_index,
    build_repo_map,
    extract_symbols,
    lookup_index_entries,
)

SOURCE = """\
import sys

if sys.platform == "win32":
    def on_windows():
        pass
elif sys.platform == "darwin":
    def on_mac():
        pass
else:
    def on_other():
        pass

try:
    import fast
    def via_fast():
        pass
except ImportError:
    def via_fallback():
        pass
else:
    def try_else():
        pass
finally:
    def in_finally():
        pass

with open(__file__) as fh:
    class InWith:
        def method_in_with(self):
            if True:
                def not_a_symbol():
                    pass

for _ in range(1):
    def in_for():
        pass

while False:
    def in_while():
        pass

match sys.argv:
    case [_]:
        def in_case():
            pass

class Outer:
    if sys.version_info >= (3, 12):
        def conditional_method(self):
            pass
    else:
        def fallback_method(self):
            pass
"""


def test_defs_in_compound_statements_are_extracted(tmp_path: Path):
    path = tmp_path / "mod.py"
    path.write_text(SOURCE)
    by_name = {s.name: s for s in extract_symbols(path)}

    for name in (
        "on_windows",
        "on_mac",
        "on_other",
        "via_fast",
        "via_fallback",
        "try_else",
        "in_finally",
        "InWith",
        "in_for",
        "in_while",
        "in_case",
        "Outer",
    ):
        assert name in by_name, name
        assert by_name[name].parent_class is None, name

    assert by_name["method_in_with"].kind == "method"
    assert by_name["method_in_with"].parent_class == "InWith"
    for name in ("conditional_method", "fallback_method"):
        assert by_name[name].kind == "method", name
        assert by_name[name].parent_class == "Outer", name

    # Function bodies stay opaque, as before: nested helpers are not symbols.
    assert "not_a_symbol" not in by_name


BRANCHES = """\
try:
    def run():
        fast()
except ImportError:
    def run():
        slow()

def fast():
    pass

def slow():
    pass

class A:
    def log(self):
        fast()

class B:
    def log(self):
        slow()
"""


@pytest.mark.parametrize("cross_file", [False, True])
def test_calls_from_every_branch_definition_are_kept(tmp_path: Path, cross_file: bool):
    path = tmp_path / "mod.py"
    path.write_text(BRANCHES)
    if cross_file:
        callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
        prefix = "mod::"
    else:
        callees, _ = build_call_graph(extract_symbols(path))
        prefix = "::"
    key = f"{prefix}run"

    assert {c.rpartition("::")[2] for c in callees[key]} == {"fast", "slow"}
    # Same-named methods of different classes are not redefinitions of each
    # other: each keeps its own node with only its own call.
    assert callees[f"{prefix}A.log"] == {f"{prefix}fast"}
    assert callees[f"{prefix}B.log"] == {f"{prefix}slow"}


def test_a_fallback_defined_twice_is_one_symbol_in_the_index_and_repo_map(
    tmp_path: Path,
):
    (tmp_path / "mod.py").write_text(BRANCHES)

    entries = lookup_index_entries(build_index(tmp_path), "run")
    assert len(entries) == 1

    repo_map = build_repo_map(tmp_path)
    (file_info,) = repo_map["files"]  # type: ignore[misc]
    names = [e["name"] for e in file_info["outline"]]  # type: ignore[index]
    assert names.count("run") == 1


def test_overload_stubs_and_implementation_stay_separate(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "from typing import overload\n\n"
        "@overload\ndef f(x: int) -> int: ...\n\n"
        "def f(x):\n    return x\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "f")) == 2


def test_methods_of_a_class_defined_in_both_branches_are_listed_once(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "try:\n    class C:\n        def m(self): ...\n"
        "except ImportError:\n    class C:\n        def m(self): ...\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "m")) == 1
    assert len(lookup_index_entries(build_index(tmp_path), "C")) == 1


def test_parse_json_has_no_internal_flags(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "try:\n    def f(): ...\nexcept Exception:\n    pass\n"
    )
    assert "in_branch" not in core._symbol_dict(extract_symbols(tmp_path / "mod.py")[0])


def test_property_setter_in_a_conditional_class_is_kept(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "if True:\n    class C:\n"
        "        @property\n        def x(self): ...\n"
        "        @x.setter\n        def x(self, v): ...\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "x")) == 2


def test_plain_redefinition_replaces_the_calls_of_the_first(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "def old(): pass\ndef new(): pass\n"
        "def run():\n    old()\n"
        "def run():\n    new()\n"
    )
    callees, callers = build_call_graph(extract_symbols(tmp_path / "mod.py"))
    assert callees["::run"] == {"::new"}
    assert "::run" not in callers["::old"]


def test_import_next_to_a_conditional_def_resolves_the_call(tmp_path: Path):
    (tmp_path / "alpha.py").write_text("def helper(): pass\n")
    (tmp_path / "zeta.py").write_text("def helper(): pass\n")
    (tmp_path / "mod.py").write_text(
        "if True:\n    from zeta import helper\n    def run():\n        helper()\n"
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["mod::run"] == {"zeta::helper"}


def test_overloads_under_one_branch_and_methods_of_branch_classes(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "from typing import TYPE_CHECKING, overload\n"
        "if TYPE_CHECKING:\n"
        "    @overload\n    def f(x: int) -> int: ...\n"
        "    @overload\n    def f(x: str) -> str: ...\n"
        "def fast(): pass\ndef slow(): pass\n"
        "if True:\n    class C:\n        def m(self):\n            fast()\n"
        "else:\n    class C:\n        def m(self):\n            slow()\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "f")) == 2
    callees, _ = build_call_graph(extract_symbols(tmp_path / "mod.py"))
    assert callees["::C.m"] == {"::fast", "::slow"}


def test_java_overloads_keep_each_overloads_calls(tmp_path: Path):
    (tmp_path / "A.java").write_text(
        "class A {\n  void f(int x) { first(); }\n  void f(String s) { second(); }\n"
        "  void first() {}\n  void second() {}\n}\n"
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["A::A.f"] == {"A::A.first", "A::A.second"}


def test_defs_in_separate_statements_that_all_run_are_not_alternatives(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "with first:\n    def f(): ...\nwith second:\n    def f(): ...\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "f")) == 2


def test_an_unconditional_import_wins_over_a_conditional_one(tmp_path: Path):
    (tmp_path / "alpha.py").write_text("def helper(): pass\n")
    (tmp_path / "zeta.py").write_text("def helper(): pass\n")
    (tmp_path / "mod.py").write_text(
        "if TYPE_CHECKING:\n    from alpha import helper\n"
        "from zeta import helper\ndef run():\n    helper()\n"
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["mod::run"] == {"zeta::helper"}


def test_overloads_in_other_languages_keep_every_definition(tmp_path: Path):
    (tmp_path / "A.java").write_text(
        "class A {\n  void f(int x) {}\n  void f(String s) {}\n}\n"
    )
    assert len(lookup_index_entries(build_index(tmp_path), "f")) == 2


def test_index_cached_by_previous_extractor_is_discarded(tmp_path: Path, monkeypatch):
    """Schema 5 was the last one without the conditional defs: never serve it."""
    monkeypatch.setattr(core, "_CODEGRAPH_STATE_DIR", tmp_path / "state")
    project = tmp_path / "project"
    project.mkdir()
    source = project / "mod.py"
    source.write_text("def plain():\n    pass\n")
    # Outside the racily-clean window, so only the schema decides freshness.
    os.utime(source, (time.time() - 60, time.time() - 60))
    old = SqliteIndexCache(str(project))
    monkeypatch.setattr(old, "SCHEMA_VERSION", 5)
    old.save(build_index(project))
    old.close()

    same = SqliteIndexCache(str(project))
    same_loaded = same.load()
    same.close()
    assert same_loaded is None

    current = SqliteIndexCache(str(project))
    current.save(build_index(project))
    current.close()
    fresh = SqliteIndexCache(str(project))
    fresh_loaded = fresh.load()
    fresh.close()
    # Control: the same file is served once saved with the current schema.
    assert fresh_loaded is not None and fresh_loaded.has("plain")

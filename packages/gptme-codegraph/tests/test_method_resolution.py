"""Class-method resolution in the CLI and MCP server (gptme-contrib#2374).

Methods are graph keys of the form ``module::Class.method``. Both the bare
method name (``start``) and the qualified ID (``app::Server.start``) must
resolve for ``impact``, ``callees`` and ``deps``, in the CLI and over MCP.
"""

import json
import sys
from pathlib import Path

import pytest
from gptme_codegraph.core import (
    _resolve_graph_keys,
    _split_symbol_ref,
    build_call_graph,
    build_cross_file_call_graph,
    build_index,
    find_symbol,
    lookup_index_entries,
    main,
    parse_file,
)

pytest.importorskip("tree_sitter_python")


@pytest.fixture
def method_project(tmp_path: Path) -> Path:
    """The two-file fixture from the issue: a class method calling across files."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text(
        "from util import helper, retry_with_backoff\n"
        "\n"
        "class Server:\n"
        "    def start(self):\n"
        "        helper()\n"
        "        return self.listen()\n"
        "\n"
        "    def listen(self):\n"
        "        return retry_with_backoff(3)\n"
    )
    (src / "util.py").write_text(
        "def helper(): return leaf()\n"
        "def leaf(): return 1\n"
        "def retry_with_backoff(n):\n"
        "    for i in range(n): helper()\n"
    )
    return src


def _cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    src: Path,
    *argv: str,
) -> dict:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-codegraph",
            str(src / "app.py"),
            "--directory",
            str(src),
            *argv,
            "--json",
        ],
    )
    main()
    return json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# Resolution helpers
# ---------------------------------------------------------------------------


def test_split_symbol_ref():
    assert _split_symbol_ref("app::Server.start") == ("app", "Server", "start")
    assert _split_symbol_ref("Server.start") == (None, "Server", "start")
    assert _split_symbol_ref("::helper") == ("", None, "helper")
    assert _split_symbol_ref("helper") == (None, None, "helper")


def test_resolve_graph_keys_methods():
    graph = {
        "app::Server.start": {"util::helper"},
        "util::helper": set(),
    }
    assert _resolve_graph_keys("app::Server.start", graph) == ["app::Server.start"]
    assert _resolve_graph_keys("Server.start", graph) == ["app::Server.start"]
    # A bare method name finds the ``Class.method`` key.
    assert _resolve_graph_keys("start", graph) == ["app::Server.start"]
    # A longer module path than the key has does not match.
    assert _resolve_graph_keys("src.app::Server.start", graph) == []
    assert _resolve_graph_keys("::helper", graph) == ["util::helper"]
    assert _resolve_graph_keys("other::Server.start", graph) == []
    assert _resolve_graph_keys("app::Client.start", graph) == []


def test_resolve_graph_keys_bare_name_denotes_every_definition():
    graph = {"app::Server.start": set(), "util::start": set(), "util::restart": set()}
    assert _resolve_graph_keys("start", graph) == ["app::Server.start", "util::start"]
    # A more exact reference still means one definition.
    assert _resolve_graph_keys("util::start", graph) == ["util::start"]
    assert _resolve_graph_keys("Server.start", graph) == ["app::Server.start"]


def test_resolve_graph_keys_module_suffix():
    graph = {"src.app::Server.start": set()}
    assert _resolve_graph_keys("app::Server.start", graph) == ["src.app::Server.start"]


def test_lookup_index_entries_qualified(method_project: Path):
    index = build_index(method_project)
    (entry,) = lookup_index_entries(index, "app::Server.start")
    assert (entry.name, entry.parent_class) == ("start", "Server")
    assert lookup_index_entries(index, "Server.start") == [entry]
    assert lookup_index_entries(index, "start") == [entry]
    assert len(lookup_index_entries(index, "util::helper")) == 1
    assert lookup_index_entries(index, "nope::Server.start") == []
    assert lookup_index_entries(index, "app::Client.start") == []
    # ``module::name`` is a top-level qualified ID; it does not match methods.
    assert lookup_index_entries(index, "app::start") == []


def test_find_symbol_qualified(method_project: Path):
    symbols = parse_file(method_project / "app.py").symbols
    found = find_symbol(symbols, "Server.start")
    assert found is not None and found.parent_class == "Server"
    assert find_symbol(symbols, "app::Server.listen") is not None
    assert find_symbol(symbols, "Client.start") is None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["app::Server.start", "Server.start", "start"])
def test_cli_callees_and_deps_on_method(method_project, monkeypatch, capsys, name):
    out = _cli(monkeypatch, capsys, method_project, "callees", name)
    assert out["callees"] == ["app::Server.listen", "util::helper"]
    out = _cli(monkeypatch, capsys, method_project, "deps", name)
    assert out["deps"] == {
        "depth_0": ["app::Server.start"],
        "depth_1": ["app::Server.listen", "util::helper"],
        "depth_2": ["util::leaf", "util::retry_with_backoff"],
    }


@pytest.mark.parametrize("name", ["app::Server.listen", "Server.listen", "listen"])
def test_cli_impact_on_method(method_project, monkeypatch, capsys, name):
    # The README's headline example used to exit with "Symbol not found".
    out = _cli(monkeypatch, capsys, method_project, "impact", name)
    assert out["impact_radius"] == {
        "depth_0": ["app::Server.listen"],
        "depth_1": ["app::Server.start"],
    }


def test_cli_impact_reaches_method_callers(method_project, monkeypatch, capsys):
    out = _cli(monkeypatch, capsys, method_project, "impact", "util::helper")
    assert out["impact_radius"]["depth_1"] == [
        "app::Server.start",
        "util::retry_with_backoff",
    ]
    assert out["impact_radius"]["depth_2"] == ["app::Server.listen"]


def test_cli_def_qualified_method(method_project, monkeypatch, capsys):
    out = _cli(monkeypatch, capsys, method_project, "def", "app::Server.start")
    assert out["name"] == "start"
    assert out["parent_class"] == "Server"


def test_cli_unknown_qualified_method_not_found(method_project, monkeypatch, capsys):
    with pytest.raises(SystemExit, match="Symbol not found"):
        _cli(monkeypatch, capsys, method_project, "impact", "nope::Server.start")


def test_cli_qualified_callees_are_not_external(method_project, monkeypatch, capsys):
    # Text output resolves qualified graph keys back to their definitions.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gptme-codegraph",
            str(method_project / "app.py"),
            "--directory",
            str(method_project),
            "callees",
            "retry_with_backoff",
        ],
    )
    main()
    out = capsys.readouterr().out
    assert "util::helper()" in out
    assert "(external)" not in out


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp(monkeypatch):
    mod = pytest.importorskip("gptme_codegraph.mcp_server")
    monkeypatch.setattr(mod, "_index_cache", {})
    return mod


@pytest.mark.parametrize("name", ["app::Server.start", "Server.start", "start"])
def test_mcp_impact_on_method_without_callers(mcp, method_project, name):
    out = json.loads(mcp.codegraph_impact(name=name, directory=str(method_project)))
    assert "error" not in out
    assert out["defined_in"] == [str(method_project / "app.py")]


@pytest.mark.parametrize("name", ["app::Server.start", "Server.start", "start"])
def test_mcp_callees_and_blast_on_method(mcp, method_project, name):
    out = json.loads(mcp.codegraph_callees(name=name, directory=str(method_project)))
    assert out["callees"] == ["app::Server.listen", "util::helper"]
    out = json.loads(mcp.codegraph_blast(name=name, directory=str(method_project)))
    assert out["depth_breakdown"]["depth_0"] == ["app::Server.start"]
    assert out["depth_breakdown"]["depth_2"] == [
        "util::leaf",
        "util::retry_with_backoff",
    ]


def test_mcp_graph_keys_relative_to_relative_directory(
    mcp, method_project, monkeypatch
):
    # A relative directory must not leak the absolute path into graph keys.
    monkeypatch.chdir(method_project.parent)
    out = json.loads(mcp.codegraph_callers(name="helper", directory="src"))
    assert out["callers"] == ["app::Server.start", "util::retry_with_backoff"]
    assert out["search_directory"] == "src"


def test_mcp_def_qualified_method(mcp, method_project):
    out = json.loads(
        mcp.codegraph_def(name="app::Server.start", directory=str(method_project))
    )
    assert out["found"] is True
    assert out["matches"][0]["parent_class"] == "Server"
    out = json.loads(
        mcp.codegraph_def(name="Server.start", filepath=str(method_project / "app.py"))
    )
    assert out["found"] is True


def test_mcp_unknown_qualified_method(mcp, method_project):
    out = json.loads(
        mcp.codegraph_impact(name="nope::Server.start", directory=str(method_project))
    )
    assert "not found" in out["error"]


# ---------------------------------------------------------------------------
# Callers are complete: bare names and calls on the own instance
# ---------------------------------------------------------------------------


@pytest.fixture
def same_name_project(tmp_path: Path) -> Path:
    """``load`` is defined in two files, and each definition has its own caller."""
    (tmp_path / "app.py").write_text(
        "def load(): return leaf()\ndef leaf(): return 1\ndef first(): return load()\n"
    )
    (tmp_path / "other.py").write_text(
        "def load(): return twig()\ndef twig(): return 1\ndef second(): return load()\n"
    )
    return tmp_path


def test_cli_bare_name_covers_every_definition(
    monkeypatch, capsys, same_name_project: Path
):
    def ask(command: str, name: str = "load") -> dict:
        return _cli(monkeypatch, capsys, same_name_project, command, name)

    both = ["app::first", "other::second"]
    assert ask("callers")["callers"] == both
    assert ask("refs")["references"] == both
    assert ask("callees")["callees"] == ["app::leaf", "other::twig"]
    assert ask("impact")["impact_radius"] == {
        "depth_0": ["app::load", "other::load"],
        "depth_1": both,
    }
    assert ask("deps")["deps"]["depth_1"] == ["app::leaf", "other::twig"]
    # A qualified ID still asks about one definition.
    assert ask("callers", "app::load")["callers"] == ["app::first"]


def test_mcp_bare_name_covers_every_definition(same_name_project: Path):
    pytest.importorskip("mcp")
    from gptme_codegraph import mcp_server

    directory = str(same_name_project)
    both = ["app::first", "other::second"]
    callers = json.loads(mcp_server.codegraph_callers("load", directory=directory))
    assert callers["callers"] == both
    impact = json.loads(mcp_server.codegraph_impact("load", directory=directory))
    assert impact["depth_breakdown"]["depth_1"] == both
    callees = json.loads(mcp_server.codegraph_callees("load", directory=directory))
    assert callees["callees"] == ["app::leaf", "other::twig"]
    deps = json.loads(mcp_server.codegraph_blast("load", directory=directory))
    assert deps["depth_breakdown"]["depth_1"] == ["app::leaf", "other::twig"]


OWN_CALLS = {
    "py": "class A:\n    def run(self): return self.step()\n    def step(self): return 1\n",
    "ts": "class A { run() { return this.step(); } step() { return 1; } }\n",
    "kt": "class A {\n fun run(): Int { return this.step() }\n fun step(): Int { return 1 }\n}\n",
    "cs": "class A { int run() { return this.step(); } int step() { return 1; } }\n",
    "cpp": "class A { int run() { return this->step(); } int step() { return 1; } };\n",
    "rs": "struct A;\nimpl A { fn run(&self) -> i32 { self.step() } fn step(&self) -> i32 { 1 } }\n",
    "go": "package a\ntype A struct{}\nfunc (x *A) run() int { return x.step() }\nfunc (x *A) step() int { return 1 }\n",
}


@pytest.mark.parametrize("suffix", OWN_CALLS)
def test_call_on_own_instance_is_a_caller(tmp_path: Path, suffix: str):
    source = tmp_path / f"mod.{suffix}"
    source.write_text(OWN_CALLS[suffix])
    symbols = parse_file(source).symbols
    if not symbols:
        pytest.skip(f"no grammar for .{suffix}")
    _, callers = build_call_graph(symbols)
    assert callers["::A.step"] == {"::A.run"}
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callers["mod::A.step"] == {"mod::A.run"}


def test_own_call_stays_in_its_class(tmp_path: Path):
    """An inherited method, or ``self`` outside a class, gets no guessed caller."""
    (tmp_path / "mod.py").write_text(
        "class Other:\n"
        "    def step(self): return 1\n"
        "class A(Base):\n"
        "    def run(self): return self.step()\n"
        "def loose(self): return self.step()\n"
    )
    _, callers = build_call_graph(parse_file(tmp_path / "mod.py").symbols)
    assert not callers.get("::Other.step")
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert not callers.get("mod::Other.step")


def test_full_id_lists_only_its_own_definition(
    monkeypatch, capsys, same_name_project: Path
):
    nested = same_name_project / "sub"
    nested.mkdir()
    (nested / "app.py").write_text("def load(): return 3\n")
    out = _cli(monkeypatch, capsys, same_name_project, "callers", "app::load")
    assert out["callers"] == ["app::first"]
    assert [d["file"] for d in out["definitions"]] == [
        str(same_name_project / "app.py")
    ]


def test_mcp_impact_names_every_definition_without_callers(mcp, tmp_path: Path):
    for name in ("app", "other"):
        (tmp_path / f"{name}.py").write_text("def load(): return 1\n")
    out = json.loads(mcp.codegraph_impact("load", directory=str(tmp_path)))
    assert out["depth_breakdown"] == {"depth_0": ["app::load", "other::load"]}
    assert out["total_affected"] == 2
    assert "No cross-file callers" in out["note"]


# ---------------------------------------------------------------------------
# Import targets: absolute stdlib imports and renamed re-exports (#4518)
# ---------------------------------------------------------------------------


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def _ask(monkeypatch, capsys, root: Path, file: str, *argv: str) -> dict:
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        sys, "argv", ["gptme-codegraph", file, "--directory", ".", *argv, "--json"]
    )
    main()
    return json.loads(capsys.readouterr().out)


def _callers_everywhere(monkeypatch, capsys, root: Path, file: str, name: str):
    """The callers and impact depth 1 of ``name``, from the CLI and from MCP."""
    cli_callers = _ask(monkeypatch, capsys, root, file, "callers", name)["callers"]
    cli_impact = _ask(monkeypatch, capsys, root, file, "impact", name)
    mcp = pytest.importorskip("gptme_codegraph.mcp_server")
    monkeypatch.setattr(mcp, "_index_cache", {})
    mcp_callers = json.loads(mcp.codegraph_callers(name, directory=str(root)))
    mcp_impact = json.loads(mcp.codegraph_impact(name, directory=str(root)))
    found = {
        "cli callers": cli_callers,
        "cli impact": cli_impact["impact_radius"].get("depth_1", []),
        "mcp callers": mcp_callers["callers"],
        "mcp impact": mcp_impact["depth_breakdown"].get("depth_1", []),
    }
    return found


# A nested module named like the standard library, and a call through the
# standard library's module from a file outside that module's directory.
NESTED_STDLIB = {
    "json": (
        {
            "formats/json.py": "def loads(s): return s\n",
            "other.py": "import json\ndef f(s): return json.loads(s)\n",
        },
        "formats/json.py",
        "formats.json::loads",
    ),
    "logging": (
        {
            "util/logging.py": "def getLogger(name): return name\n",
            "other.py": "import logging\ndef f(): return logging.getLogger('x')\n",
        },
        "util/logging.py",
        "util.logging::getLogger",
    ),
    "types": (
        {
            "mylib/types.py": "def SimpleNamespace(): return 1\n",
            "other.py": "from types import SimpleNamespace\n"
            "def f(): return SimpleNamespace()\n",
        },
        "mylib/types.py",
        "mylib.types::SimpleNamespace",
    ),
    "queue": (
        {
            "jobs/queue.py": "def Queue(): return 1\n",
            "other.py": "import queue\ndef f(): return queue.Queue()\n",
        },
        "jobs/queue.py",
        "jobs.queue::Queue",
    ),
    "package-sibling": (
        {
            "mypkg/__init__.py": "",
            "mypkg/logging.py": "def getLogger(name): return name\n",
            "mypkg/runner.py": "import logging\n"
            "def f(): return logging.getLogger('x')\n",
        },
        "mypkg/logging.py",
        "mypkg.logging::getLogger",
    ),
    "package-subpackage": (
        {
            "mypkg/__init__.py": "",
            "mypkg/json.py": "def loads(s): return s\n",
            "mypkg/sub/__init__.py": "",
            "mypkg/sub/mod.py": "import json\ndef f(s): return json.loads(s)\n",
        },
        "mypkg/json.py",
        "mypkg.json::loads",
    ),
    "email": (
        {
            "mail/email/__init__.py": "",
            "mail/email/utils.py": "def formatdate(): return 1\n",
            "other.py": "from email.utils import formatdate\n"
            "def f(): return formatdate()\n",
        },
        "mail/email/utils.py",
        "mail.email.utils::formatdate",
    ),
}


@pytest.mark.parametrize("module", NESTED_STDLIB)
def test_absolute_stdlib_import_is_not_a_nested_module(
    monkeypatch, capsys, tmp_path: Path, module: str
):
    files, file, name = NESTED_STDLIB[module]
    root = _write_files(tmp_path, files)
    found = _callers_everywhere(monkeypatch, capsys, root, file, name)
    assert found == dict.fromkeys(found, [])


@pytest.mark.parametrize(
    ("files", "file", "name", "caller"),
    [
        pytest.param(
            {
                "json.py": "def loads(s): return s\n",
                "other.py": "import json\ndef f(s): return json.loads(s)\n",
            },
            "json.py",
            "json::loads",
            "other::f",
            id="root-module",
        ),
        pytest.param(
            {
                "formats/json.py": "def loads(s): return s\n",
                "formats/other.py": "import json\ndef f(s): return json.loads(s)\n",
            },
            "formats/json.py",
            "formats.json::loads",
            "formats.other::f",
            id="script-directory",
        ),
        pytest.param(
            {
                "a/json.py": "def other(): return 1\n",
                "scripts/tool/json.py": "def loads(s): return s\n",
                "scripts/tool/main.py": "import json\ndef f(s): return json.loads(s)\n",
            },
            "scripts/tool/json.py",
            "scripts.tool.json::loads",
            "scripts.tool.main::f",
            id="shallower-unrelated-module",
        ),
        pytest.param(
            {
                "src/email/__init__.py": "",
                "src/email/utils.py": "def formatdate(): return 1\n",
                "src/app/main.py": "from email.utils import formatdate\n"
                "def f(): return formatdate()\n",
            },
            "src/email/utils.py",
            "src.email.utils::formatdate",
            "src.app.main::f",
            id="source-root-package",
        ),
    ],
)
def test_local_module_at_an_import_root_still_shadows_the_stdlib(
    monkeypatch, capsys, tmp_path: Path, files, file, name, caller
):
    root = _write_files(tmp_path, files)
    found = _callers_everywhere(monkeypatch, capsys, root, file, name)
    assert found == dict.fromkeys(found, [caller])


RENAMED_REEXPORT = {
    "aaa.py": "def read(): return 1\n",
    "pkg/core.py": "def load(): return 2\n",
    "pkg/__init__.py": "from .core import load as read\n",
    "use.py": "from pkg import read\ndef go(): return read()\n",
}


@pytest.mark.parametrize(
    "use",
    [
        RENAMED_REEXPORT["use.py"],
        "from pkg import read as r\ndef go(): return r()\n",
        "def go():\n    from pkg import read\n    return read()\n",
    ],
)
@pytest.mark.parametrize("unrelated", [True, False])
def test_renamed_reexport_beats_a_unique_unrelated_definition(
    monkeypatch, capsys, tmp_path: Path, use: str, unrelated: bool
):
    files = RENAMED_REEXPORT | {"use.py": use}
    if not unrelated:
        del files["aaa.py"]
    root = _write_files(tmp_path, files)
    found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "pkg.core::load")
    # Adding or removing ``aaa::read`` does not move the caller.
    assert found == dict.fromkeys(found, ["use::go"])
    if unrelated:
        found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "aaa::read")
        assert found == dict.fromkeys(found, [])


def test_definition_in_the_callers_own_file_beats_a_renamed_reexport(
    monkeypatch, capsys, tmp_path: Path
):
    use = "from pkg import read\ndef read(): return 3\ndef go(): return read()\n"
    files = RENAMED_REEXPORT | {"use.py": use}
    del files["aaa.py"]
    root = _write_files(tmp_path, files)
    found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "use::read")
    assert found == dict.fromkeys(found, ["use::go"])


@pytest.mark.parametrize("unrelated", [True, False])
def test_a_same_file_method_is_not_a_bare_call(
    monkeypatch, capsys, tmp_path: Path, unrelated: bool
):
    """A bare ``read()`` is the import, not the only method named ``read``.

    ``use.py`` is::

        from pkg import read
        class X:
            def read(self): return 3
        def go(): return read()

    and ``pkg`` re-exports ``core.load`` as ``read``. ``X.read`` is the file's
    only ``read`` until ``aaa.py`` exists. Either way ``go`` calls
    ``pkg.core::load``: a method is not the module binding, so an unrelated
    ``aaa::read`` must not be what moves the caller.
    """
    use = (
        "from pkg import read\n"
        "class X:\n"
        "    def read(self): return 3\n"
        "def go(): return read()\n"
    )
    files = RENAMED_REEXPORT | {"use.py": use}
    if not unrelated:
        del files["aaa.py"]
    root = _write_files(tmp_path, files)
    found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "pkg.core::load")
    assert found == dict.fromkeys(found, ["use::go"])
    found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "use::X.read")
    assert found == dict.fromkeys(found, [])
    if unrelated:
        found = _callers_everywhere(monkeypatch, capsys, root, "use.py", "aaa::read")
        assert found == dict.fromkeys(found, [])

"""Same-named symbols in different files must stay separate graph nodes (C4, gptme/gptme-contrib#2356)."""

from __future__ import annotations

from pathlib import Path

import pytest
from gptme_codegraph.core import (
    build_cross_file_call_graph,
    build_index,
    impact_radius,
)


def _write_two_modules(tmp_path: Path) -> None:
    for mod in ("alpha", "beta"):
        (tmp_path / f"{mod}.py").write_text(
            f"def helper():\n    return '{mod}'\n\n\ndef run():\n    return helper()\n"
        )


def test_same_named_callers_are_not_merged(tmp_path: Path):
    _write_two_modules(tmp_path)
    callees, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)

    assert "alpha::run" in callees
    assert "beta::run" in callees


def test_bare_call_resolves_to_same_file_definition(tmp_path: Path):
    _write_two_modules(tmp_path)
    callees, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)

    assert callees["alpha::run"] == {"alpha::helper"}
    assert callees["beta::run"] == {"beta::helper"}
    assert callers["alpha::helper"] == {"alpha::run"}
    assert callers["beta::helper"] == {"beta::run"}


def test_from_import_resolves_to_imported_module(tmp_path: Path):
    _write_two_modules(tmp_path)
    (tmp_path / "main.py").write_text(
        "from beta import helper\n\n\ndef go():\n    return helper()\n"
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)

    assert callees["main::go"] == {"beta::helper"}


def test_module_import_resolves_to_imported_module(tmp_path: Path):
    _write_two_modules(tmp_path)
    (tmp_path / "main.py").write_text(
        "import beta\n\n\ndef go():\n    return beta.helper()\n"
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)

    assert callees["main::go"] == {"beta::helper"}


def _graph(root: Path, files: dict[str, str]) -> dict[str, set[str]]:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    callees, _ = build_cross_file_call_graph(build_index(root), root)
    return callees


@pytest.mark.parametrize(
    ("distractor", "unrelated"),
    [("tools/pkg.py", "tools.pkg::load"), ("pkg.py", "pkg::load")],
)
@pytest.mark.parametrize("reexport", ["from .core import load", "from .core import *"])
@pytest.mark.parametrize(
    "use",
    [
        "from pkg import load\ndef go(): return load()\n",
        "from pkg import load as read\ndef go(): return read()\n",
        "import pkg\ndef go(): return pkg.load()\n",
    ],
)
def test_package_reexport_beats_an_unrelated_module_suffix(
    tmp_path: Path, reexport: str, use: str, distractor: str, unrelated: str
):
    graph = _graph(
        tmp_path,
        {
            "pkg/__init__.py": reexport + "\n",
            "pkg/core.py": "def load(): return 1\n",
            distractor: "def load(): return 2\n",
            "use.py": use,
        },
    )
    assert graph["use::go"] == {"pkg.core::load"}
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callers["pkg.core::load"] == {"use::go"}
    assert callers[unrelated] == set()
    assert impact_radius("pkg.core::load", callers)["depth_1"] == {"use::go"}


# Each import must pick ``beta``'s helper, which sorts after ``alpha``'s.
@pytest.mark.parametrize(
    ("grammar", "files", "caller", "callee"),
    [
        pytest.param(
            "typescript",
            {
                "alpha.ts": "export function helper() {}\n",
                "beta.ts": "export function helper() {}\n",
                "main.ts": "import { helper } from './beta';\n"
                "function go() { helper(); }\n",
            },
            "main::go",
            "beta::helper",
            id="ts-relative",
        ),
        pytest.param(
            "typescript",
            {
                "beta.ts": "export function helper() {}\n",
                "app/beta.ts": "export function helper() {}\n",
                "app/main.ts": "import { helper } from '../beta.js';\n"
                "function go() { helper(); }\n",
            },
            "app.main::go",
            "beta::helper",
            id="ts-parent-dir-with-js-extension",
        ),
        pytest.param(
            "typescript",
            {
                "alpha/index.ts": "export function helper() {}\n",
                "beta/index.ts": "export function helper() {}\n",
                "main.ts": "import * as b from './beta';\n"
                "function go() { b.helper(); }\n",
            },
            "main::go",
            "beta.index::helper",
            id="ts-namespace-directory-index",
        ),
        pytest.param(
            "typescript",
            {
                "lib/alpha.ts": "export function helper() {}\n",
                "lib/beta.ts": "export function helper() {}\n",
                "main.ts": "import { helper } from '@/lib/beta';\n"
                "function go() { helper(); }\n",
            },
            "main::go",
            "lib.beta::helper",
            id="ts-path-alias",
        ),
        pytest.param(
            "rust",
            {
                "src/alpha.rs": "pub fn helper() {}\n",
                "src/beta.rs": "pub fn helper() {}\n",
                "src/main.rs": "use crate::beta::helper;\nfn go() { helper(); }\n",
            },
            "src.main::go",
            "src.beta::helper",
            id="rust-use",
        ),
        pytest.param(
            "rust",
            {
                "src/alpha/mod.rs": "pub fn helper() {}\n",
                "src/beta/mod.rs": "pub fn helper() {}\n",
                "src/main.rs": "fn go() { crate::beta::helper(); }\n",
            },
            "src.main::go",
            "src.beta.mod::helper",
            id="rust-qualified-path",
        ),
        pytest.param(
            "go",
            {
                "alpha/util.go": "package alpha\n\nfunc Helper() {}\n",
                "beta/util.go": "package beta\n\nfunc Helper() {}\n",
                "main.go": 'package main\n\nimport "github.com/x/repo/beta"\n\n'
                "func run() { beta.Helper() }\n",
            },
            "main::run",
            "beta.util::Helper",
            id="go-package-directory",
        ),
        pytest.param(
            "python",
            {
                "beta.py": "def helper():\n    pass\n",
                "pkg/beta.py": "def helper():\n    pass\n",
                "pkg/main.py": "from .beta import helper\n\n\n"
                "def go():\n    helper()\n",
            },
            "pkg.main::go",
            "pkg.beta::helper",
            id="python-relative",
        ),
        pytest.param(
            "python",
            {
                "alpha.py": "def helper():\n    pass\n",
                "pkg/__init__.py": "",
                "pkg/beta.py": "def helper():\n    pass\n",
                "pkg/main.py": "from . import beta\n\n\n"
                "def go():\n    beta.helper()\n",
            },
            "pkg.main::go",
            "pkg.beta::helper",
            id="python-relative-submodule",
        ),
        pytest.param(
            "python",
            {
                "beta.py": "class Aaa:\n    def helper(self):\n        pass\n\n\n"
                "def helper():\n    pass\n",
                "main.py": "from beta import helper\n\n\ndef go():\n    helper()\n",
            },
            "main::go",
            "beta::helper",
            id="python-import-prefers-top-level",
        ),
        pytest.param(
            "python",
            {
                "pkg/__init__.py": "def helper():\n    pass\n",
                "pkg/alpha.py": "def helper():\n    pass\n",
                "main.py": "import pkg.alpha\n\n\ndef go():\n    pkg.helper()\n",
            },
            "main::go",
            "pkg::helper",
            id="python-package-attribute-with-submodule-import",
        ),
        pytest.param(
            "kotlin",
            {
                "com/x/alpha/Util.kt": "fun helper() {}\n",
                "com/x/beta/Util.kt": "fun helper() {}\n",
                "Main.kt": "import com.x.beta.helper\n\nfun go() { helper() }\n",
            },
            "Main::go",
            "com.x.beta.Util::helper",
            id="kotlin-package-directory",
        ),
        pytest.param(
            "rust",
            {
                "src/alpha.rs": "pub struct Foo;\nimpl Foo { pub fn new() {} }\n",
                "src/beta.rs": "pub struct Foo;\nimpl Foo { pub fn new() {} }\n",
                "src/main.rs": "use crate::beta::Foo;\nfn go() { Foo::new(); }\n",
            },
            "src.main::go",
            "src.beta::Foo.new",
            id="rust-imported-type",
        ),
    ],
)
def test_import_resolves_in_importer_language(
    tmp_path: Path,
    grammar: str,
    files: dict[str, str],
    caller: str,
    callee: str,
):
    pytest.importorskip(f"tree_sitter_{grammar}")
    assert _graph(tmp_path, files)[caller] == {callee}


def test_implicit_this_call_prefers_callers_class(tmp_path: Path):
    pytest.importorskip("tree_sitter_java")
    classes = "".join(
        f"class {name} {{ void validate() {{}} void process() {{ validate(); }} }}\n"
        for name in ("A", "B")
    )
    callees = _graph(tmp_path, {"Mod.java": classes})

    assert callees["Mod::A.process"] == {"Mod::A.validate"}
    assert callees["Mod::B.process"] == {"Mod::B.validate"}


def test_python_bare_call_in_method_prefers_top_level(tmp_path: Path):
    source = (
        "def validate():\n    pass\n\n\n"
        "class B:\n    def validate(self):\n        pass\n\n"
        "    def process(self):\n        validate()\n"
    )
    callees = _graph(tmp_path, {"mod.py": source})

    assert callees["mod::B.process"] == {"mod::validate"}


@pytest.mark.parametrize("generics", ["", "<T>"])
@pytest.mark.parametrize("path", ["Self::new", "B::new"])
def test_rust_type_path_resolves_to_that_type(tmp_path: Path, path: str, generics: str):
    pytest.importorskip("tree_sitter_rust")
    source = (
        "struct A;\nstruct B<T>(T);\nimpl A { fn new() {} }\n"
        f"impl{generics} B{generics} {{ fn new() {{}} fn make() {{ {path}(); }} }}\n"
    )
    callees = _graph(tmp_path, {"lib.rs": source})

    assert callees[f"lib::B{generics}.make"] == {f"lib::B{generics}.new"}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


# ``load`` is defined twice, and ``aaa`` sorts before ``pkg``: a call whose
# import cannot be followed ends up at ``aaa::load``.
TWO_LOADS = {
    "aaa.py": "def load():\n    return 1\n",
    "pkg/core.py": "def load():\n    return 2\n",
}


@pytest.mark.parametrize(
    ("init", "imported"),
    [
        ("from .core import load\n", "load"),
        # Passed on twice, and under another name.
        ("from .middle import read\n", "read"),
    ],
)
def test_reexported_name_resolves_to_its_definition(
    tmp_path: Path, init: str, imported: str
):
    _write(
        tmp_path,
        TWO_LOADS
        | {
            "pkg/__init__.py": init,
            "pkg/middle.py": "from .core import load as read\n",
            "use.py": f"from pkg import {imported}\ndef go():\n    return {imported}()\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::go"] == {"pkg.core::load"}


def test_circular_reexport_ends(tmp_path: Path):
    _write(
        tmp_path,
        TWO_LOADS
        | {
            "one.py": "from two import load\n",
            "two.py": "from one import load\n",
            "use.py": "from one import load\ndef go():\n    return load()\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert "use::go" in callees


def test_import_inside_a_function_counts_there_only(tmp_path: Path):
    _write(
        tmp_path,
        TWO_LOADS
        | {
            "pkg/__init__.py": "",
            "use.py": (
                "def one():\n    from pkg.core import load\n    return load()\n"
                "def two():\n    from aaa import load as l\n    return l()\n"
                "def three():\n    from pkg.core import load as l\n    return l()\n"
            ),
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::one"] == {"pkg.core::load"}
    assert callees["use::two"] == {"aaa::load"}
    assert callees["use::three"] == {"pkg.core::load"}


def test_import_names_a_function_not_a_method(tmp_path: Path):
    _write(
        tmp_path,
        {
            "core.py": "def size():\n    return 1\n",
            "message.py": (
                "from core import size\nclass Message:\n"
                "    def size(self):\n        return 1\n"
            ),
            "use.py": "from message import size\ndef go():\n    return size()\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::go"] == {"core::size"}


def test_indexed_package_imports_itself_by_full_name(tmp_path: Path):
    root = tmp_path / "app"
    _write(
        root,
        TWO_LOADS
        | {
            "__init__.py": "",
            "pkg/__init__.py": "",
            "use.py": "from app.pkg.core import load\ndef go():\n    return load()\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(root), root)
    assert callees["use::go"] == {"pkg.core::load"}


def test_standard_library_call_is_not_a_caller(tmp_path: Path):
    _write(
        tmp_path,
        {
            "codec.py": "def loads(s):\n    return s\n",
            "std.py": (
                "import json\nfrom json import loads\n"
                "def one():\n    return json.loads('1')\n"
                "def two():\n    return loads('1')\n"
            ),
            "own.py": "import codec\ndef three():\n    return codec.loads('1')\n",
        },
    )
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callers["codec::loads"] == {"own::three"}


def test_local_module_named_like_the_standard_library(tmp_path: Path):
    _write(
        tmp_path,
        {
            "token.py": "def loads(s):\n    return s\n",
            "use.py": "import token\ndef go():\n    return token.loads('1')\n",
        },
    )
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callers["token::loads"] == {"use::go"}


def test_import_in_a_nested_function_does_not_hide_the_module_import(tmp_path: Path):
    _write(
        tmp_path,
        TWO_LOADS
        | {
            "pkg/__init__.py": "",
            "use.py": (
                "from pkg.core import load\n"
                "def outer():\n"
                "    def inner():\n"
                "        from aaa import load\n"
                "        return load()\n"
                "    return load()\n"
            ),
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::outer"] == {"pkg.core::load"}


def test_rust_associated_function_stays_with_its_type(tmp_path: Path):
    pytest.importorskip("tree_sitter_rust")
    foo = "pub struct Foo;\nimpl Foo { pub fn new() -> i32 { 1 } }\n"
    bar = "pub struct Bar;\nimpl Bar { pub fn new() -> i32 { 2 } }\n"
    _write(
        tmp_path,
        {
            "src/alpha.rs": foo,
            "src/beta.rs": bar + foo + "pub fn new() -> i32 { 3 }\n",
            "src/main.rs": "use crate::beta::Foo;\nfn go() -> i32 { Foo::new() }\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["src.main::go"] == {"src.beta::Foo.new"}


def test_import_in_a_function_hides_the_module_import_for_dotted_calls(tmp_path: Path):
    _write(
        tmp_path,
        {
            "codec.py": "def loads(s):\n    return s\n",
            "pkg/__init__.py": "",
            "pkg/codec.py": "def loads(s):\n    return s\n",
            "use.py": (
                "import codec\n"
                "def one():\n    from pkg import codec\n    return codec.loads(1)\n"
                "def two():\n    return codec.loads(1)\n"
            ),
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::one"] == {"pkg.codec::loads"}
    assert callees["use::two"] == {"codec::loads"}


def test_plain_imports_of_one_package_do_not_hide_each_other(tmp_path: Path):
    _write(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/a.py": "def f():\n    return 1\n",
            "pkg/b.py": "def f():\n    return 2\n",
            "use.py": (
                "import pkg.a\n"
                "def go():\n    import pkg.b\n    return pkg.a.f() + pkg.b.f()\n"
            ),
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::go"] == {"pkg.a::f", "pkg.b::f"}


def test_impact_includes_definitions_without_callers(tmp_path: Path):
    _write(
        tmp_path,
        {
            "app.py": "def load():\n    return 1\n",
            "sub/app.py": "def load():\n    return 2\ndef first():\n    return load()\n",
        },
    )
    _, callers = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    both = {"app::load", "sub.app::load"}
    assert impact_radius("load", callers) == {
        "depth_0": both,
        "depth_1": {"sub.app::first"},
    }
    # The full ID of a function nobody calls is not taken for another module's.
    assert impact_radius("app::load", callers) == {"depth_0": {"app::load"}}


def test_own_function_replaces_an_imported_stdlib_one(tmp_path: Path):
    _write(
        tmp_path,
        {
            "codec.py": (
                "from json import loads\n"
                "def loads(s):\n    return s\n"
                "def parse(x):\n    return loads(x)\n"
                "def plain(x):\n    from json import loads\n    return loads(x)\n"
            ),
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["codec::parse"] == {"codec::loads"}
    assert not callees.get("codec::plain")


def test_star_import_passes_public_names_on(tmp_path: Path):
    _write(
        tmp_path,
        {
            "aaa.py": "def load():\n    return 1\n",
            "pkg/__init__.py": "from .core import *\n",
            "pkg/core.py": "def load():\n    return 2\n",
            "use.py": "from pkg import load\ndef go():\n    return load()\n",
        },
    )
    callees, _ = build_cross_file_call_graph(build_index(tmp_path), tmp_path)
    assert callees["use::go"] == {"pkg.core::load"}

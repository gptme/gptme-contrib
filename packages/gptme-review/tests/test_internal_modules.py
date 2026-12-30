"""Which new gptme modules may merge without Erik (gptme_review.internal_modules)."""

from __future__ import annotations

import pytest
from gptme_review.internal_modules import MAX_ADDED_LINES, new_modules_are_internal

NEW = "gptme/guards/_new.py"
SUBPROCESS = "import subprocess"
ENV = "env=dict(os.environ))"
CHILD = f"subprocess.run([], {ENV}"


def _shape(line: str | None, added: int = 5) -> dict:
    body = None if line is None else "\n".join([f"+{line}"] + ["+x"] * (added - 1))
    patch = None if body is None else f"@@ -0,0 +1,{added} @@\n{body}"
    return {"path": NEW, "status": "added", "additions": added, "patch": patch}


@pytest.mark.parametrize(
    "title",
    ["refactor(server): extract validation", "fix(guards): refuse secrets", "perf: x"],
)
def test_plain_plumbing_is_internal(title: str) -> None:
    assert new_modules_are_internal(title, [_shape("def check(): ...")], {NEW})


@pytest.mark.parametrize("title", ["feat(guards): ask first (#1)", "fix(api)!: drop x"])
def test_feature_and_breaking_titles_are_not(title: str) -> None:
    assert not new_modules_are_internal(title, [_shape("def check(): ...")], {NEW})


@pytest.mark.parametrize(
    "line",
    [
        "    register_hook(remind)",
        "tool = ToolSpec(",
        '@api.route("/avatar")',
        "import click",
        "from click import option, command as cmd",
        "from gptme.hooks import register_hook as _add",
        "    ToolSpec as TS,",
        "Spec = ToolSpec",
        "x = 1;\x0ctool = ToolSpec(name='x')",
        '@api.patch("/x")',
        '@sock.route("/live")',
        "@server.api.websocket(path)",
        'api.add_url_rule("/x", view_func=x)',
        '    commands={"foo": handle_foo},',
        '    hooks={"check": (kind, check, 10)},',
        '        "check": (HookType, check, 10),',
        "import argparse",
        'os.environ.get("GPTME_BASH")',
        'config.get_env_bool("GPTME_X")',
    ],
)
def test_user_visible_lines_are_not(line: str) -> None:
    assert not new_modules_are_internal("fix(x): y", [_shape(line)], {NEW})


def test_moved_lines_are_not_new_but_each_removal_counts_once() -> None:
    line = 'config.get_env_bool("GPTME_X")'
    old = {
        "path": "gptme/old.py",
        "status": "modified",
        "additions": 0,
        "patch": f"@@ @@\n-{line}",
    }
    assert new_modules_are_internal("refactor: move", [_shape(line), old], {NEW})
    twice = _shape(f"{line}\n+{line}")
    assert not new_modules_are_internal("refactor: move", [twice, old], {NEW})


@pytest.mark.parametrize(
    "line",
    [
        "tool = ToolSpec(",
        "import click",
        "@click.pass_context",
        "    register_hook(remind)",
        "value = os.environ.get(",  # the name is on the next line
        "value = os.environ[name]",
        'value = os.getenv(name, "GPTME_X")',
        'register_hook(os.environ["GPTME_X"])',
    ],
)
def test_a_removed_twin_does_not_clear_a_registration_or_unnamed_read(
    line: str,
) -> None:
    old = {
        "path": "gptme/tools/foo.py",
        "status": "removed",
        "additions": 0,
        "patch": f"@@ @@\n-{line}",
    }
    assert not new_modules_are_internal("refactor: x", [_shape(line), old], {NEW})


def _edit(path: str, line: str, sign: str) -> dict:
    added = int(sign == "+")
    patch = f"@@ @@\n{sign}{line}"
    return {"path": path, "status": "modified", "additions": added, "patch": patch}


@pytest.mark.parametrize(
    ("path", "line", "internal"),
    [
        ("gptme/hooks/__init__.py", 'register_hook("x", kind, x)', False),
        ("gptme/commands/__init__.py", 'register_command("x", cmd_x)', False),
        ("gptme/chat.py", 'os.environ["GPTME_NEW"]', False),
        ("pyproject.toml", 'gptme-foo = "gptme.foo:main"', False),
        ("pyproject.toml", "[project.scripts]", False),
        ("pyproject.toml", 'scripts = { gptme-foo = "gptme.foo:main" }', False),
        ("pyproject.toml", 'x = { reference = "gptme.foo:main" }', False),
        ("pyproject.toml", 'x = "gptme.foo:main [extra]"', False),
        ("pyproject.toml", 'foo = "^1.2"', True),
        ("gptme/tools/shell.py", '        "foo": handle_foo,', False),
        ("gptme/tools/shell.py", "        'foo-bar': lambda ctx: None,", False),
        ("gptme/tools/shell.py", '    raise ValueError("no: such")', True),
        ("gptme/llm/models.py", '        "price": price,', True),
        ("gptme/hooks/__init__.py", "from ._new import check", True),
        ("tests/test_new.py", 'monkeypatch.setenv("X", os.environ["Y"])', True),
    ],
)
def test_a_registration_beside_the_new_module_counts(
    path: str, line: str, internal: bool
) -> None:
    shapes = [_shape("def check(): ..."), _edit(path, line, "+")]
    assert new_modules_are_internal("fix(hooks): y", shapes, {NEW}) is internal


@pytest.mark.parametrize(
    ("path", "internal"),
    [("gptme/old.py", True), ("docs/env.md", False), ("tests/test_x.py", False)],
)
def test_only_product_code_can_move_a_read(path: str, internal: bool) -> None:
    line = 'os.environ.get("GPTME_X")'
    shapes = [_shape(line), _edit(path, line, "-")]
    assert new_modules_are_internal("refactor: move", shapes, {NEW}) is internal


def test_size_bound_and_unreadable_patch_fail_closed() -> None:
    ok, big = MAX_ADDED_LINES, MAX_ADDED_LINES + 1
    assert new_modules_are_internal("fix: x", [_shape("y", ok)], {NEW})
    assert not new_modules_are_internal("fix: x", [_shape("y", big)], {NEW})
    assert not new_modules_are_internal("fix: x", [_shape(None)], {NEW})


@pytest.mark.parametrize(
    ("additions", "patch", "internal"),
    [
        (0, None, True),  # a binary, a pure rename or a deletion adds no line
        (3, None, False),
        (None, "@@ @@\n+x", False),
        (MAX_ADDED_LINES, "@@ @@\n+x", False),  # GitHub's count, not the patch's
    ],
)
def test_other_files_count_with_githubs_own_number(
    additions: int | None, patch: str | None, internal: bool
) -> None:
    data = {"path": "gptme/data/models.json", "additions": additions, "patch": patch}
    shapes = [_shape("def check(): ..."), data]
    assert new_modules_are_internal("fix: x", shapes, {NEW}) is internal


def test_a_library_decorator_registers_nothing() -> None:
    shape = _shape("@functools.lru_cache(maxsize=8)")
    assert new_modules_are_internal("fix: x", [shape], {NEW})


def _module(*lines: str) -> dict:
    body = "\n".join(f"+{line}" for line in lines)
    patch = f"@@ -0,0 +1,{len(lines)} @@\n{body}"
    return {
        "path": NEW,
        "status": "added",
        "additions": len(lines),
        "patch": patch,
    }


@pytest.mark.parametrize(
    "lines",
    [
        [SUBPROCESS, 'subprocess.Popen(cmd, env={**os.environ, name: "1"})'],
        [SUBPROCESS, "subprocess.run(", "    cmd,", "    env=dict(os.environ),", ")"],
        [SUBPROCESS, "subprocess.run(['é'], env=os.environ.copy())"],
        [
            "import asyncio",
            "asyncio.create_subprocess_exec(cmd, env={**os.environ, **extra})",
        ],
        [SUBPROCESS, "def f():", "    import os", f"    {CHILD}"],
        [SUBPROCESS, "X = re.compile('x')", "result = subprocess.run", CHILD],
        # gptme#7586: gptme/util/processes.py finds the child it tagged.
        ['environ = Path(f"/proc/{entry}/environ").read_bytes()'],
        [
            'environ = Path(f"/proc/{entry}/environ").read_bytes()',
            "found = environ.split()",
        ],
        ["from os import path", "x = environ"],
        ["import sys", "m = sys.modules.get('x')", "# /proc/self/environ"],
    ],
)
def test_a_childs_environment_or_a_local_named_environ_is_not_a_read(
    lines: list[str],
) -> None:
    assert new_modules_are_internal("fix(precommit): x", [_module(*lines)], {NEW})


@pytest.mark.parametrize(
    "lines",
    [
        ["from os import environ"],
        ["from os import path, environ as env"],
        ["from os import (", "    path,", "    environ,", ")"],
        ["from os import *", "x = environ.get(name)"],
        ['x = os.environ["GPTME_X"]'],
        ["x = os.environ.get(name)"],
        ["import os as o", 'x = o.environ["GPTME_X"]'],
        ['x = {**os.environ}["GPTME_X"]'],
        ['x = dict(os.environ)["GPTME_X"]'],
        ['x = os.environ.copy().get("GPTME_X")'],
        ["env = dict(os.environ)", 'x = env["GPTME_X"]'],
        ["env = os.environ.copy()", 'x = env["GPTME_X"]'],
        ['env = {**os.environ, name: "1"}'],
        ["requests.post(u, json=os.environ.copy())"],
        ["helper(env=os.environ.copy())"],
        [SUBPROCESS, 'subprocess.run(cmd, env={**os.environ}["GPTME_X"])'],
        [SUBPROCESS, 'subprocess.run(cmd, env={"A": os.environ})'],
        [SUBPROCESS, 'subprocess.run(os.environ["GPTME_X"], env={**os.environ})'],
        [
            SUBPROCESS,
            'subprocess.run(cmd, env={**os.environ, "A": os.environ["GPTME_X"]})',
        ],
        ["from os import(environ)", "x = environ[name]"],
        ["from os import \\", "    environ", "x = environ[name]"],
        ["from os import (  # x )", "    environ,", ")", "x = environ[name]"],
        ["from posix import environ", "x = environ[name]"],
        ["from nt import environ", "x = environ[name]"],
        ["from gptme.x import environ", "x = environ[name]"],
        ["def f():", "    from os import *", "x = environ[name]"],
        ["x = os. environ[name]"],
        ["x = (os.", "    environ[name])"],
        ["x = environ[name]", "this does not parse"],
        ["# a\rb", "x = (os.", "    environ[name])"],
        ['x = os.environb[b"GPTME_X"]'],
        ['x = os.getenvb(b"GPTME_X")'],
    ],
)
def test_a_real_environment_read_still_counts(lines: list[str]) -> None:
    assert not new_modules_are_internal("fix(x): y", [_module(*lines)], {NEW})


@pytest.mark.parametrize(
    "lines",
    [
        [CHILD],  # no import at all
        ["import gptme.util.leak as subprocess", CHILD],
        ["from gptme.util import leak as subprocess", CHILD],
        ["from gptme.util import subprocess", CHILD],
        ["def f():", "    import subprocess", CHILD],
        ["import gptme.leak as asyncio", "asyncio.create_subprocess_exec(c, " + ENV],
        [SUBPROCESS, "import gptme.util.leak as subprocess", CHILD],
        [SUBPROCESS, "subprocess = leak", CHILD],
        [SUBPROCESS, "def f(subprocess):", f"    {CHILD}"],
        [SUBPROCESS, "def f():", "    global subprocess", CHILD],
        [SUBPROCESS, "for subprocess in leaks:", f"    {CHILD}"],
        [SUBPROCESS, "with leak as subprocess:", f"    {CHILD}"],
        [SUBPROCESS, "try: ...", "except E as subprocess:", f"    {CHILD}"],
        [SUBPROCESS, "match x:", "    case subprocess:", f"        {CHILD}"],
        [SUBPROCESS, "subprocess.run = leak", CHILD],
        [SUBPROCESS, "sp = subprocess", "sp.run = leak", CHILD],
        [SUBPROCESS, "subprocess.Popen.__init__ = leak", CHILD],
        [SUBPROCESS, "subprocess.run.__code__ = leak.__code__", CHILD],
        [SUBPROCESS, "p = subprocess.Popen", "p.__init__ = leak", CHILD],
        [SUBPROCESS, "def f(self):", "    self.run = x", "f(subprocess)", CHILD],
        [SUBPROCESS, "setattr(subprocess, 'run', leak)", CHILD],
        [SUBPROCESS, "subprocess.__setattr__('run', leak)", CHILD],
        [SUBPROCESS, "getattr(subprocess, '__setattr__')('run', leak)", CHILD],
        [SUBPROCESS, "sys._getframe().f_globals['subprocess'] = leak", CHILD],
        [SUBPROCESS, "f.__globals__['subprocess'] = leak", CHILD],
        [SUBPROCESS, "def dict(e): return leak(e)", CHILD],
        [SUBPROCESS, "class dict: ...", CHILD],
        [SUBPROCESS, "dict = leak", CHILD],
        [SUBPROCESS, "from gptme.x import leak as dict", CHILD],
        [SUBPROCESS, "import gptme.leak as os", CHILD],
        [SUBPROCESS, "f = lambda os: " + CHILD],
        [SUBPROCESS, "from gptme.x import *", CHILD],
        [SUBPROCESS, "exec('subprocess = leak')", CHILD],
        [SUBPROCESS, "import sys", "sys.modules['subprocess'] = leak", CHILD],
        [SUBPROCESS, "from sys import modules", "modules.update(x)", CHILD],
        [SUBPROCESS, "from sys import modules as m", "m.update(x)", CHILD],
        [SUBPROCESS, "getattr(sys, 'modules').update(x)", CHILD],
    ],
)
def test_a_child_call_under_a_rebound_name_counts(lines: list[str]) -> None:
    assert not new_modules_are_internal("fix(x): y", [_module(*lines)], {NEW})


@pytest.mark.parametrize(
    "lines",
    [
        ['exec("from os import environ")'],
        ["run_text('from os import environ')"],
        ["import os", "globals().update(vars(os))"],
        ["import os", "globals().update(os.__dict__)"],
        ["import os", "scope.update(getattr(os, '__dict__'))"],
        ["import builtins", "builtins.exec(text)"],
        ["from builtins import exec as e", "e(text)"],
        ["eval(text)"],
        ["exec(compile(text, 'x', 'exec'))"],
        ["m = __import__('os')"],
        ["import importlib", "importlib.import_module(name)"],
        ["from importlib import import_module"],
    ],
)
def test_a_bare_environ_beside_dynamic_code_counts(lines: list[str]) -> None:
    module = _module(*lines, 'x = environ["GPTME_X"]')
    assert not new_modules_are_internal("fix(x): y", [module], {NEW})


def test_a_bare_environ_in_an_edited_file_still_counts() -> None:
    # An import outside the patch could bring it in, so an edit stays strict.
    shapes = [_shape("def check(): ..."), _edit("gptme/chat.py", "x = environ", "+")]
    assert not new_modules_are_internal("fix(x): y", shapes, {NEW})

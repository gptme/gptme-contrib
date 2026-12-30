"""Tell an internal new gptme module apart from one a user can meet.

Erik, 2026-12-24: a gptme/gptme PR that only adds an internal file no longer
needs him. A feature or breaking title, a module that registers a tool, hook,
command or route, one that reads a new environment variable, and a change above
the size bound still do.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any

MAX_ADDED_LINES = 800

_INTERNAL_TITLE_RE = re.compile(
    r"^(?:fix|refactor|perf|test|chore)(?:\([^)]*\))?:", re.IGNORECASE
)
_SURFACE_RE = re.compile(
    r"\bToolSpec\(|\bHookSpec\b|\bregister\w*\(|\bdef register\b|@command\(|"
    # Under another name the call itself no longer shows.
    r"\bregister_\w+|\b(?:ToolSpec|register|command)\s+as\b|=\s*ToolSpec\b|"
    # A tool declares hooks and commands as entries of its ToolSpec.
    r"\bHookType\b|\b(?:hooks|commands)\s*(?::[^=]*)?=|[\"'](?:hooks|commands)[\"']|"
    r"@click\.|\b(?:import|from) (?:click|argparse|typer)\b|\bBlueprint\(|"
    # A decorator called on an object registers something: a route, a command.
    r"@(?!functools\.|contextlib\.|dataclasses\.)\w+(?:\.\w+)+\(|\badd_url_rule\b|"
    r"\benvironb?\b|\bgetenvb?\b|\bget_env\w*\("
)
# `"module:function"` in any TOML form, or a table of scripts or plugins.
_ENTRY_POINT_RE = re.compile(
    r"[\"'][\w.]+:[\w.]+(?:\s*\[[^\]]*\])?[\"']|\bscripts\b|entry-points|plugins"
)
_NAMED_ENTRY_RE = re.compile(r"""\s*[rf]?["'][^"']+["']\s*:""")
_NAMED_ENV_READ_RE = re.compile(
    r"\b(?:environ(?:\.get\(|\[)|getenv\(|get_env\w*\()\s*([\"'])\w+\1"
)

# A bare `environ` can be a local name or the `/proc/<pid>/environ` file.
_BARE_ENVIRON_RE = re.compile(r"(?<![.\w\"'])environ\b")
_CHILD_CALLS = {
    *(f"subprocess.{f}" for f in ("Popen", "run", "call", "check_call")),
    "subprocess.check_output",
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
}
# Bound here, or reached as `sys.modules`, these can make a child call another call.
_REPLACING_NAMES = {"dict", "os", "modules"}
# An import inside a string is no import to the parser.
_ENVIRON_IMPORT_TEXT_RE = re.compile(
    r"\bfrom\s+[\w.]+\s+import\b\s*(?:\([^)]*?|[^\n]*?)(?:\benviron\b|\*)"
)
# With one of these a module can bind or read a name that its text does not show.
_DYNAMIC_NAMES = {
    *("exec", "eval", "compile", "globals", "locals", "vars", "setattr"),
    *("__import__", "__builtins__"),
}
_DYNAMIC_MODULES = {"builtins", "importlib"}


def _lines(patch: str | None, sign: str) -> list[str]:
    return [
        line[1:]
        for line in (patch or "").split("\n")  # splitlines() also cuts at a form feed
        if line.startswith(sign) and not line.startswith(sign * 3)
    ]


def _copied_environ(value: ast.expr) -> list[ast.expr]:
    """The ``os.environ`` that ``value`` copies whole, if it is such a copy."""
    found: list[ast.expr] = []
    if isinstance(value, ast.Dict):
        found = [v for k, v in zip(value.keys, value.values) if k is None]
    elif isinstance(value, ast.Call) and ast.unparse(value.func) == "dict":
        found = value.args
    elif isinstance(value, ast.Call) and ast.unparse(value.func) == "os.environ.copy":
        assert isinstance(value.func, ast.Attribute)
        found = [value.func.value]
    return [node for node in found if ast.unparse(node) == "os.environ"]


def _is_dynamic(node: ast.AST) -> bool:
    """Whether ``node`` can bind a name out of sight of the parser."""
    if isinstance(node, ast.Name):
        return node.id in _DYNAMIC_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr == "__dict__"
    if isinstance(node, ast.Constant):  # `getattr(os, "__dict__")`
        return bool(node.value == "__dict__")
    if isinstance(node, ast.Import):
        return any(a.name.split(".")[0] in _DYNAMIC_MODULES for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] in _DYNAMIC_MODULES or any(
            alias.name == "*" for alias in node.names
        )
    return False


def _bound_names(node: ast.AST) -> list[str]:
    """The names ``node`` binds, except by a plain ``import x``."""
    if isinstance(node, ast.Name):
        return [] if isinstance(node.ctx, ast.Load) else [node.id]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.Import):
        return [alias.asname for alias in node.names if alias.asname]
    if isinstance(node, ast.ImportFrom):
        # Under another name `modules` is still `sys.modules`.
        return [n for a in node.names for n in (a.name, a.asname) if n]
    if isinstance(node, ast.Global | ast.Nonlocal):
        return node.names
    if isinstance(node, ast.alias):
        return []
    # def, class, `except ... as`, a match capture and a type parameter
    names = (getattr(node, "name", None), getattr(node, "rest", None))
    return [name for name in names if isinstance(name, str)]


def _patches_an_object(node: ast.Attribute) -> bool:
    """Whether ``node`` is a store that could reach into another module.

    `subprocess.run = f`, `subprocess.Popen.__init__ = f` and the same through
    another name all can. Only a plain `self.name = x` surely does not.
    """
    if isinstance(node.ctx, ast.Load):
        return False
    owner = node.value
    plain = isinstance(owner, ast.Name) and owner.id == "self"
    return not plain or node.attr.startswith("__")


def _trusted_child_calls(tree: ast.Module, nodes: list[ast.AST]) -> set[str]:
    """The calls in ``_CHILD_CALLS`` that surely mean the standard library here."""
    bound = {name for node in nodes for name in _bound_names(node)}
    replaced = any(
        (isinstance(node, ast.Constant) and node.value == "modules")
        or isinstance(node, ast.Attribute)
        and (node.attr == "modules" or _patches_an_object(node))
        for node in nodes
    )
    if replaced or bound & _REPLACING_NAMES:
        return set()
    imported = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if not alias.asname
    }
    modules = imported - bound
    return {call for call in _CHILD_CALLS if call.partition(".")[0] in modules}


def _without_harmless_environ(lines: list[str]) -> list[str]:
    """Blank the mentions of ``environ`` in a whole module that read no variable.

    Those are a copy passed straight to a child process as ``env=``, and a bare
    ``environ`` that no import brings in. A copy that goes anywhere else can be
    indexed later, so it stays. So does everything in a file that does not parse,
    or that can bind names out of sight: `exec`, `globals()`, a star import.
    """
    source = "\n".join(lines) + "\n"
    if "\r" in source.replace("\r\n", "\n"):  # Python would count more lines
        return lines
    try:
        tree = ast.parse(source)
        nodes = list(ast.walk(tree))
        if any(_is_dynamic(node) for node in nodes):
            return lines
        child_calls = _trusted_child_calls(tree, nodes)
        copies = [
            copy
            for node in nodes
            if isinstance(node, ast.Call) and ast.unparse(node.func) in child_calls
            for keyword in node.keywords
            if keyword.arg == "env"
            for copy in _copied_environ(keyword.value)
        ]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return lines
    imported = bool(_ENVIRON_IMPORT_TEXT_RE.search(source)) or any(
        alias.name == "environ"
        for node in nodes
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    )
    # `os. environ` and `os.` with `environ` on the next line only look bare.
    attribute_lines = {
        node.end_lineno
        for node in nodes
        if isinstance(node, ast.Attribute) and node.attr == "environ"
    }
    result = [
        line
        if imported or number in attribute_lines
        else _BARE_ENVIRON_RE.sub("", line)
        for number, line in enumerate(lines, 1)
    ]
    for copy in copies:
        if copy.lineno == copy.end_lineno:
            # Same length, so the offsets (in bytes) of a second copy still fit.
            raw = result[copy.lineno - 1].encode()
            start, end = copy.col_offset, copy.end_col_offset or 0
            blanked = raw[:start] + b" " * (end - start) + raw[end:]
            result[copy.lineno - 1] = blanked.decode()
    return result


def _path(entry: Mapping[str, Any]) -> str:
    return str(entry.get("path", "")).replace("\\", "/").removeprefix("./")


def _is_product(path: str) -> bool:
    # pyproject.toml registers console scripts and plugins.
    return path == "pyproject.toml" or (
        path.startswith("gptme/") and path.endswith(".py")
    )


def new_modules_are_internal(
    title: str, file_shapes: Sequence[Mapping[str, Any]], new_modules: Collection[str]
) -> bool:
    """True when a PR that adds modules gives users nothing new to meet.

    Every file of the package counts, not only the new ones: hooks and commands
    are registered in the ``__init__.py`` beside the module.

    An environment read that the same PR removes from the package is moved, not new, if
    the line names the variable. A registration never is: `tool = ToolSpec(` looks
    the same in every tool. Fails closed: a file with added lines (or an unknown
    number) and no patch counts as visible.
    """
    if not _INTERNAL_TITLE_RE.match(title.strip()):
        return False
    removed = Counter(
        line.strip()
        for entry in file_shapes
        if _is_product(_path(entry))
        for line in _lines(entry.get("patch"), "-")
    )
    added_total = 0
    for entry in file_shapes:
        additions, patch = entry.get("additions"), entry.get("patch")
        # GitHub leaves out the patch of an oversized file, so its own count is the bound.
        if not isinstance(additions, int) or (additions and not patch):
            return False
        added = _lines(patch, "+")
        added_total += additions
        path = _path(entry)
        if path in new_modules and not added:
            return False
        if path not in new_modules and not _is_product(path):
            continue
        # A new module's patch is the whole file, so it can be parsed.
        scans = _without_harmless_environ(added) if path in new_modules else added
        for line, scan in zip(added, scans):
            if path == "pyproject.toml" and _ENTRY_POINT_RE.search(line):
                return False
            # `commands={` can stay an unchanged line above the new entry, or lie
            # outside the patch, so any named entry in a tool's file counts.
            if (
                path.startswith("gptme/tools/")
                and path not in new_modules
                and _NAMED_ENTRY_RE.match(line)
            ):
                return False
            if not _SURFACE_RE.search(scan):
                continue
            if _SURFACE_RE.search(_NAMED_ENV_READ_RE.sub("", scan)):
                return False
            if removed[line.strip()] < 1:
                return False
            removed[line.strip()] -= 1
    return added_total <= MAX_ADDED_LINES

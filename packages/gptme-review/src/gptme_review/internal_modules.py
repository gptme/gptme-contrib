"""Tell an internal new gptme module apart from one a user can meet.

Erik, 2026-12-24: a gptme/gptme PR that only adds an internal file no longer
needs him. A feature or breaking title, a module that registers a tool, hook,
command or route, one that reads a new environment variable, and a change above
the size bound still do.
"""

from __future__ import annotations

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
    r"\benviron\b|\bgetenv\b|\bget_env\w*\("
)
# `"module:function"` in any TOML form, or a table of scripts or plugins.
_ENTRY_POINT_RE = re.compile(
    r"[\"'][\w.]+:[\w.]+(?:\s*\[[^\]]*\])?[\"']|\bscripts\b|entry-points|plugins"
)
_NAMED_ENTRY_RE = re.compile(r"""\s*[rf]?["'][^"']+["']\s*:""")
_NAMED_ENV_READ_RE = re.compile(
    r"\b(?:environ(?:\.get\(|\[)|getenv\(|get_env\w*\()\s*([\"'])\w+\1"
)


# Copying the whole environment to hand it to a child reads no variable by name.
_ENV_COPY_RE = re.compile(
    r"\*\*\s*os\.environ\b|\bdict\(\s*os\.environ\s*\)|\bos\.environ\.copy\("
)
# A bare `environ` (a local name, or the `/proc/<pid>/environ` file) is the
# process environment only when the module imports it from os.
_BARE_ENVIRON_RE = re.compile(r"(?<![.\w\"'])environ\b")
_FROM_OS_IMPORT_RE = re.compile(r"\bfrom\s+os\s+import\s+(?:\([^)]*\)|[^\n]*)")


def _lines(patch: str | None, sign: str) -> list[str]:
    return [
        line[1:]
        for line in (patch or "").split("\n")  # splitlines() also cuts at a form feed
        if line.startswith(sign) and not line.startswith(sign * 3)
    ]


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
        # A new module's patch is the whole file, so its imports are all in view.
        imports_environ = path not in new_modules or any(
            "environ" in m or "*" in m
            for m in _FROM_OS_IMPORT_RE.findall("\n".join(added))
        )
        for line in added:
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
            scan = _ENV_COPY_RE.sub("", line)
            if not imports_environ:
                scan = _BARE_ENVIRON_RE.sub("", scan)
            if not _SURFACE_RE.search(scan):
                continue
            if _SURFACE_RE.search(_NAMED_ENV_READ_RE.sub("", scan)):
                return False
            if removed[line.strip()] < 1:
                return False
            removed[line.strip()] -= 1
    return added_total <= MAX_ADDED_LINES

"""Every ``HookType.<NAME>`` referenced in this repo must exist in gptme.

gptme's plugin loader logs and swallows exceptions raised by a hook module's
``register()``, so a misspelled enum member (``FILE_POST_SAVE`` for
``FILE_SAVE_POST``) silently disables that plugin's hooks instead of failing.
A plugin's own tests only catch this if they call ``register()``; this scan
covers every tracked Python file at once.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from gptme.hooks import HookType

REPO = Path(__file__).resolve().parent.parent
REFERENCE = re.compile(r"\bHookType\.([A-Za-z_][A-Za-z0-9_]*)")


def _tracked_python_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=REPO,
            capture_output=True,
            check=True,
        ).stdout.decode()
    except (OSError, subprocess.CalledProcessError) as e:
        pytest.skip(f"needs a git checkout: {e}")
    this_file = Path(__file__).resolve()
    # This file names invalid members on purpose (fixtures, __members__).
    return [
        REPO / name
        for name in out.split("\0")
        if name and (REPO / name).resolve() != this_file
    ]


def _references(files: list[Path], root: Path) -> list[tuple[str, str]]:
    refs = []
    for path in files:
        if not path.is_file():  # deleted in the working tree, or a dangling symlink
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for name in REFERENCE.findall(line):
                refs.append((f"{path.relative_to(root)}:{lineno}", name))
    return refs


def _unknown(refs: list[tuple[str, str]]) -> list[str]:
    return [
        f"{loc}: HookType.{name}"
        for loc, name in refs
        if name not in HookType.__members__
    ]


def test_scan_flags_unknown_member(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("x = HookType.FILE_POST_SAVE\ny = HookType.FILE_SAVE_POST\n")
    assert _unknown(_references([bad], tmp_path)) == [
        "bad.py:1: HookType.FILE_POST_SAVE"
    ]


def test_all_hooktype_references_exist():
    refs = _references(_tracked_python_files(), REPO)
    # Positive control: an empty scan would pass the real assertion vacuously.
    assert len(refs) > 10
    assert _unknown(refs) == []

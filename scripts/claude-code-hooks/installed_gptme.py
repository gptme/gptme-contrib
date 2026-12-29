"""Find the gptme that the user installed, for hooks that delegate to it.

A project can bring its own ``gptme-util``: an activated virtual environment,
``node_modules/.bin`` style entries, a relative ``PATH`` entry. Its version (or
content) is the project's choice, so the guards skip it and take the next one on
``PATH``. Without another one they use their local checkers.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def _project_roots(cwd: object) -> set[Path]:
    """Directories being worked in, and every repository around them."""
    starts = [cwd, os.environ.get("CLAUDE_PROJECT_DIR")]
    try:
        starts.append(os.getcwd())
    except OSError:  # the directory is gone
        pass
    home = Path(os.path.realpath(os.path.expanduser("~")))
    roots: set[Path] = set()
    for start in starts:
        if not isinstance(start, str) or not os.path.isabs(start):
            continue
        directory = Path(os.path.realpath(start))
        for path in (directory, *directory.parents):
            # The home directory (perhaps a dotfiles repository) and what is
            # above it also hold the user's own installs.
            if path == home or path in home.parents:
                break
            if path == directory or (path / ".git").exists():
                roots.add(path)
    return roots


def gptme_env() -> dict[str, str]:
    """The environment to run it in: without the variables that make Python
    import gptme from somewhere else, such as a project's ``PYTHONPATH``."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in ("PYTHONPATH", "PYTHONHOME")
    }


def find_gptme_util(cwd: object = None) -> str | None:
    """Return the first ``gptme-util`` on ``PATH`` outside the current project.

    *cwd* is the hook payload's working directory, whatever it holds. A path the
    system refuses (a NUL byte, too long) means none: the local checkers decide.
    """
    try:
        return _first_outside_project(cwd)
    except (OSError, ValueError):
        return None


def _first_outside_project(cwd: object) -> str | None:
    roots: set[Path] | None = None
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not os.path.isabs(entry):
            continue
        exe = shutil.which("gptme-util", path=entry)
        if exe is None:
            continue
        if roots is None:
            roots = _project_roots(cwd)
        # Where the entry is, and where the program behind it is.
        places = (Path(os.path.realpath(entry)), Path(os.path.realpath(exe)))
        if not any(
            place == root or root in place.parents for place in places for root in roots
        ):
            return exe
    return None

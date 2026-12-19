"""Git probes used by source discovery."""

import subprocess
from pathlib import Path


def _is_git_worktree(directory: Path) -> bool:
    """True when ``directory`` is inside a git work tree.

    ``directory/.git`` is only a directory at a repository root. A package
    subdirectory has no ``.git``, and a linked worktree or submodule stores
    ``.git`` as a file, so the presence test alone fell back to ``rglob`` and
    indexed gitignored files there (gptme/gptme-contrib#3406). Asking git
    covers all of those layouts, as the RAG indexer already does.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        # OSError: git missing, ``directory`` is a file, or it is unreadable.
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def _is_git_ignored(directory: Path) -> bool:
    """Whether the ignore rules match ``directory`` itself (``check-ignore`` exits 0).

    ``--no-index`` matters: without it a force-added file inside the directory
    makes git report the directory as not ignored.
    """
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "."],
            cwd=directory,
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0

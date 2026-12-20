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


def _is_git_ignored(directory: Path) -> bool | None:
    """Whether the ignore rules match ``directory`` itself.

    Returns ``True``/``False`` for a definitive answer and ``None`` when git
    could not answer (error exit, timeout, missing binary). ``check-ignore``
    exits 0 for "ignored", 1 for "not ignored", and 128 on a fatal error;
    collapsing 128 into "not ignored" would route an errored probe into the
    ``git ls-files`` fast path instead of the ``rglob`` fallback.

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
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None

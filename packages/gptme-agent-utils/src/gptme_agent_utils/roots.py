"""Canonical repo-root resolver.

Replaces ~9 per-script ``find_repo_root`` / ``repo_root`` / ``_resolve_repo_root``
implementations that all did the same ``git rev-parse --show-toplevel`` call but
varied in error handling and whether they accepted a ``cwd`` argument.

**Semantics**:

- Raises ``RuntimeError`` on failure (no silent fallbacks — silent fallbacks hid
  a real bug in ``scripts/cross-repo-supply-probe.py`` where a missing ``.git``
  made it return the filesystem root).
- ``cwd`` defaults to ``Path.cwd()`` when *None*, mirroring how ``git`` itself
  resolves the working directory.
- An explicit ``cwd`` decides which repo is meant. In a linked worktree git
  exports ``GIT_DIR`` to its hooks, and with that set ``git rev-parse`` calls
  any ``cwd`` a repo root, even a subfolder or another repo.
- Returns the *worktree* root, not the shared-state root.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = ["find_repo_root"]


_REPO_ROUTING_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


def find_repo_root(cwd: Path | None = None) -> Path:
    """Return the top-level directory of the git repo containing *cwd*.

    Args:
        cwd: Directory to start from.  Defaults to ``Path.cwd()``.

    Returns:
        Absolute ``Path`` to the repo root (as reported by git).

    Raises:
        RuntimeError: If ``cwd`` is not inside a git repository or git fails.
    """
    resolved = (cwd or Path.cwd()).resolve()
    env = None
    if cwd is not None:
        env = {k: v for k, v in os.environ.items() if k not in _REPO_ROUTING_VARS}
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=resolved,
            env=env,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git executable not found on PATH") from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"git rev-parse --show-toplevel failed in {resolved}: {result.stderr.strip()}"
        )
    return Path(result.stdout.strip())

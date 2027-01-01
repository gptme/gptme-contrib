"""Ask git for files in a workspace: the tracked ones, or the changed ones."""

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def changed_files(workspace: Path) -> list[str]:
    """Names, relative to ``workspace``, of files changed since the last commit.

    Includes new files git does not track yet, except ignored ones.
    """
    names: set[str] = set()
    for command in (
        ["diff", "--name-only", "--relative", "-z", "HEAD"],  # fails before a commit
        ["diff", "--name-only", "--relative", "-z", "--cached"],
        ["ls-files", "-z", "--others", "--exclude-standard"],
    ):
        listed = subprocess.run(
            ["git", *command],
            cwd=workspace,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=10,
        ).stdout
        names.update(filter(None, listed.split("\0")))
    return sorted(names)


def tracked_files(workspace: Path, patterns: list[str]) -> list[Path]:
    """Return the existing files git tracks in ``workspace`` matching ``patterns``.

    Returns an empty list when git cannot list them.
    """
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", *patterns],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError) as e:
        logger.debug(f"Could not list files in {workspace}: {e}")
        return []
    paths = (workspace / name for name in filter(None, listed.split("\0")))
    return [path for path in paths if path.is_file()]

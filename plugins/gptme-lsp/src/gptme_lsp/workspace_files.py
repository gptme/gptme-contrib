"""Ask git for files in a workspace: the tracked ones, or the changed ones."""

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def changed_files(workspace: Path) -> tuple[list[str], bool]:
    """Names, relative to ``workspace``, of files changed since the last commit.

    Files git tracks come first, then new ones, the latest first: a folder that
    should have been ignored (``.venv``) must not hide the file just written.
    The flag is True when a git call timed out or could not run, so the list
    may be missing files.
    """
    incomplete = False

    def git(*args: str, unborn_ok: bool = False) -> set[str]:
        nonlocal incomplete
        try:
            done = subprocess.run(
                ["git", *args, "-z"],
                cwd=workspace,
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug(f"git {args[0]} failed in {workspace}: {e}")
            incomplete = True
            return set()
        if done.returncode and not unborn_ok:
            logger.debug(f"git {args[0]} exited {done.returncode} in {workspace}")
            incomplete = True
        return set(filter(None, done.stdout.split("\0")))

    def age(name: str) -> tuple[float, str]:
        try:
            return -(workspace / name).lstat().st_mtime, name
        except OSError:  # removed since git listed it
            return 0.0, name

    diff = ("diff", "--name-only", "--relative")
    # The first one fails before the first commit.
    tracked = git(*diff, "HEAD", unborn_ok=True) | git(*diff, "--cached")
    new = git("ls-files", "--others", "--exclude-standard") - tracked
    return sorted(tracked) + sorted(new, key=age), incomplete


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

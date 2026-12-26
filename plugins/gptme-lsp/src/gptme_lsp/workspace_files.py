"""Find files in a workspace that git tracks."""

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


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

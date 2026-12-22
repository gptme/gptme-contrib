"""context-workspace.sh must not depend on `tree` (gptme/gptme-contrib#3662).

`tree` is recommended, not required, and stock Debian/Ubuntu/Docker images lack
it. Without a fallback the script exited 127 and context.sh dropped the
Workspace and Git sections.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "context" / "context-workspace.sh"
)


def _path_without_tree(tmp_path: Path) -> str:
    """A PATH holding the usual tools except `tree`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("bash", "find", "sort", "cat", "git", "dirname"):
        found = shutil.which(name)
        if found:
            (bin_dir / name).symlink_to(found)
    return str(bin_dir)


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "tasks").mkdir(parents=True)
    (ws / "tasks" / "some-task.md").write_text("x\n")
    (ws / "knowledge" / "a" / "b" / "c").mkdir(parents=True)
    (ws / "README.md").write_text("x\n")
    return ws


def _run(ws: Path, path: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": path}
    return subprocess.run(
        ["bash", str(SCRIPT), str(ws)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_without_tree_lists_the_workspace(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    result = _run(ws, _path_without_tree(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "command not found" not in result.stderr
    out = result.stdout
    assert "./README.md" in out
    assert "./tasks/some-task.md" in out
    # an existing directory is listed, not reported missing
    assert "(no tasks directory)" not in out
    assert "(no projects directory)" in out
    # knowledge keeps its depth limit of 2
    assert "./knowledge/a/b" in out
    assert "./knowledge/a/b/c" not in out


def test_without_tree_follows_symlinked_top_level_dir(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    shared = tmp_path / "shared-people"
    shared.mkdir()
    (shared / "alice.md").write_text("x\n")
    (ws / "people").symlink_to(shared)
    result = _run(ws, _path_without_tree(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "./people/alice.md" in result.stdout


@pytest.mark.skipif(shutil.which("tree") is None, reason="tree not installed")
def test_with_tree_reports_missing_dirs_once(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    result = _run(ws, os.environ["PATH"])

    assert result.returncode == 0, result.stderr
    assert "some-task.md" in result.stdout
    assert "[error opening dir]" not in result.stdout
    assert result.stdout.count("(no people directory)") == 1

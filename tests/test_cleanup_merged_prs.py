"""--delete on scripts/cleanup-worktrees.sh must not destroy local work.

A merged or closed PR is not enough. Uncommitted edits and untracked files
exist only in that directory, and both ``git worktree remove --force`` and the
``rm -rf`` fallback drop them. A clean tree is still removed.

``status.showUntrackedFiles=no`` hides untracked files from a bare
``git status --porcelain``. The script passes ``--untracked-files=normal``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup-worktrees.sh"

# gh applies --jq in the real CLI. This stand-in prints the same two fields.
_FAKE_GH = """#!/usr/bin/env bash
echo "7 MERGED"
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init(path: Path) -> None:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "master")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    _git(path, "config", "commit.gpgsign", "false")
    _git(path, "config", "core.hooksPath", "/dev/null")
    _git(path, "config", "core.excludesFile", "/dev/null")
    _git(path, "config", "status.showUntrackedFiles", "all")
    (path / "README").write_text("base\n")
    _git(path, "add", "README")
    _git(path, "commit", "-m", "init")
    _git(path, "remote", "add", "origin", "https://github.com/example/widget.git")


def _fake_gh(tmp: Path) -> Path:
    bindir = tmp / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    return bindir


def _run(worktree_dir: Path, bindir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["WORKTREE_DIR"] = str(worktree_dir)
    env["GH_USERNAME"] = "fixture-user"
    return subprocess.run(
        ["bash", str(SCRIPT), "--delete"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_delete_keeps_dirty_linked_checkout(tmp_path: Path) -> None:
    main = tmp_path / "main"
    _init(main)
    _git(main, "branch", "pr-dirty")
    roots = tmp_path / "checkouts"
    linked = roots / "pr-dirty"
    _git(main, "worktree", "add", str(linked), "pr-dirty")
    (linked / "README").write_text("base\nlocal edit\n")

    res = _run(roots, _fake_gh(tmp_path))
    if res.returncode != 0 or not linked.is_dir():
        raise AssertionError("merged PR checkout with uncommitted changes was removed")
    if (linked / "README").read_text() != "base\nlocal edit\n":
        raise AssertionError("merged PR checkout with uncommitted changes was removed")
    if "Deleted: pr-dirty" in res.stdout or "uncommitted changes" not in res.stdout:
        raise AssertionError("merged PR checkout with uncommitted changes was removed")


def test_delete_keeps_dirty_standalone_checkout(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-dirty"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-standalone")
    # _init sets showUntrackedFiles=all, which hides this. Large repos set no:
    # a bare `status --porcelain` is then empty and --delete would remove it.
    _git(standalone, "config", "status.showUntrackedFiles", "no")
    (standalone / "keep-me").write_text("do not delete\n")

    res = _run(roots, _fake_gh(tmp_path))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("merged PR checkout with untracked files was removed")
    if (standalone / "keep-me").read_text() != "do not delete\n":
        raise AssertionError("merged PR checkout with untracked files was removed")
    if (
        "Deleted: standalone-dirty" in res.stdout
        or "uncommitted changes" not in res.stdout
    ):
        raise AssertionError("merged PR checkout with untracked files was removed")


def test_delete_removes_clean_merged_checkout(tmp_path: Path) -> None:
    main = tmp_path / "main"
    _init(main)
    _git(main, "branch", "pr-clean")
    roots = tmp_path / "checkouts"
    linked = roots / "pr-clean"
    _git(main, "worktree", "add", str(linked), "pr-clean")

    res = _run(roots, _fake_gh(tmp_path))
    if res.returncode != 0 or linked.exists() or "Deleted: pr-clean" not in res.stdout:
        raise AssertionError("clean merged checkout should be removed")

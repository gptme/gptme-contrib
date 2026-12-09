"""Tests for `git-safe-commit --force-add` (files under an ignored directory)."""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_COMMIT = REPO_ROOT / "scripts" / "git" / "git-safe-commit"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """`bin/` is ignored but has one force-added tracked file, like dotfiles."""
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "-q", "-b", "test-branch", "--template=", str(repo)],
        check=True,
    )
    git(repo, "config", "user.email", "test@test.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "core.hooksPath", str(repo / ".git" / "hooks"))
    (repo / ".gitignore").write_text("bin/\n")
    (repo / "bin").mkdir()
    (repo / "bin" / "old-tool").write_text("old\n")
    (repo / "tracked.txt").write_text("base\n")
    git(repo, "add", ".gitignore", "tracked.txt")
    git(repo, "add", "-f", "bin/old-tool")
    git(repo, "commit", "-q", "-m", "init")
    (repo / "bin" / "tool").write_text("#!/bin/sh\necho tool\n")
    (repo / "bin" / "cache").mkdir()
    (repo / "bin" / "cache" / "blob").write_text("cache\n")
    return repo


def safe_commit(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SAFE_COMMIT), *args],
        cwd=cwd,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )


def committed(repo: Path) -> list[str]:
    return git(repo, "show", "--format=", "--name-only", "HEAD").split()


def staged(repo: Path) -> list[str]:
    return git(repo, "diff", "--cached", "--name-only").split()


def test_ignored_file_is_refused_without_force(repo):
    head = git(repo, "rev-parse", "HEAD")
    result = safe_commit(repo, "bin/tool", "-m", "x")
    assert result.returncode != 0
    assert "ignored" in result.stderr
    assert git(repo, "rev-parse", "HEAD") == head
    assert staged(repo) == []


@pytest.mark.parametrize("flag", ["--force-add", "-f"])
def test_force_add_commits_ignored_file(repo, flag):
    result = safe_commit(repo, flag, "bin/tool", "-m", "add tool")
    assert result.returncode == 0, result.stderr
    assert committed(repo) == ["bin/tool"]
    assert git(repo, "log", "-1", "--format=%s").strip() == "add tool"
    assert "bin/cache/blob" not in git(repo, "ls-files")


def test_force_add_after_message(repo):
    result = safe_commit(repo, "bin/tool", "-m", "add tool", "--force-add")
    assert result.returncode == 0, result.stderr
    assert committed(repo) == ["bin/tool"]


def test_force_add_with_scope_only_in_dirty_worktree(repo):
    (repo / "tracked.txt").write_text("another session's edit\n")
    result = safe_commit(repo, "--scope-only", "-f", "bin/tool", "-m", "add tool")
    assert result.returncode == 0, result.stderr
    assert committed(repo) == ["bin/tool"]
    assert (repo / "tracked.txt").read_text() == "another session's edit\n"
    assert git(repo, "diff", "--name-only").split() == ["tracked.txt"]
    assert staged(repo) == []


def test_force_add_from_subdirectory(repo):
    result = safe_commit(repo / "bin", "-f", "tool", "-m", "add tool")
    assert result.returncode == 0, result.stderr
    assert committed(repo) == ["bin/tool"]


def test_dash_f_as_message_is_not_the_flag(repo):
    (repo / "tracked.txt").write_text("changed\n")
    result = safe_commit(repo, "tracked.txt", "-m", "-f")
    assert result.returncode == 0, result.stderr
    assert git(repo, "log", "-1", "--format=%s").strip() == "-f"
    assert committed(repo) == ["tracked.txt"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["bin"], "refuses directory 'bin'"),
        (["bin/cache"], "unignore it in .gitignore"),
        (["bin/*"], "not globs"),
        (["bin/too?"], "not globs"),
        ([":(literal)bin/tool"], "pathspec magic"),
        (["bin/missing"], "needs an existing file"),
        (["--all-staged"], "cannot be combined with --all-staged"),
        (["--pathspec-from-file=list"], "--pathspec-from-file"),
        (["bin/tool", ":!bin/old-tool"], "exclusion pathspecs"),
        ([], "requires explicit file paths"),
    ],
)
def test_refuses_anything_but_named_files(repo, args, message):
    head = git(repo, "rev-parse", "HEAD")
    (repo / "list").write_text("bin/tool\n")
    result = safe_commit(repo, "--force-add", "-m", "x", *args)
    assert result.returncode != 0
    assert message in result.stderr
    assert git(repo, "rev-parse", "HEAD") == head
    assert staged(repo) == []

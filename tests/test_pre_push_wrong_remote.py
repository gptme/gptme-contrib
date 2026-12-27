"""A fork PR's branch must not be created on origin by ``git push origin HEAD``.

Real pushes between local repositories, so git itself writes the reflog entry
the guard reads.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "dotfiles/.config/git/hooks"
ERROR = "would be a new branch on origin"


def _git(
    repo: Path, *args: str, check: bool = True, **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=30,
        env={**os.environ, **env},
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in _git(tmp_path, "rev-parse", "--local-env-vars").stdout.splitlines():
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("ALLOW_NEW_ORIGIN_BRANCH", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    # Keep claims made by the worktree guard out of the live agent workspace.
    monkeypatch.setenv("COORDINATION_DB", str(tmp_path / "coord.db"))
    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))
    shutil.copytree(HOOKS, tmp_path / "hooks")
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _git(work, "config", "user.name", "Fixture")
    _git(work, "config", "user.email", "fixture@example.org")
    _git(work, "commit", "--allow-empty", "-qm", "root")
    for remote in ("origin", "fork"):
        _git(tmp_path, "init", "-q", "--bare", f"{remote}.git")
        _git(work, "remote", "add", remote, str(tmp_path / f"{remote}.git"))
    _git(work, "remote", "add", "upstream", str(tmp_path / "origin.git"))
    _git(work, "config", "core.hooksPath", str(tmp_path / "hooks"))
    _git(work, "checkout", "-qb", "fix/topic")
    return work


def _branches(repo: Path, remote: str) -> str:
    return _git(repo, "ls-remote", "--heads", remote).stdout


@pytest.mark.parametrize("remote", ["origin", "upstream"])
def test_fork_branch_is_not_created_on_origin(repo: Path, remote: str) -> None:
    _git(repo, "push", "fork", "HEAD")
    result = _git(repo, "push", remote, "HEAD", check=False)
    assert result.returncode != 0
    assert ERROR in result.stderr
    assert "git push fork HEAD:refs/heads/fix/topic" in result.stderr
    assert _branches(repo, "origin") == ""


def test_every_push_url_of_origin_is_checked(repo: Path, tmp_path: Path) -> None:
    second = tmp_path / "second.git"
    _git(tmp_path, "init", "-q", "--bare", str(second))
    _git(repo, "push", "fork", "HEAD")
    for url in (tmp_path / "origin.git", second):
        _git(repo, "remote", "set-url", "--add", "--push", "origin", str(url))
    # The first URL already has the branch, so only the second would create it.
    _git(
        repo, "push", str(tmp_path / "origin.git"), "HEAD", ALLOW_NEW_ORIGIN_BRANCH="1"
    )
    assert _git(repo, "push", "origin", "HEAD", check=False).returncode != 0
    assert _branches(repo, str(second)) == ""


@pytest.mark.parametrize("first_push", ["origin", "upstream"])
def test_push_url_added_to_origin_later(
    repo: Path, tmp_path: Path, first_push: str
) -> None:
    second = tmp_path / "second.git"
    _git(tmp_path, "init", "-q", "--bare", str(second))
    _git(repo, "push", first_push, "HEAD")
    for url in (tmp_path / "origin.git", second):
        _git(repo, "remote", "set-url", "--add", "--push", "origin", str(url))
    _git(repo, "push", "origin", "HEAD")
    assert "fix/topic" in _branches(repo, str(second))


def test_suggested_command_pushes_the_same_ref(repo: Path) -> None:
    _git(repo, "push", "fork", "fix/topic")
    _git(repo, "checkout", "-q", "main")
    result = _git(repo, "push", "origin", "fix/topic", check=False)
    assert "git push fork refs/heads/fix/topic:refs/heads/fix/topic" in result.stderr


def test_bypass(repo: Path) -> None:
    _git(repo, "push", "fork", "HEAD")
    _git(repo, "push", "origin", "HEAD", ALLOW_NEW_ORIGIN_BRANCH="1")
    assert "fix/topic" in _branches(repo, "origin")


def test_new_branch_on_origin(repo: Path) -> None:
    _git(repo, "push", "origin", "HEAD")
    assert "fix/topic" in _branches(repo, "origin")


def test_branch_only_fetched_from_the_fork(repo: Path) -> None:
    _git(repo, "push", "fork", "HEAD")
    _git(repo, "update-ref", "-d", "refs/remotes/fork/fix/topic")
    _git(repo, "fetch", "fork")
    _git(repo, "push", "origin", "HEAD")
    assert "fix/topic" in _branches(repo, "origin")


def test_origin_branch_copied_to_another_remote(repo: Path) -> None:
    _git(repo, "push", "origin", "HEAD")
    _git(repo, "push", "fork", "HEAD")
    assert "fix/topic" in _branches(repo, "fork")


def test_update_and_delete_of_a_branch_already_on_origin(repo: Path) -> None:
    _git(repo, "push", "origin", "HEAD")
    _git(repo, "push", "fork", "HEAD")
    _git(repo, "commit", "--no-verify", "--allow-empty", "-qm", "more")
    _git(repo, "push", "origin", "HEAD")
    _git(repo, "push", "origin", ":fix/topic")
    assert _branches(repo, "origin") == ""

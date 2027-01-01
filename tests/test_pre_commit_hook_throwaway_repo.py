"""The global pre-commit hook lets a throwaway repo in the temp folder commit."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "dotfiles/.config/git/hooks/pre-commit"
IDENTITY = "NOT an allowed identity"
MASTER = "Cannot commit directly to master"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env=_env(),
    )


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ALLOW_"))}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return env


def _repo(path: Path, *, email: str = "fixture@example.com") -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", email)
    _git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    return path


def _run_hook(repo: Path, temp: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HOOK)],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**_env(), "TMPDIR": str(temp), **extra},
        check=False,
    )


@pytest.fixture
def temp(tmp_path: Path) -> Path:
    """A temp folder of our own (pytest's may itself be outside /tmp)."""
    (tmp_path / "temp").mkdir()
    return tmp_path / "temp"


def test_repo_without_a_remote_commits_on_master_with_any_identity(temp: Path) -> None:
    result = _run_hook(_repo(temp / "repo"), temp)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("prefix", ["", "file://"])
def test_a_remote_in_the_temp_folder_is_throwaway_too(temp: Path, prefix: str) -> None:
    repo = _repo(temp / "repo")
    _git(temp, "init", "-q", "--bare", "origin repo.git")
    _git(repo, "remote", "add", "origin", f"{prefix}{temp / 'origin repo.git'}")
    result = _run_hook(repo, temp)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("key", ["url", "pushurl"])
def test_any_real_remote_keeps_both_checks(temp: Path, key: str) -> None:
    repo = _repo(temp / "repo")
    _git(temp, "init", "-q", "--bare", "origin.git")
    _git(repo, "remote", "add", "origin", str(temp / "origin.git"))
    _git(repo, "config", f"remote.fork.{key}", "https://github.com/test/repo")
    assert IDENTITY in _run_hook(repo, temp).stdout

    _git(repo, "config", "user.email", "bob@superuserlabs.org")
    assert MASTER in _run_hook(repo, temp).stdout


@pytest.mark.parametrize("key", ["insteadOf", "pushInsteadOf"])
def test_a_temp_address_that_git_rewrites_to_a_real_one(temp: Path, key: str) -> None:
    repo = _repo(temp / "repo")
    _git(temp, "init", "-q", "--bare", "origin.git")
    _git(repo, "remote", "add", "origin", str(temp / "origin.git"))
    assert _run_hook(repo, temp).returncode == 0
    _git(repo, "config", f"url.https://github.com/test/.{key}", f"{temp}/")
    assert IDENTITY in _run_hook(repo, temp).stdout


def test_a_clone_of_a_temp_clone_of_a_real_repo_is_checked(temp: Path) -> None:
    # What is committed here can be pushed to the clone and published from there.
    repo, middle = _repo(temp / "repo"), _repo(temp / "middle")
    _git(repo, "remote", "add", "origin", str(middle))
    assert _run_hook(repo, temp).returncode == 0
    _git(middle, "remote", "add", "origin", "https://github.com/test/repo")
    assert IDENTITY in _run_hook(repo, temp).stdout
    # git itself runs hooks with GIT_DIR set.
    assert IDENTITY in _run_hook(repo, temp, GIT_DIR=str(repo / ".git")).stdout


# The rest need a folder that is not in any temp folder; /dev/shm is one on Linux.
@pytest.fixture
def outside():
    shm = Path("/dev/shm")
    if not os.access(shm, os.W_OK):
        pytest.skip("no writable folder outside the temp folders")
    with tempfile.TemporaryDirectory(dir=shm, prefix="hook-test-") as path:
        yield Path(path)


def test_repo_outside_the_temp_folder_is_checked(temp: Path, outside: Path) -> None:
    assert IDENTITY in _run_hook(_repo(outside / "repo"), temp).stdout


def test_worktree_in_the_temp_folder_belongs_to_its_repo(
    temp: Path, outside: Path
) -> None:
    repo = _repo(outside / "repo")
    _git(repo, "commit", "-q", "-m", "a")
    _git(repo, "worktree", "add", "-q", "-b", "side", str(temp / "side"))
    assert IDENTITY in _run_hook(temp / "side", temp).stdout


def test_remote_path_outside_the_temp_folder_is_real(temp: Path, outside: Path) -> None:
    repo = _repo(temp / "repo")
    _git(outside, "init", "-q", "--bare", "origin.git")
    # Written as a path through the temp folder; where it leads is what counts.
    (temp / "link").symlink_to(outside)
    _git(repo, "remote", "add", "origin", str(temp / "link" / "origin.git"))
    assert IDENTITY in _run_hook(repo, temp).stdout


def test_a_remote_that_is_a_worktree_belongs_to_its_repo(
    temp: Path, outside: Path
) -> None:
    main, repo = _repo(outside / "main"), _repo(temp / "repo")
    _git(main, "commit", "-q", "-m", "a")
    _git(main, "worktree", "add", "-q", "-b", "side", str(temp / "side"))
    _git(repo, "remote", "add", "origin", str(temp / "side"))
    assert IDENTITY in _run_hook(repo, temp).stdout

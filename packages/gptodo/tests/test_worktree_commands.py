"""`gptodo worktree` commands, run on real repositories."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from gptodo.cli import cli


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(cwd: Path, name: str, content: str) -> None:
    (cwd / name).write_text(content)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-m", f"{name}: {content}")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _commit(repo, ".gitignore", ".worktrees/\n")
    _commit(repo, "f", "base\n")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def worktree(repo: Path) -> Path:
    path = repo / ".worktrees" / "task-x"
    _git(repo, "worktree", "add", str(path), "-b", "task-x")
    return path


def _run(*args: str) -> Result:
    return CliRunner().invoke(cli, ["worktree", *args])


def _merge(path: Path | str, *args: str) -> Result:
    return _run("merge", str(path), "--yes", *args)


def test_merge_removes_the_worktree_and_its_branch(repo: Path, worktree: Path) -> None:
    _commit(worktree, "x", "x\n")
    result = _merge(worktree)
    assert result.exit_code == 0, result.output
    assert "Worktree removed" in result.output
    assert not worktree.exists()
    assert _git(repo, "branch", "--format=%(refname:short)") == "master"
    assert (repo / "x").exists()


@pytest.mark.parametrize("operation", ["merge", "cherry-pick", "rebase"])
def test_merge_leaves_an_operation_in_progress_alone(
    repo: Path, worktree: Path, operation: str
) -> None:
    _commit(worktree, "x", "x\n")
    _git(repo, "checkout", "-b", "theirs")
    _commit(repo, "f", "theirs\n")
    _git(repo, "checkout", "master")
    _commit(repo, "f", "ours\n")
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, operation, "theirs")
    (repo / "f").write_text("resolved by hand\n")
    _git(repo, "add", "f")
    before = _git(repo, "status")

    result = _merge(worktree)

    assert result.exit_code == 1
    assert _git(repo, "status") == before
    assert (repo / "f").read_text() == "resolved by hand\n"


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("detached", [False, True])
def test_merge_returns_to_where_you_were(
    repo: Path, worktree: Path, conflict: bool, detached: bool, caplog: pytest.LogCaptureFixture
) -> None:
    _commit(worktree, "f", "x\n")
    if conflict:
        _commit(repo, "f", "ours\n")
    _git(repo, "checkout", *(["--detach"] if detached else ["-b", "mine"]))
    _commit(repo, "mine", "mine\n")
    head = _git(repo, "rev-parse", "HEAD")

    result = _merge(worktree)

    assert result.exit_code == (1 if conflict else 0), result.output
    assert _git(repo, "branch", "--show-current") == ("" if detached else "mine")
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == ""
    # The branch goes with the worktree, although "mine" does not contain it.
    assert ("task-x" in _git(repo, "branch")) == conflict
    assert worktree.exists() == conflict
    if conflict:
        assert "CONFLICT" in caplog.text


def test_merge_says_when_the_worktree_could_not_be_removed(repo: Path, worktree: Path) -> None:
    _commit(worktree, "x", "x\n")
    _git(repo, "worktree", "lock", str(worktree))
    result = _merge(worktree)
    assert result.exit_code == 1
    assert "Merged worktree into master" in result.output
    assert "could not be removed" in result.output
    assert "Worktree removed" not in result.output
    assert worktree.exists()


def test_merge_reports_branch_deletion_failure(repo: Path, worktree: Path, tmp_path: Path) -> None:
    _commit(worktree, "x", "x\n")
    other = tmp_path / "other-checkout"
    _git(repo, "worktree", "add", "--force", str(other), "task-x")

    result = _merge(worktree)

    assert result.exit_code == 1, result.output
    assert "Merged worktree into master" in result.output
    assert "branch task-x could not be deleted" in result.output
    assert not worktree.exists()
    assert other.exists()
    assert "task-x" in _git(repo, "branch")
    assert _git(repo, "show", "master:x") == "x"


def test_merge_leaves_failed_abort_for_recovery(
    repo: Path, worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    _commit(worktree, "f", "theirs\n")
    _commit(repo, "f", "ours\n")
    _git(repo, "checkout", "-b", "mine")
    real_git = shutil.which("git")
    assert real_git is not None
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(
        '#!/bin/sh\nif [ "$1" = merge ] && [ "$2" = --abort ]; then\n'
        '  echo "abort unavailable" >&2; exit 1\nfi\n'
        f'exec "{real_git}" "$@"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")

    result = _merge(worktree)

    assert result.exit_code == 1, result.output
    assert "Not merged" in result.output
    assert "could not abort" in result.output
    assert "abort unavailable" in result.output
    assert "left on master for recovery" in result.output
    assert "could not return" not in result.output
    assert _git(repo, "branch", "--show-current") == "master"
    assert (repo / ".git" / "MERGE_HEAD").exists()
    assert "<<<<<<< HEAD" in (repo / "f").read_text()
    assert worktree.exists()


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("refusal", ["detached-worktree", "modified", "untracked", "hook"])
def test_failed_merge_returns_to_original_checkout(
    repo: Path,
    worktree: Path,
    detached: bool,
    refusal: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _commit(worktree, "x", "committed\n")
    if refusal == "detached-worktree":
        _git(worktree, "checkout", "--detach")
    _git(repo, "checkout", *(["--detach"] if detached else ["-b", "mine"]))
    head = _git(repo, "rev-parse", "HEAD")
    if refusal == "modified":
        _commit(worktree, "f", "theirs\n")
        (repo / "f").write_text("local edit\n")
    elif refusal == "untracked":
        (repo / "x").write_text("untracked work\n")
    elif refusal == "hook":
        hook = repo / ".git" / "hooks" / "pre-merge-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    before = _git(repo, "status", "--porcelain")

    result = _merge(worktree)

    assert result.exit_code == 1, result.output
    assert _git(repo, "branch", "--show-current") == ("" if detached else "mine")
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "status", "--porcelain") == before
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert "could not abort" not in result.output
    assert "left on master for recovery" not in result.output
    assert "Merge failed" in caplog.text
    assert worktree.exists()
    assert _git(repo, "rev-parse", "master") == head
    if refusal == "modified":
        assert (repo / "f").read_text() == "local edit\n"
    elif refusal == "untracked":
        assert (repo / "x").read_text() == "untracked work\n"


def test_merge_reports_both_cleanup_and_restore_failures(
    repo: Path, worktree: Path, tmp_path: Path
) -> None:
    _commit(worktree, "x", "x\n")
    other = tmp_path / "other-checkout"
    _git(repo, "worktree", "add", "--force", str(other), "task-x")
    _git(repo, "checkout", "-b", "mine")
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\ngit branch -D mine >/dev/null 2>&1 || :\n")
    hook.chmod(0o755)

    result = _merge(worktree)

    assert result.exit_code == 1, result.output
    assert "Merged worktree into master" in result.output
    assert "branch task-x could not be deleted" in result.output
    assert "could not return to mine" in result.output
    assert _git(repo, "branch", "--show-current") == "master"
    assert not worktree.exists()
    assert other.exists()
    assert "task-x" in _git(repo, "branch")
    assert _git(repo, "show", "master:x") == "x"
    _git(repo, "merge-base", "--is-ancestor", "task-x", "master")


@pytest.mark.parametrize("keep", [False, True])
def test_merge_reports_failure_to_restore_the_original_branch(
    repo: Path, worktree: Path, keep: bool
) -> None:
    _commit(worktree, "x", "x\n")
    _git(repo, "checkout", "-b", "mine")
    # A real checkout hook removes the branch we need to return to.
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\ngit branch -D mine >/dev/null 2>&1 || :\n")
    hook.chmod(0o755)

    result = _merge(worktree, *(["--keep"] if keep else []))

    assert result.exit_code == 1, result.output
    assert "Merged worktree into master" in result.output
    assert "could not return to mine" in result.output
    assert _git(repo, "branch", "--show-current") == "master"
    assert _git(repo, "show", "master:x") == "x"
    assert worktree.exists() == keep


def test_merge_reports_removal_failure_even_when_the_directory_is_gone(
    repo: Path, worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    _commit(worktree, "x", "x\n")
    real_git = shutil.which("git")
    assert real_git is not None
    # Model git failing after deleting the directory, not just a locked tree.
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(
        f'#!/bin/sh\n"{real_git}" "$@"\nrc=$?\n'
        'if [ "$1" = worktree ] && [ "$2" = remove ]; then exit 1; fi\nexit "$rc"\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")

    result = _merge(worktree)

    assert result.exit_code == 1, result.output
    assert "Merged worktree into master" in result.output
    assert "could not be removed" in result.output
    assert "Worktree removed" not in result.output
    assert not worktree.exists()
    assert "task-x" in _git(repo, "branch")
    assert _git(repo, "show", "master:x") == "x"


@pytest.mark.parametrize("own_root", [False, True])
@pytest.mark.parametrize("branch", ["master", "mine"])
def test_merge_from_inside_the_worktree(
    repo: Path, monkeypatch: pytest.MonkeyPatch, own_root: bool, branch: str
) -> None:
    if own_root:
        # Checked in, so the worktree looks like a workspace of its own.
        _commit(repo, "gptme.toml", "")
    worktree = repo / ".worktrees" / "task-x"
    _git(repo, "worktree", "add", str(worktree), "-b", "task-x")
    if branch != "master":
        _git(repo, "checkout", "-b", branch)
    _commit(worktree, "x", "x\n")
    monkeypatch.chdir(worktree)

    result = _merge(".")

    assert result.exit_code == 0, result.output
    assert not worktree.exists()
    assert _git(repo, "show", "master:x") == "x"
    assert _git(repo, "branch", "--show-current") == branch


@pytest.mark.parametrize("remote", ["origin", "upstream"])
def test_create_starts_at_the_newest_commit_of_a_base_with_a_slash(
    repo: Path, tmp_path: Path, remote: str
) -> None:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(repo, "remote", "add", remote, str(bare))
    _git(repo, "push", remote, "master:release/2.0")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-b", "release/2.0", str(bare), str(other))
    _commit(other, "new", "new\n")
    _git(other, "push")

    result = _run("create", "y", "--base", f"{remote}/release/2.0")

    assert result.exit_code == 0, result.output
    head = _git(repo / ".worktrees" / "task-y", "rev-parse", "HEAD")
    assert head == _git(other, "rev-parse", "HEAD")


def test_status_names_the_changed_files(worktree: Path) -> None:
    (worktree / "f").write_text("changed\n")
    (worktree / "[id].tsx").write_text("")
    result = _run("status", str(worktree))
    assert "    - f\n    - [id].tsx\n" in result.output


def test_pr_without_a_body(
    repo: Path, worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _commit(worktree, "x", "x\n")
    # gh's own rule when it has no terminal.
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(
        '#!/bin/sh\ncase "$*" in *--body*) echo https://github.com/o/r/pull/9;; '
        "*) echo 'must provide `--title` and `--body`' >&2; exit 1;; esac\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{gh.parent}{os.pathsep}{os.environ['PATH']}")

    result = _run("pr", str(worktree), "--title", "Add x")

    assert result.exit_code == 0, result.output
    assert "https://github.com/o/r/pull/9" in result.output

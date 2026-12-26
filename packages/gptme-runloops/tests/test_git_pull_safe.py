"""Tests for shared-worktree-safe git_pull_with_retry.

The run-item executor calls ``git_pull_with_retry`` on the shared brain
workspace (/home/bob/bob) during ``pre_run``. A bare ``git pull`` there is a
tree-wide operation that can clobber or orphan other sessions' uncommitted
edits (the recurring clobber-canary incidents). The fix: fetch + ``merge
--ff-only``, which never stashes, never rebases, never creates a merge commit,
and refuses rather than overwriting when local changes overlap the incoming
diff. These tests lock in that behavior contract.
"""

import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from gptme_runloops.utils import git as git_utils
from gptme_runloops.utils.git import git_pull_with_retry


class _Run:
    """A subprocess.run return-value stand-in."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_uses_fetch_then_ff_only_not_bare_pull():
    """The shared-tree pull must fetch then fast-forward, never bare ``git pull``."""
    ws = Path("/tmp/ws")
    seen = []

    def fake_run(cmd, cwd, timeout):
        seen.append(cmd)
        # fetch succeeds, merge fast-forwards
        return _Run(0)

    with patch("gptme_runloops.utils.git._run_git", side_effect=fake_run):
        ok = git_pull_with_retry(ws, max_retries=1)

    assert ok is True
    assert seen[0] == ["git", "fetch", "--quiet"]
    assert seen[1] == ["git", "merge", "--ff-only"]
    # Assert a bare `git pull` (the clobber source) is never invoked.
    assert all(len(cmd) < 2 or cmd[1] != "pull" for cmd in seen)


def test_dirty_tree_ff_skip_returns_true_and_does_not_retry():
    """A dirty-tree ff refusal must not clobber and must not retry-storm."""
    ws = Path("/tmp/ws")
    calls = []
    # Real git stderr when uncommitted local changes would be overwritten.
    dirty_stderr = (
        "error: Your local changes to the following files would be overwritten by merge:\n"
        "\tsome_file.py\n"
        "Please commit your changes or stash them before you merge.\n"
        "Aborting"
    )

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if len(cmd) > 1 and cmd[1] == "fetch":
            return _Run(0)
        return _Run(1, stderr=dirty_stderr)

    with patch("gptme_runloops.utils.git._run_git", side_effect=fake_run):
        ok = git_pull_with_retry(ws, max_retries=3)

    # The dirty tree is the SAFE outcome: nothing was clobbered, pre_run may
    # continue, and we do not hammer retries on a non-transient refusal.
    assert ok is True
    assert len(calls) == 2  # fetch + one ff-only, no retry loop


def test_fetch_failure_retries_then_returns_false():
    """A persistent fetch failure retries then returns False (caller may skip run)."""
    ws = Path("/tmp/ws")
    calls = []

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if len(cmd) > 1 and cmd[1] == "fetch":
            return _Run(1, stderr="could not connect")
        return _Run(0)

    with patch("gptme_runloops.utils.git._run_git", side_effect=fake_run):
        ok = git_pull_with_retry(ws, max_retries=2, retry_delay=0)

    assert ok is False
    assert len(calls) == 2  # exactly two fetch attempts (max_retries)


def test_diverged_branch_ff_failure_returns_false():
    """A diverged branch (not a dirty-tree case) surfaces as False so callers know the workspace is stale."""
    ws = Path("/tmp/ws")
    calls = []
    # Real git stderr when the local branch has diverged from upstream.
    diverged_stderr = "fatal: Not possible to fast-forward, aborting."

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if len(cmd) > 1 and cmd[1] == "fetch":
            return _Run(0)
        return _Run(1, stderr=diverged_stderr)

    with patch("gptme_runloops.utils.git._run_git", side_effect=fake_run):
        ok = git_pull_with_retry(ws, max_retries=3)

    # Diverged branch means the workspace was NOT updated — report False so
    # the caller can decide whether to proceed with potentially stale code.
    assert ok is False
    assert (
        len(calls) == 2
    )  # fetch + one ff-only attempt, no retry on structural failure


def test_lock_race_merge_failure_retries():
    """An index.lock race on merge retries; if all attempts hit the lock, returns False."""
    ws = Path("/tmp/ws")
    calls = []
    lock_stderr = "fatal: Unable to create '/tmp/ws/.git/index.lock': File exists."

    def fake_run(cmd, cwd, timeout):
        calls.append(cmd)
        if len(cmd) > 1 and cmd[1] == "fetch":
            return _Run(0)
        return _Run(1, stderr=lock_stderr)

    with patch("gptme_runloops.utils.git._run_git", side_effect=fake_run):
        ok = git_pull_with_retry(ws, max_retries=2, retry_delay=0)

    # All retries exhausted on a lock race — should report False (not a silent skip).
    assert ok is False
    # 2 retries = fetch+merge attempts: (fetch, merge) x2
    assert len(calls) == 4


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def clone_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone one commit behind its origin, free of the host's git config."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    # Names a filter that is only defined in the stalled-merge test.
    (origin / ".gitattributes").write_text("new.txt filter=stall\n")
    _git(origin, "add", ".gitattributes")
    _git(origin, "commit", "-q", "-m", "one")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    (origin / "new.txt").write_text("x")
    _git(origin, "add", "new.txt")
    _git(origin, "commit", "-q", "-m", "two")
    return clone


needs_procfs = pytest.mark.skipif(
    not Path("/proc/self/stat").exists(), reason="checks process state in /proc"
)


def _stall_script(path: Path) -> Path:
    path.write_text(
        '#!/bin/sh\necho $$ >> "$0.pids"\nexec sleep 30\n', encoding="utf-8"
    )
    path.chmod(0o755)
    return path


def _assert_all_dead(script: Path, expected: int) -> None:
    pids = Path(f"{script}.pids").read_text(encoding="utf-8").split()
    assert len(pids) == expected
    for pid in pids:
        stat = Path(f"/proc/{pid}/stat")
        # Gone, or a zombie waiting for init to reap it.
        assert (
            not stat.exists()
            or stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z"
        )


def test_real_fast_forward_still_lands(clone_behind: Path) -> None:
    assert git_pull_with_retry(clone_behind, max_retries=1) is True
    assert (clone_behind / "new.txt").exists()


@needs_procfs
def test_stalled_fetch_times_out_and_retries(
    clone_behind: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote that never answers must not hold the run lock forever."""
    script = _stall_script(tmp_path / "stall")
    _git(clone_behind, "config", "remote.origin.uploadpack", str(script))
    monkeypatch.setattr(git_utils, "FETCH_TIMEOUT_S", 1.0)

    start = time.monotonic()
    assert git_pull_with_retry(clone_behind, max_retries=2, retry_delay=0) is False

    assert time.monotonic() - start < 20
    _assert_all_dead(script, expected=2)


@needs_procfs
def test_stalled_merge_times_out_without_retry(
    clone_behind: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge stalls mid-checkout, while git holds ``index.lock``."""
    script = _stall_script(tmp_path / "smudge")
    _git(clone_behind, "config", "filter.stall.smudge", str(script))
    monkeypatch.setattr(git_utils, "MERGE_TIMEOUT_S", 1.0)

    lock = clone_behind / ".git" / "index.lock"
    lock_held = []
    real_kill = git_utils._kill_process_group

    def recording_kill(proc: subprocess.Popen) -> None:
        lock_held.append(lock.exists())
        real_kill(proc)

    monkeypatch.setattr(git_utils, "_kill_process_group", recording_kill)

    start = time.monotonic()
    assert git_pull_with_retry(clone_behind, max_retries=3, retry_delay=0) is False

    assert time.monotonic() - start < 20
    _assert_all_dead(script, expected=1)
    assert lock_held == [True]
    assert not lock.exists()

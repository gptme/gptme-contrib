"""--delete on scripts/cleanup-worktrees.sh must not destroy local work.

A merged or closed PR is not enough. Uncommitted edits and untracked files
exist only in that directory, and both ``git worktree remove --force`` and the
``rm -rf`` fallback drop them. A clean tree is still removed.

``status.showUntrackedFiles=no`` hides untracked files from a bare
``git status --porcelain``. The script passes ``--untracked-files=normal``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup-worktrees.sh"


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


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


def _fake_gh(tmp: Path, head_oid: str = "") -> Path:
    """Stand-in for gh returning the three --jq fields: number, state, headRefOid."""
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    gh = bindir / "gh"
    line = f"7 MERGED {head_oid}".rstrip()
    gh.write_text(f'#!/usr/bin/env bash\necho "{line}"\n')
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
    # _init sets showUntrackedFiles=all, which would show this. Large repos set no:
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


def test_delete_keeps_checkout_when_status_fails(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "corrupt-status"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-corrupt")
    head_oid = _git(standalone, "rev-parse", "HEAD")
    # Corrupt the index so `git status` fails while branch/remote lookups still work.
    (standalone / ".git" / "index").write_bytes(b"corrupt")

    res = _run(roots, _fake_gh(tmp_path, head_oid))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("checkout with unreadable status was removed")
    if (
        "Deleted: corrupt-status" in res.stdout
        or "cannot read status" not in res.stdout
    ):
        raise AssertionError("checkout with unreadable status was removed")


def test_delete_keeps_standalone_with_commits_ahead_of_pr_head(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-ahead"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-ahead")
    pr_head_oid = _git(standalone, "rev-parse", "HEAD")
    (standalone / "README").write_text("base\nlocal commit\n")
    _git(standalone, "add", "README")
    _git(standalone, "commit", "-m", "local work after PR head")

    res = _run(roots, _fake_gh(tmp_path, pr_head_oid))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("standalone checkout ahead of PR head was removed")
    if "Deleted: standalone-ahead" in res.stdout or "unpushed commit" not in res.stdout:
        raise AssertionError("standalone checkout ahead of PR head was removed")


def test_delete_keeps_standalone_with_stash(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-stashed"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-stashed")
    head_oid = _git(standalone, "rev-parse", "HEAD")
    (standalone / "README").write_text("base\nstashed edit\n")
    _git(standalone, "stash", "push", "-m", "wip")

    res = _run(roots, _fake_gh(tmp_path, head_oid))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("standalone checkout with stashed changes was removed")
    if (
        "Deleted: standalone-stashed" in res.stdout
        or "stashed changes" not in res.stdout
    ):
        raise AssertionError("standalone checkout with stashed changes was removed")


def test_delete_keeps_standalone_when_stash_list_fails(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-bad-stash"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-bad-stash")
    head_oid = _git(standalone, "rev-parse", "HEAD")
    (standalone / "README").write_text("base\nstashed edit\n")
    _git(standalone, "stash", "push", "-m", "wip")
    # Drop the stash commit object so `git stash list` fails while status works.
    stash_oid = _git(standalone, "rev-parse", "refs/stash").strip()
    (standalone / ".git" / "objects" / stash_oid[:2] / stash_oid[2:]).unlink()

    res = _run(roots, _fake_gh(tmp_path, head_oid))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("standalone checkout was removed when stash list fails")
    if (
        "Deleted: standalone-bad-stash" in res.stdout
        or "cannot read stashes" not in res.stdout
    ):
        raise AssertionError("standalone checkout was removed when stash list fails")


def test_delete_keeps_standalone_when_rev_list_fails(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-bad-oid"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-bad-oid")

    res = _run(roots, _fake_gh(tmp_path, "deadbeef" * 5))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("standalone checkout was removed when rev-list fails")
    if (
        "Deleted: standalone-bad-oid" in res.stdout
        or "cannot verify local commits" not in res.stdout
    ):
        raise AssertionError("standalone checkout was removed when rev-list fails")


def test_delete_keeps_standalone_when_head_oid_missing(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-no-oid"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-no-oid")

    res = _run(roots, _fake_gh(tmp_path, ""))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError(
            "standalone checkout was removed when headRefOid is missing"
        )
    if (
        "Deleted: standalone-no-oid" in res.stdout
        or "missing or invalid PR headRefOid" not in res.stdout
    ):
        raise AssertionError(
            "standalone checkout was removed when headRefOid is missing"
        )


def test_delete_removes_squash_merged_standalone_with_pruned_remote(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-squash"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-squash-merged")
    (standalone / "README").write_text("base\npr commit\n")
    _git(standalone, "add", "README")
    _git(standalone, "commit", "-m", "PR commit")
    pr_head_oid = _git(standalone, "rev-parse", "HEAD")
    # No refs/remotes/origin/pr-squash-merged exists (simulating pruned remote branch
    # after a squash merge). HEAD matches PR headRefOid so it is safe to delete.

    res = _run(roots, _fake_gh(tmp_path, pr_head_oid))
    if (
        res.returncode != 0
        or standalone.exists()
        or "Deleted: standalone-squash" not in res.stdout
    ):
        raise AssertionError(
            "squash-merged standalone checkout with pruned remote should be removed"
        )


@pytest.mark.parametrize("ref_kind", ["branch", "tag"])
def test_delete_keeps_standalone_with_unpushed_commit_off_head(
    tmp_path: Path, ref_kind: str
) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-side"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-side")
    pr_head_oid = _git(standalone, "rev-parse", "HEAD")
    _git(standalone, "checkout", "-b", "side")
    (standalone / "README").write_text("base\nside work\n")
    _git(standalone, "commit", "-am", "local work off HEAD")
    if ref_kind == "tag":
        _git(standalone, "tag", "local-tag")
    _git(standalone, "checkout", "pr-side")
    if ref_kind == "tag":
        _git(standalone, "branch", "-D", "side")

    res = _run(roots, _fake_gh(tmp_path, pr_head_oid))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError(f"checkout with an unpushed {ref_kind} was removed")
    if "1 unpushed commit" not in res.stdout:
        raise AssertionError(f"checkout with an unpushed {ref_kind} was removed")


def test_delete_keeps_standalone_when_head_oid_is_not_a_sha(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-ref-oid"
    _init(standalone)
    _git(standalone, "checkout", "-b", "pr-ref-oid")

    # "HEAD" resolves as a revision, so it would hide every commit on HEAD.
    res = _run(roots, _fake_gh(tmp_path, "HEAD"))
    if res.returncode != 0 or not standalone.is_dir():
        raise AssertionError("checkout with an invalid headRefOid was removed")
    if "missing or invalid PR headRefOid" not in res.stdout:
        raise AssertionError("checkout with an invalid headRefOid was removed")


def test_delete_keeps_standalone_that_other_worktrees_live_off(tmp_path: Path) -> None:
    roots = tmp_path / "checkouts"
    standalone = roots / "standalone-host"
    _init(standalone)
    head_oid = _git(standalone, "rev-parse", "HEAD")
    linked = tmp_path / "elsewhere" / "open work"
    _git(standalone, "worktree", "add", "-b", "open-work", str(linked))

    res = _run(roots, _fake_gh(tmp_path, head_oid))
    assert res.returncode == 0, res.stderr
    assert f"used by worktree(s): {linked.resolve()}" in res.stdout
    assert _git(linked, "status", "--porcelain") == ""

    # A locked worktree counts while its directory is away (an unmounted drive).
    _git(standalone, "worktree", "lock", "--reason", "on a USB drive", str(linked))
    shutil.rmtree(linked)
    res = _run(roots, _fake_gh(tmp_path, head_oid))
    assert res.returncode == 0, res.stderr
    assert f"used by worktree(s): {linked.resolve()}" in res.stdout
    assert standalone.is_dir()

    # Unlocked, a worktree whose directory is gone doesn't hold the clone back.
    _git(standalone, "worktree", "unlock", str(linked))
    res = _run(roots, _fake_gh(tmp_path, head_oid))
    assert res.returncode == 0, res.stderr
    assert not standalone.exists()

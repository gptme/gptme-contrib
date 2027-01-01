"""The global pre-push hook calls ``git lfs pre-push`` only for new LFS pointers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_pre_push_chains_repo_hook import HOOK, _git, _repo, _run

POINTER = (
    "version https://git-lfs.github.com/spec/v1\n"
    "oid sha256:c7c736d8e4b4415fce19d5370ea75f73b46b000d812449adf61a68bbdd0fa0de\n"
    "size 22825\n"
)
ZERO = "0" * 40


@pytest.fixture
def lfs(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Environment with a ``git-lfs`` that records what the hook hands to it."""
    log = tmp_path / "lfs.log"
    log.touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "git-lfs"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\ncat >> "{log}"\n')
    stub.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}, log


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "-c", "commit.gpgSign=false", "commit", "--no-verify", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _push(repo: Path, env: dict[str, str], sha: str, remote_sha: str = ZERO) -> None:
    line = f"refs/heads/feat {sha} refs/heads/feat {remote_sha}\n"
    result = _run(repo, sha, env, stdin=line)
    assert result.returncode == 0, result.stderr


def test_ordinary_push_makes_no_lfs_call(
    tmp_path: Path, lfs: tuple[dict[str, str], Path]
) -> None:
    env, log = lfs
    repo, _ = _repo(tmp_path, None)
    sha = _commit(repo, "notes.md", "see version https://git-lfs.github.com/spec/v1\n")
    _push(repo, env, sha)
    assert log.read_text() == ""


@pytest.mark.parametrize(
    ("commits", "pointer", "asks"),
    [(5_000, False, False), (5_000, True, True), (20_001, False, True)],
)
def test_new_branch_of_a_large_repository(
    tmp_path: Path,
    lfs: tuple[dict[str, str], Path],
    commits: int,
    pointer: bool,
    asks: bool,
) -> None:
    """A new branch has no old tip on the server, so its whole history is read."""
    env, log = lfs
    repo, _ = _repo(tmp_path, None)
    text = POINTER if pointer else "plain\n"
    stream = [f"blob\nmark :1\ndata {len(text)}\n{text}\n"]
    for i in range(commits):
        stream.append(
            f"commit refs/heads/long\ncommitter T <t@example.com> {1_700_000_000 + i} +0000\n"
            "data 1\nx\n" + ("M 100644 :1 file\n" if i == 0 else "") + "\n"
        )
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input="".join(stream),
        text=True,
        check=True,
    )
    # The mass-deletion guard asks the (made-up) server about history this long.
    env = {**env, "ALLOW_MASS_DELETE": "1", "MASS_DELETE_LS_REMOTE_TIMEOUT": "1"}
    _push(repo, env, _git(repo, "rev-parse", "long"))
    assert (log.read_text() != "") is asks


def test_new_pointer_is_uploaded(
    tmp_path: Path, lfs: tuple[dict[str, str], Path]
) -> None:
    env, log = lfs
    repo, base = _repo(tmp_path, None)
    _commit(repo, "image.png", POINTER)
    # In the middle of the range, and gone again at its tip.
    _git(repo, "rm", "-q", "image.png")
    sha = _commit(repo, "g", "y\n")
    _push(repo, env, sha, base)
    assert log.read_text().splitlines()[0].startswith("pre-push mirror ")
    assert sha in log.read_text()


def test_pointer_the_remote_already_has(
    tmp_path: Path, lfs: tuple[dict[str, str], Path]
) -> None:
    env, log = lfs
    repo, _ = _repo(tmp_path, None)
    pushed = _commit(repo, "image.png", POINTER)
    sha = _commit(repo, "g", "y\n")
    _push(repo, env, sha, pushed)
    assert log.read_text() == ""
    # A new branch: tracking refs alone cannot prove it has the pointer.
    url = "git@example.com:o/r.git"  # what _run pushes to
    _git(repo, "remote", "add", "mirror", url)
    _git(repo, "update-ref", "refs/remotes/mirror/main", pushed)
    _push(repo, env, sha)
    assert sha in log.read_text()
    log.write_text("")
    # Fetched from elsewhere, it says nothing about the push target.
    _git(repo, "remote", "set-url", "mirror", "git@example.com:upstream/r.git")
    _git(repo, "remote", "set-url", "--push", "mirror", url)
    _push(repo, env, sha)
    assert sha in log.read_text()
    log.write_text("")
    # Nor does a remote whose name continues this one's.
    _git(repo, "remote", "set-url", "mirror", url)
    _git(repo, "update-ref", "-d", "refs/remotes/mirror/main")
    # Git 2.56 rejects adding overlapping remote names. Seed the legacy config
    # directly so the regression still covers repositories created by older Git.
    _git(repo, "config", "remote.mirror/fork.url", "git@example.com:fork/r.git")
    _git(
        repo,
        "config",
        "remote.mirror/fork.fetch",
        "+refs/heads/*:refs/remotes/mirror/fork/*",
    )
    _git(repo, "update-ref", "refs/remotes/mirror/fork/main", pushed)
    _push(repo, env, sha)
    assert sha in log.read_text()
    log.write_text("")
    _git(repo, "update-ref", "-d", "refs/remotes/mirror/fork/main")
    _git(repo, "remote", "remove", "mirror/fork")
    # Neither does another remote's ref.
    _git(repo, "remote", "set-url", "mirror", url)
    _git(repo, "update-ref", "refs/remotes/other/main", pushed)
    _push(repo, env, sha)
    assert sha in log.read_text()


@pytest.mark.parametrize("existing_branch", [False, True])
def test_remote_url_change_does_not_hide_unuploaded_pointers(
    tmp_path: Path,
    lfs: tuple[dict[str, str], Path],
    existing_branch: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the actual hook, but not the developer's global guard settings.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    env, log = lfs
    repo, base = _repo(tmp_path, None)
    sha = _commit(repo, "image.png", POINTER)
    old = tmp_path / "old.git"
    new = tmp_path / "new.git"
    for destination in (old, new):
        _git(repo, "init", "--bare", "-q", str(destination))
    # Seed the fixtures without the machine's global hooks. The push under test
    # below installs and executes the real hook with Git's actual stdin tuple.
    _git(
        repo,
        "-c",
        "core.hooksPath=/dev/null",
        "push",
        str(old),
        f"{sha}:refs/heads/feat",
    )
    if existing_branch:
        _git(
            repo,
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            str(new),
            f"{base}:refs/heads/feat",
        )
    _git(repo, "remote", "add", "mirror", str(old))
    _git(repo, "fetch", "mirror")
    assert _git(repo, "rev-parse", "refs/remotes/mirror/feat") == sha
    _git(repo, "remote", "set-url", "mirror", str(new))
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={HOOK.parent}",
            "push",
            "-u",
            "mirror",
            "HEAD:refs/heads/feat",
        ],
        cwd=repo,
        env={
            **os.environ,
            **env,
            "COORDINATION_DB": str(tmp_path / "coord.db"),
            "AGENT_WORKSPACE": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert _git(new, "rev-parse", "refs/heads/feat") == sha
    assert log.read_text().startswith(f"pre-push mirror {new}\n")
    assert sha in log.read_text()


def test_deleting_a_branch_makes_no_lfs_call(
    tmp_path: Path, lfs: tuple[dict[str, str], Path]
) -> None:
    env, log = lfs
    repo, head = _repo(tmp_path, None)
    _commit(repo, "image.png", POINTER)
    result = _run(repo, head, env, stdin=f"(delete) {ZERO} refs/heads/feat {head}\n")
    assert result.returncode == 0, result.stderr
    assert log.read_text() == ""


def test_a_range_git_cannot_read_is_left_to_lfs(
    tmp_path: Path, lfs: tuple[dict[str, str], Path]
) -> None:
    env, log = lfs
    repo, _ = _repo(tmp_path, None)
    blob = _git(repo, "rev-parse", "HEAD:f")
    sha = _commit(repo, "g", "y\n")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    _run(repo, sha, env)
    assert sha in log.read_text()


@pytest.mark.parametrize(
    ("content", "lfs_exit", "done"),
    [("plain\n", 1, "1"), (POINTER, 0, "1"), (POINTER, 1, "")],
)
def test_repo_hook_is_told_whether_lfs_is_done(
    tmp_path: Path,
    lfs: tuple[dict[str, str], Path],
    content: str,
    lfs_exit: int,
    done: str,
) -> None:
    env, _ = lfs
    seen = tmp_path / "seen"
    repo, _ = _repo(
        tmp_path, f'#!/bin/sh\necho "done=$BOB_LFS_PREPUSH_DONE" > "{seen}"\n'
    )
    with (tmp_path / "bin" / "git-lfs").open("a") as stub:
        stub.write(f"exit {lfs_exit}\n")
    sha = _commit(repo, "file", content)
    _push(repo, env, sha)
    assert seen.read_text() == f"done={done}\n"

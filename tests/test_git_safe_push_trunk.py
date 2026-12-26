"""Tests for git-safe-push-master / git-safe-pull trunk derivation.

The regression this file exists to prevent: the scripts used to hardcode the
trunk branch to ``master`` (``origin/master``, ``refs/heads/master``, and a
``CURRENT_BRANCH != master`` guard). A fork whose default branch is ``main``
(GitHub's default since 2020) would target a non-existent ``origin/master`` and
refuse to run. These tests build ``main``-default fixture repos and assert the
scripts derive the trunk instead of assuming ``master``.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_PUSH = REPO_ROOT / "scripts" / "git" / "git-safe-push-master"
SAFE_PULL = REPO_ROOT / "scripts" / "git" / "git-safe-pull"


def _git(*args: str, cwd: Path, **kw) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, **kw)


def _init_repo(path: Path, branch: str) -> None:
    _git("init", "-b", branch, str(path), cwd=path.parent, check=True)
    _git("config", "user.email", "test@test.com", cwd=path, check=True)
    _git("config", "user.name", "Test", cwd=path, check=True)
    # Neutralize any global hooks (e.g. identity allowlists) for the fixture.
    _git("config", "core.hooksPath", "/dev/null", cwd=path, check=True)


def _commit(path: Path, name: str, content: str, msg: str) -> None:
    (path / name).write_text(content)
    _git("add", name, cwd=path, check=True)
    _git("commit", "-m", msg, cwd=path, check=True)


@pytest.fixture
def remote_and_clone(tmp_path: Path):
    """A bare remote on the given default branch + a clone with origin/HEAD set.

    Returns a factory: ``make(branch) -> clone_path``.
    """

    def make(branch: str) -> Path:
        bare = tmp_path / f"remote-{branch}.git"
        _git("init", "--bare", "-b", branch, str(bare), cwd=tmp_path, check=True)

        seed = tmp_path / f"seed-{branch}"
        seed.mkdir()
        _init_repo(seed, branch)
        _commit(seed, "README.md", "init\n", "init")
        _git("remote", "add", "origin", str(bare), cwd=seed, check=True)
        _git("push", "-u", "origin", branch, cwd=seed, check=True)

        clone = tmp_path / f"clone-{branch}"
        _git("clone", str(bare), str(clone), cwd=tmp_path, check=True)
        _git("config", "user.email", "test@test.com", cwd=clone, check=True)
        _git("config", "user.name", "Test", cwd=clone, check=True)
        _git("config", "core.hooksPath", "/dev/null", cwd=clone, check=True)
        return clone

    return make


def _run(
    script: Path,
    cwd: Path,
    env_extra: dict | None = None,
    args: tuple[str, ...] = (),
):
    env = os.environ.copy()
    env["GIT_SAFE_PUSH_LOCK_TIMEOUT"] = "10"
    env["GIT_SAFE_PULL_LOCK_TIMEOUT"] = "10"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [str(script), *args], cwd=cwd, capture_output=True, text=True, env=env
    )


def _remote_head(clone: Path, branch: str) -> str:
    return _git("rev-parse", f"origin/{branch}", cwd=clone).stdout.strip()


def _bare_head(clone: Path, branch: str) -> str:
    """SHA of the fixture's bare remote branch, bypassing the clone's tracking ref."""
    bare = clone.parent / f"remote-{branch}.git"
    return _git("rev-parse", f"refs/heads/{branch}", cwd=bare).stdout.strip()


def _rejecting_path(tmp_path: Path) -> tuple[str, Path]:
    """PATH with git/flock wrappers that log their argv and refuse to run."""
    bin_dir = tmp_path / "reject-bin"
    bin_dir.mkdir()
    log = tmp_path / "reject.log"
    for name in ("git", "flock"):
        wrapper = bin_dir / name
        wrapper.write_text(f'#!/bin/bash\necho "{name} $*" >> "{log}"\nexit 97\n')
        wrapper.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}", log


def test_scripts_exist_and_executable():
    for s in (SAFE_PUSH, SAFE_PULL):
        assert s.exists()
        assert os.access(s, os.X_OK)


def test_push_derives_main_trunk(remote_and_clone):
    """On a main-default clone, push publishes to origin/main (not origin/master)."""
    clone = remote_and_clone("main")
    before = _remote_head(clone, "main")
    _commit(clone, "feature.txt", "work\n", "feat: add feature")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    after = _remote_head(clone, "main")
    assert after != before, "origin/main did not advance"
    # Local main now matches what we pushed.
    local = _git("rev-parse", "HEAD", cwd=clone).stdout.strip()
    assert local == after
    assert "master" not in res.stdout, res.stdout


def test_push_still_works_on_master_default(remote_and_clone):
    """Back-compat: a master-default repo still publishes to origin/master."""
    clone = remote_and_clone("master")
    before = _remote_head(clone, "master")
    _commit(clone, "feature.txt", "work\n", "feat: add feature")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    assert _remote_head(clone, "master") != before


def test_push_guard_names_derived_trunk(remote_and_clone):
    """Running on a non-trunk branch errors, naming the derived trunk."""
    clone = remote_and_clone("main")
    _git("checkout", "-b", "feature", cwd=clone, check=True)
    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 2
    assert "main" in res.stderr
    assert "feature" in res.stderr


def test_push_trunk_env_override(remote_and_clone):
    """GIT_SAFE_TRUNK overrides derivation."""
    clone = remote_and_clone("main")
    # HEAD is on main; force the guard to expect a different (wrong) trunk.
    res = _run(SAFE_PUSH, clone, {"GIT_SAFE_TRUNK": "master"})
    assert res.returncode == 2
    assert "master" in res.stderr  # guard uses the overridden trunk name


def test_pull_fast_forwards_on_main(remote_and_clone):
    """git-safe-pull fast-forwards a behind main-default clone."""
    clone = remote_and_clone("main")
    # Advance origin/main from a second clone.
    other = _git("rev-parse", "--show-toplevel", cwd=clone).stdout.strip()
    other_clone = Path(other).parent / "other"
    _git(
        "clone",
        str(Path(other).parent / "remote-main.git"),
        str(other_clone),
        cwd=Path(other).parent,
        check=True,
    )
    _git("config", "user.email", "t@t.com", cwd=other_clone, check=True)
    _git("config", "user.name", "T", cwd=other_clone, check=True)
    _git("config", "core.hooksPath", "/dev/null", cwd=other_clone, check=True)
    _commit(other_clone, "upstream.txt", "up\n", "feat: upstream change")
    _git("push", "origin", "main", cwd=other_clone, check=True)

    res = _run(SAFE_PULL, clone)
    assert res.returncode == 0, res.stderr
    assert (clone / "upstream.txt").exists(), "fast-forward did not land upstream file"


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_prints_usage_and_exits_zero_without_publishing(remote_and_clone, flag):
    """Help is a pure read: exit 0, Usage on stdout, remote untouched."""
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "work\n", "feat: unpublished")
    before = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone, args=(flag,))
    assert res.returncode == 0, res.stderr
    assert "Usage" in res.stdout, res.stdout
    assert _bare_head(clone, "main") == before


@pytest.mark.parametrize("arg", ["--bogus", "main", "--force"])
def test_unknown_args_print_usage_and_exit_two_without_publishing(
    remote_and_clone, arg
):
    """Unknown or positional args are rejected: exit 2, Usage on stderr, remote untouched."""
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "work\n", "feat: unpublished")
    before = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone, args=(arg,))
    assert res.returncode == 2, res.stdout
    assert "Usage" in res.stderr, res.stderr
    assert _bare_head(clone, "main") == before


@pytest.mark.parametrize(
    ("args", "expected_rc"),
    [
        (("-h",), 0),
        (("--help",), 0),
        (("--dry-run", "--help"), 0),
        (("--bogus",), 2),
        (("main",), 2),
        (("--force",), 2),
    ],
)
def test_help_and_unknown_args_never_invoke_git_or_flock(tmp_path, args, expected_rc):
    """Argument handling runs before any git/flock call, so it works outside a repo."""
    path, log = _rejecting_path(tmp_path)
    res = _run(SAFE_PUSH, tmp_path, env_extra={"PATH": path}, args=args)
    assert res.returncode == expected_rc, res.stderr
    assert "Usage" in (res.stdout + res.stderr)
    assert not log.exists(), f"git/flock was invoked: {log.read_text()}"


FORBIDDEN_PUBLISH = {"commit-tree", "push", "update-ref"}


def _git_spy(tmp_path: Path) -> tuple[str, Path]:
    """PATH with a git wrapper that logs each subcommand, refuses the publish/ref-write
    ones, and passes everything else through to the real git."""
    real_git = shutil.which("git")
    bin_dir = tmp_path / "spy-bin"
    bin_dir.mkdir()
    log = tmp_path / "spy.log"
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/bash\n"
        f'echo "$1" >> "{log}"\n'
        'case "$1" in commit-tree|push|update-ref) exit 97 ;; esac\n'
        f'exec "{real_git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}", log


def _git_subcommands(log: Path) -> set[str]:
    return set(log.read_text(encoding="utf-8").split()) if log.exists() else set()


def _local_state(clone: Path) -> tuple[str, str, str]:
    """HEAD, index entries, and worktree status: what a dry run must not change."""
    return (
        _git("rev-parse", "HEAD", cwd=clone).stdout,
        _git("ls-files", "-s", cwd=clone).stdout,
        _git("status", "--porcelain", cwd=clone).stdout,
    )


def _advance_remote(clone: Path, branch: str, name: str, content: str) -> None:
    """Publish a commit to the fixture remote from a second clone, not ``clone``."""
    other = clone.parent / f"other-{branch}-{name}"
    _git(
        "clone",
        str(clone.parent / f"remote-{branch}.git"),
        str(other),
        cwd=clone.parent,
        check=True,
    )
    _git("config", "user.email", "t@t.com", cwd=other, check=True)
    _git("config", "user.name", "T", cwd=other, check=True)
    _git("config", "core.hooksPath", "/dev/null", cwd=other, check=True)
    _commit(other, name, content, f"feat: upstream {name}")
    _git("push", "origin", branch, cwd=other, check=True)


def test_dry_run_linear_fast_path_fetches_but_never_publishes(
    remote_and_clone, tmp_path
):
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "work\n", "feat: local")
    before_remote = _bare_head(clone, "main")
    before_local = _local_state(clone)
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert "fast-forward" in res.stdout
    tree = res.stdout.split("(tree ", 1)[1].split(")", 1)[0]
    assert _git("cat-file", "-t", tree, cwd=clone, check=True).stdout.strip() == "tree"
    assert _bare_head(clone, "main") == before_remote
    assert _local_state(clone) == before_local
    called = _git_subcommands(log)
    assert {"fetch", "merge-tree"} <= called, called
    assert not called & FORBIDDEN_PUBLISH, called


def test_dry_run_diverged_disjoint_squash_path_is_read_only(remote_and_clone, tmp_path):
    """Remote and local changed different files: squash path computes a merge tree
    but must not commit, push, or materialize the upstream file locally."""
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "work\n", "feat: local")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    before_remote = _bare_head(clone, "main")
    before_local = _local_state(clone)
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert _bare_head(clone, "main") == before_remote
    assert _local_state(clone) == before_local
    assert "squash" in res.stdout
    tree = res.stdout.split("(tree ", 1)[1].split(")", 1)[0]
    assert _git("cat-file", "-t", tree, cwd=clone, check=True).stdout.strip() == "tree"
    assert not (clone / "upstream.txt").exists(), "dry run materialized upstream path"
    called = _git_subcommands(log)
    assert {"fetch", "merge-tree"} <= called, called
    assert not called & FORBIDDEN_PUBLISH, called


def test_dry_run_conflict_exits_one_naming_path(remote_and_clone, tmp_path):
    clone = remote_and_clone("main")
    _commit(clone, "README.md", "local\n", "feat: local edit")
    _advance_remote(clone, "main", "README.md", "upstream\n")
    before_remote = _bare_head(clone, "main")
    before_local = _local_state(clone)
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 1, res.stdout + res.stderr
    assert "README.md" in res.stderr, res.stderr
    assert _bare_head(clone, "main") == before_remote
    assert _local_state(clone) == before_local
    assert not _git_subcommands(log) & FORBIDDEN_PUBLISH


def test_dry_run_already_in_sync_exits_zero(remote_and_clone, tmp_path):
    clone = remote_and_clone("main")
    before_remote = _bare_head(clone, "main")
    before_local = _local_state(clone)
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert _bare_head(clone, "main") == before_remote
    assert _local_state(clone) == before_local
    assert not _git_subcommands(log) & FORBIDDEN_PUBLISH


@pytest.mark.parametrize("args", [("--dry-run", "--bogus"), ("--bogus", "--help")])
def test_invalid_argument_combinations_never_invoke_git(tmp_path, args):
    path, log = _rejecting_path(tmp_path)
    res = _run(SAFE_PUSH, tmp_path, env_extra={"PATH": path}, args=args)
    assert res.returncode == 2
    assert "Usage" in res.stderr
    assert not log.exists()


def test_dry_run_preserves_staged_unstaged_and_untracked_content(remote_and_clone):
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "committed\n", "feat: local")
    (clone / "feature.txt").write_text("staged\n")
    _git("add", "feature.txt", cwd=clone, check=True)
    (clone / "feature.txt").write_text("unstaged\n")
    (clone / "untracked.txt").write_text("private\n")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    index = clone / ".git" / "index"
    before_local = _local_state(clone)
    before_index = index.read_bytes()
    before_remote = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert index.read_bytes() == before_index
    assert _local_state(clone) == before_local
    assert (clone / "feature.txt").read_text() == "unstaged\n"
    assert (clone / "untracked.txt").read_text() == "private\n"
    assert not (clone / "upstream.txt").exists()
    assert _bare_head(clone, "main") == before_remote


def test_dry_run_does_not_reset_trunk_when_only_merge_commits_remain(
    remote_and_clone, tmp_path
):
    clone = remote_and_clone("main")
    _git("checkout", "-b", "side", cwd=clone, check=True)
    _commit(clone, "side.txt", "side\n", "feat: side")
    _git("push", "origin", "side:main", cwd=clone, check=True)
    _git("checkout", "main", cwd=clone, check=True)
    _git("merge", "--no-ff", "side", "-m", "merge side", cwd=clone, check=True)
    before_local = _local_state(clone)
    before_remote = _bare_head(clone, "main")
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert "would reset" in res.stdout
    assert _local_state(clone) == before_local
    assert _bare_head(clone, "main") == before_remote
    assert not _git_subcommands(log) & FORBIDDEN_PUBLISH


@pytest.mark.parametrize("arg", ["--bogus", "--dry-run", "main"])
def test_pull_rejects_unknown_arguments_before_git_or_lock(tmp_path, arg):
    path, log = _rejecting_path(tmp_path)
    res = _run(SAFE_PULL, tmp_path, env_extra={"PATH": path}, args=(arg,))
    assert res.returncode == 2
    assert "unknown argument" in res.stderr
    assert not log.exists()


def test_dry_run_behind_remote_previews_reset_without_moving_trunk(
    remote_and_clone, tmp_path
):
    clone = remote_and_clone("main")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    before_local = _local_state(clone)
    before_remote = _bare_head(clone, "main")
    path, log = _git_spy(tmp_path)

    res = _run(SAFE_PUSH, clone, env_extra={"PATH": path}, args=("--dry-run",))
    assert res.returncode == 0, res.stderr
    assert "behind" in res.stdout
    assert "local-only merge commits" not in res.stdout
    assert _local_state(clone) == before_local
    assert _bare_head(clone, "main") == before_remote
    assert not (clone / "upstream.txt").exists()
    assert not _git_subcommands(log) & FORBIDDEN_PUBLISH


def test_behind_remote_does_not_move_ref_or_revert_upstream(remote_and_clone):
    """Strictly behind: nothing to publish, and nothing may move.

    Regression: moving the ref without the index left the old tree staged, whose
    diff is the inverse of the upstream commit (a later scoped commit published it).
    """
    clone = remote_and_clone("main")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    before_head = _git("rev-parse", "HEAD", cwd=clone).stdout
    reflog_before = _git("reflog", "show", "main", cwd=clone).stdout

    res = _run(SAFE_PUSH, clone)

    assert res.returncode == 0, res.stderr
    assert _git("rev-parse", "HEAD", cwd=clone).stdout == before_head
    assert _git("reflog", "show", "main", cwd=clone).stdout == reflog_before
    assert _git("status", "--porcelain", cwd=clone).stdout == ""
    assert _git("diff", "--cached", "--name-status", cwd=clone).stdout == ""


def test_discarding_merge_only_commits_materializes_index_and_worktree(
    remote_and_clone,
):
    """Diverged but only local merge commits: the ref moves to origin, and the
    index and files must follow, so HEAD, index and worktree stay equal."""
    clone = remote_and_clone("main")
    _git("checkout", "-b", "side", cwd=clone, check=True)
    _commit(clone, "side.txt", "side\n", "feat: side")
    _git("push", "origin", "side:main", cwd=clone, check=True)
    _git("checkout", "main", cwd=clone, check=True)
    _commit(clone, "extra.txt", "extra\n", "feat: extra")
    _git("merge", "--no-ff", "side", "-m", "merge side", cwd=clone, check=True)
    # Publish "extra" as upstream's own commit so the local side has merges only.
    _git("push", "origin", "main", "--force", cwd=clone, check=True)
    _git("reset", "--hard", "HEAD~1", cwd=clone, check=True)
    _git("merge", "--no-ff", "side", "-m", "merge side again", cwd=clone, check=True)
    _advance_remote(clone, "main", "upstream.txt", "up\n")

    res = _run(SAFE_PUSH, clone)

    assert res.returncode == 0, res.stderr
    remote = _git("rev-parse", "origin/main", cwd=clone).stdout
    assert _git("rev-parse", "HEAD", cwd=clone).stdout == remote
    assert _git("status", "--porcelain", cwd=clone).stdout == ""
    assert (clone / "upstream.txt").read_text() == "up\n"
    reflog = _git("reflog", "show", "main", "-1", "--format=%gs", cwd=clone).stdout
    assert "git-safe-push-master" in reflog


@pytest.mark.parametrize("extra_upstream", [False, True])
def test_fast_path_race_already_published_adds_no_empty_squash(
    remote_and_clone, tmp_path: Path, extra_upstream: bool
):
    """A sibling that publishes our commit while the direct push is in flight makes
    that push lose the race. Nothing is left to publish: no empty "squash 0" commit."""
    clone = remote_and_clone("main")
    _commit(clone, "feature.txt", "work\n", "feat: local work")
    local = _git("rev-parse", "HEAD", cwd=clone, check=True).stdout.strip()
    seed = tmp_path / "seed-main"
    publish = "git -c core.hooksPath=/dev/null push -q origin main\n"
    if extra_upstream:
        publish += (
            f"unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE\ncd '{seed}'\n"
            "git pull -q origin main\necho up > upstream.txt\n"
            "git add upstream.txt\ngit commit -q -m 'feat: upstream'\n"
            "git -c core.hooksPath=/dev/null push -q origin main\n"
        )
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text("#!/bin/sh\nset -e\n" + publish)
    hook.chmod(0o755)
    _git("config", "core.hooksPath", str(hooks), cwd=clone, check=True)

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    bare = clone.parent / "remote-main.git"
    subjects = _git("log", "--format=%s", "main", cwd=bare).stdout.splitlines()
    expected = ["feat: local work", "init"]
    if extra_upstream:
        expected.insert(0, "feat: upstream")
    assert subjects == expected
    assert _git("merge-base", "--is-ancestor", local, "main", cwd=bare).returncode == 0
    # The local trunk, index and worktree follow the remote.
    head = _git("rev-parse", "HEAD", cwd=clone, check=True).stdout.strip()
    assert head == _bare_head(clone, "main")
    assert _git("status", "--porcelain", cwd=clone, check=True).stdout == ""
    assert (clone / "upstream.txt").exists() is extra_upstream


def test_skipped_locally_edited_path_leaves_unreconciled_marker(remote_and_clone):
    """A path the materializer skips (the session is editing it) must be recorded
    where that session's next commit can see it, not only in the journal."""
    clone = remote_and_clone("main")
    _commit(clone, "shared.txt", "base\n", "feat: shared")
    _git("push", "origin", "main", cwd=clone, check=True)
    _commit(clone, "local.txt", "local\n", "feat: local")
    (clone / "shared.txt").write_text("session edit\n")
    _advance_remote(clone, "main", "shared.txt", "upstream edit\n")

    res = _run(SAFE_PUSH, clone)

    assert res.returncode == 0, res.stderr
    assert (clone / "shared.txt").read_text() == "session edit\n"
    marker = clone / ".git" / "gsc-unreconciled.tsv"
    rows = [line.split("\t") for line in marker.read_text().splitlines()]
    assert [row[0] for row in rows] == ["shared.txt"]
    assert rows[0][1] != rows[0][2]


def test_diverged_single_commit_keeps_message_and_author(remote_and_clone):
    """One local commit on a diverged trunk is published as itself (rebased), not
    wrapped in "sync: squash 1 local commit(s)": message, trailers, author survive."""
    clone = remote_and_clone("main")
    msg = "feat: local work\n\nWhy it matters.\n\nGit-Session-Id: sess-123"
    (clone / "feature.txt").write_text("work\n")
    _git("add", "feature.txt", cwd=clone, check=True)
    _git(
        "-c",
        "user.name=Original Author",
        "-c",
        "user.email=orig@example.com",
        "commit",
        "-m",
        msg,
        "--date",
        "2020-01-02T03:04:05+00:00",
        cwd=clone,
        check=True,
    )
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    head = _bare_head(clone, "main")
    bare = clone.parent / "remote-main.git"
    show = lambda fmt: _git("log", "-1", f"--format={fmt}", head, cwd=bare).stdout  # noqa: E731
    assert show("%B").strip() == msg
    assert show("%an <%ae>").strip() == "Original Author <orig@example.com>"
    assert show("%at").strip() == "1577934245"  # 2020-01-02T03:04:05Z
    assert show("%P").strip() == upstream
    assert "Rebased 1 commit" in res.stdout and "Squashed" not in res.stdout


def test_diverged_multiple_commits_are_replayed_individually(remote_and_clone):
    """Several local commits are rebased one by one with their own messages and
    trailers, not folded into one "sync: squash" commit."""
    clone = remote_and_clone("main")
    _commit(clone, "a.txt", "a\n", "feat: a\n\nGit-Session-Id: s-a")
    _commit(clone, "b.txt", "b\n", "feat: b\n\nGit-Session-Id: s-b")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    bare = clone.parent / "remote-main.git"
    log = _git("log", "--format=%B%x00", f"{upstream}..main", cwd=bare).stdout
    bodies = [b.strip() for b in log.split("\0") if b.strip()]
    assert bodies == [
        "feat: b\n\nGit-Session-Id: s-b",
        "feat: a\n\nGit-Session-Id: s-a",
    ]
    assert (
        _git("log", "--merges", "--format=%H", f"{upstream}..main", cwd=bare).stdout
        == ""
    )
    assert "Rebased 2 commit(s)" in res.stdout


def test_merge_only_content_falls_back_to_squash(remote_and_clone):
    """A local merge whose tree has content no single commit has (an evil merge)
    cannot be replayed faithfully: publish the squash so no content is lost."""
    clone = remote_and_clone("main")
    base = _git("rev-parse", "HEAD", cwd=clone, check=True).stdout.strip()
    _commit(clone, "a.txt", "a\n", "feat: a")
    _git("checkout", "-q", "-b", "side", base, cwd=clone, check=True)
    _commit(clone, "s.txt", "s\n", "feat: s")
    _git("checkout", "-q", "main", cwd=clone, check=True)
    _git("merge", "-q", "--no-ff", "--no-commit", "side", cwd=clone, check=True)
    (clone / "x.txt").write_text("only in the merge\n")
    _git("add", "x.txt", cwd=clone, check=True)
    _git("commit", "-q", "-m", "merge side", cwd=clone, check=True)
    _advance_remote(clone, "main", "upstream.txt", "up\n")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    bare = clone.parent / "remote-main.git"
    head = _bare_head(clone, "main")
    body = _git("log", "-1", "--format=%B", head, cwd=bare).stdout
    assert body.startswith("sync: squash 2 local commit(s)")
    assert _git("show", f"{head}:x.txt", cwd=bare).stdout == "only in the merge\n"
    assert "Squashed 2 commit(s)" in res.stdout


def _published(clone: Path, upstream: str) -> list[str]:
    """Bodies of the commits published on top of *upstream*, oldest first."""
    bare = clone.parent / "remote-main.git"
    log = _git(
        "log", "--reverse", "--format=%B%x00", f"{upstream}..main", cwd=bare
    ).stdout
    return [b.strip() for b in log.split("\0") if b.strip()]


def test_single_commit_with_merge_only_content_squashes(remote_and_clone):
    """One commit plus a local merge that adds content of its own: that content
    must not be published under the commit's identity (it keeps the squash with
    both session ids)."""
    clone = remote_and_clone("main")
    _commit(clone, "a.txt", "a\n", "feat: a\n\nGit-Session-Id: s-a")
    # Auto-sync style: merge upstream locally, and the merge adds content of its own.
    _advance_remote(clone, "main", "upstream1.txt", "up1\n")
    _git("fetch", "-q", "origin", cwd=clone, check=True)
    _git("merge", "-q", "--no-ff", "--no-commit", "origin/main", cwd=clone, check=True)
    (clone / "x.txt").write_text("x\n")
    _git("add", "x.txt", cwd=clone, check=True)
    _git(
        "commit", "-q", "-m", "merge\n\nGit-Session-Id: s-merge", cwd=clone, check=True
    )
    _advance_remote(clone, "main", "upstream2.txt", "up2\n")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    (body,) = _published(clone, upstream)
    assert body.startswith("sync: squash 1 local commit(s)")
    assert "Git-Session-Ids: s-a, s-merge" in body
    bare = clone.parent / "remote-main.git"
    assert _git("show", "main:x.txt", cwd=bare).stdout == "x\n"
    assert "Squashed" in res.stdout


def test_pick_already_upstream_is_dropped(remote_and_clone):
    clone = remote_and_clone("main")
    _commit(clone, "a.txt", "a\n", "feat: a")
    _commit(clone, "b.txt", "b\n", "feat: b")
    _advance_remote(clone, "main", "a.txt", "a\n")  # same change, published elsewhere
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    assert _published(clone, upstream) == ["feat: b"]


@pytest.mark.parametrize("add_new_commit", [False, True])
def test_replayed_copies_already_upstream_are_not_published_twice(
    remote_and_clone, add_new_commit
):
    """An earlier push published replayed copies of a change and its revert but did
    not update the local ref. The pick-becomes-empty check cannot see the change
    (the revert undid it upstream), so only a patch-id match keeps the pair from
    being published a second time."""
    clone = remote_and_clone("main")
    _commit(clone, "f.txt", "base\n", "chore: base")
    _git("push", "-q", "origin", "main", cwd=clone, check=True)

    for name, content, msg in (
        ("f.txt", "changed\n", "feat: change"),
        ("f.txt", "base\n", "revert: change"),
    ):
        _commit(clone, name, content, msg)
    # The remote already holds copies of those two commits (new SHAs, same patches).
    other = clone.parent / "other-replayed"
    _git(
        "clone",
        str(clone.parent / "remote-main.git"),
        str(other),
        cwd=clone.parent,
        check=True,
    )
    for cfg in (("user.email", "t@t.com"), ("user.name", "T")):
        _git("config", *cfg, cwd=other, check=True)
    _git("config", "core.hooksPath", "/dev/null", cwd=other, check=True)
    _commit(other, "f.txt", "changed\n", "feat: change")
    _commit(other, "f.txt", "base\n", "revert: change")
    _git("push", "-q", "origin", "main", cwd=other, check=True)
    if add_new_commit:
        _commit(clone, "newc.txt", "new\n", "feat: newc")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    assert _published(clone, upstream) == (["feat: newc"] if add_new_commit else [])
    bare = clone.parent / "remote-main.git"
    assert _git("show", "main:f.txt", cwd=bare).stdout == "base\n"
    if add_new_commit:
        assert _git("show", "main:newc.txt", cwd=bare).stdout == "new\n"
    else:
        assert _git("rev-parse", "HEAD", cwd=clone).stdout.strip() == upstream
    assert f"Rebased {int(add_new_commit)} commit(s)" in res.stdout


def test_intentionally_empty_commit_is_kept(remote_and_clone):
    clone = remote_and_clone("main")
    _git(
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "chore: marker\n\nGit-Session-Id: s-e",
        cwd=clone,
        check=True,
    )
    _commit(clone, "b.txt", "b\n", "feat: b")
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    assert _published(clone, upstream) == [
        "chore: marker\n\nGit-Session-Id: s-e",
        "feat: b",
    ]


def test_conflicting_pick_falls_back_to_squash(remote_and_clone):
    """Local changes README and reverts it; upstream also changes README. The merge
    is clean (no net local change) but replaying the first pick conflicts."""
    clone = remote_and_clone("main")
    _commit(clone, "README.md", "local\n", "feat: try")
    _commit(clone, "README.md", "init\n", "revert: try")
    _commit(clone, "b.txt", "b\n", "feat: b")
    other = clone.parent / "other-conflict"
    _git(
        "clone",
        str(clone.parent / "remote-main.git"),
        str(other),
        cwd=clone.parent,
        check=True,
    )
    _git("config", "core.hooksPath", "/dev/null", cwd=other, check=True)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "noop",
        cwd=other,
        check=True,
    )
    (other / "README.md").write_text("upstream\n")
    _git("add", "README.md", cwd=other, check=True)
    _git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "-m",
        "up",
        cwd=other,
        check=True,
    )
    _git("push", "-q", "origin", "main", cwd=other, check=True)
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    (body,) = _published(clone, upstream)
    assert body.startswith("sync: squash 3 local commit(s)")
    bare = clone.parent / "remote-main.git"
    assert _git("show", "main:README.md", cwd=bare).stdout == "upstream\n"
    assert _git("show", "main:b.txt", cwd=bare).stdout == "b\n"


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
def test_show_signature_config_does_not_break_replay(remote_and_clone, tmp_path):
    """log.showSignature=true prints verification text into `git log --format`
    output; the script must not read it as author or message."""
    clone = remote_and_clone("main")
    key = tmp_path / "signkey"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True
    )
    allowed = tmp_path / "allowed"
    allowed.write_text(f"test@test.com {(tmp_path / 'signkey.pub').read_text()}")
    for k, v in {
        "gpg.format": "ssh",
        "user.signingkey": str(key),
        "gpg.ssh.allowedSignersFile": str(allowed),
        "log.showSignature": "true",
    }.items():
        _git("config", k, v, cwd=clone, check=True)
    (clone / "a.txt").write_text("a\n")
    _git("add", "a.txt", cwd=clone, check=True)
    _git("commit", "-q", "-S", "-m", "feat: signed", cwd=clone, check=True)
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    upstream = _bare_head(clone, "main")

    res = _run(SAFE_PUSH, clone)
    assert res.returncode == 0, res.stderr
    assert _published(clone, upstream) == ["feat: signed"]
    bare = clone.parent / "remote-main.git"
    assert (
        _git("log", "-1", "--format=%an <%ae>", "main", cwd=bare).stdout.strip()
        == "Test <test@test.com>"
    )


def test_empty_message_commit_never_reads_caller_stdin(remote_and_clone):
    """`commit-tree -m ""` falls back to reading stdin: an empty-message commit must
    be published with its empty message, not the caller's stdin (or hang on it)."""
    clone = remote_and_clone("main")
    (clone / "a.txt").write_text("a\n")
    _git("add", "a.txt", cwd=clone, check=True)
    _git("commit", "-q", "--allow-empty-message", "-m", "", cwd=clone, check=True)
    _advance_remote(clone, "main", "upstream.txt", "up\n")
    upstream = _bare_head(clone, "main")

    env = os.environ.copy()
    env["GIT_SAFE_PUSH_LOCK_TIMEOUT"] = "10"
    res = subprocess.run(
        [str(SAFE_PUSH)],
        cwd=clone,
        capture_output=True,
        text=True,
        env=env,
        input="text from caller stdin\n",
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    bare = clone.parent / "remote-main.git"
    assert (
        _git("rev-list", "--count", f"{upstream}..main", cwd=bare).stdout.strip() == "1"
    )
    assert _git("log", "-1", "--format=%B", "main", cwd=bare).stdout.strip() == ""
    assert _git("show", "main:a.txt", cwd=bare).stdout == "a\n"

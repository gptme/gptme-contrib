"""Worktree and remote-ref changes that land within one timestamp tick."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
from gptme_agent_events.gitwatch import GitWatcher

ENV = {
    **{k: v for k, v in os.environ.items() if k not in {"GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"}},
    # Fixtures must not inherit signing or session-stamping hooks from the host.
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, msg: str, session: str | None = None) -> str:
    (repo / "f.txt").write_text(msg)
    git("add", "f.txt", cwd=repo)
    body = msg + (f"\n\nGit-Session-Id: {session}" if session else "")
    git("commit", "-q", "-m", body, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git("init", "-q", "-b", "main", cwd=r)
    git("remote", "add", "origin", "git@github.com:gptme/gptme.git", cwd=r)
    return r.resolve()


def test_worktree_swapped_in_same_tick_is_seen_by_hot_poll(repo, tmp_path):
    commit(repo, "base", "s0")
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    w.poll()
    wtd = common / "worktrees"
    wt1 = tmp_path / "wt1"
    git("worktree", "add", "-q", "-b", "f1", str(wt1), cwd=repo)
    commit(wt1, "c1", "s1")
    assert [e.session for e in w.poll()] == ["s1"]
    before = wtd.stat().st_mtime_ns
    # One worktree removed and another added: nlink is unchanged, and when both
    # land in one timestamp tick so is mtime_ns.
    git("worktree", "remove", str(wt1), cwd=repo)
    wt2 = tmp_path / "wt2"
    git("worktree", "add", "-q", "-b", "f2", str(wt2), cwd=repo)
    sha = commit(wt2, "c2", "s2")
    os.utime(wtd, ns=(before, before))
    assert [e.detail["sha"] for e in w.poll()] == [sha[:12]]


@pytest.mark.parametrize("packed", [False, True])
def test_push_in_same_tick_is_reported_by_full_sweep(repo, tmp_path, packed):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    git("push", "-q", "origin", "main", cwd=repo)
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    w.poll()
    rd = common / "refs" / "remotes" / "origin"
    before = rd.stat().st_mtime_ns
    commit(repo, "c2", "s2")
    git("push", "-q", "origin", "main", cwd=repo)
    os.utime(rd, ns=(before, before))  # same tick as the previous refs update
    assert [e.kind for e in w.poll()] == ["commit"]  # hot poll cannot see it
    if packed:
        git("pack-refs", "--all", "--prune", cwd=repo)
        if rd.exists():
            rd.rmdir()  # older Git versions leave empty loose-ref directories
        assert not rd.exists()
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("push", "s2")]
    assert w.poll(rediscover=True) == []  # not reported twice


def test_full_sweep_skips_remote_reflogs_untouched_since_last_sweep(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    git("push", "-q", "origin", "main", "main:stale/old", cwd=repo)
    # Make the reflog entries genuinely historical too, not just their mtime.
    # A recent entry with an old mtime is exactly the clock-skew recovery case.
    w = GitWatcher(slack=120, clock=lambda: time.time() + 3600)
    common = w.watch(str(repo))
    assert common is not None
    old = common / "logs" / "refs" / "remotes" / "origin" / "stale" / "old"
    hour_ago = int((w.clock() - 3600) * 1e9)
    # A remote branch nobody pushed to lately, in its own loose-ref directory so
    # the hot poll does not read it either.
    for p in (old, common / "refs" / "remotes" / "origin" / "stale"):
        os.utime(p, ns=(hour_ago, hour_ago))
    w.poll()
    assert old not in w._logs
    assert w.poll(rediscover=True) == []
    w.poll(rediscover=True)
    # Holding an offset for every remote branch of every repo is what grew the
    # publisher by 126 MB; an untouched reflog has nothing to report.
    assert old not in w._logs
    assert old not in w._reported


def test_packed_push_before_a_late_first_poll_is_reported_by_full_sweep(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    now = [time.time()]
    w = GitWatcher(slack=120, clock=lambda: now[0])
    common = w.watch(str(repo))
    assert common is not None
    git("push", "-q", "origin", "main", cwd=repo)
    git("pack-refs", "--all", "--prune", cwd=repo)
    rd = common / "refs" / "remotes" / "origin"
    if rd.exists():
        rd.rmdir()  # older Git versions leave empty loose-ref directories
    now[0] += 300  # first poll lands well after registration
    assert [e.kind for e in w.poll()] == ["commit"]  # loose-dir pass misses the push
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("push", "s1")]


@pytest.mark.parametrize("failure", ["open", "stat", "walk"])
def test_full_sweep_retries_remote_reflog_after_transient_error(
    repo, tmp_path, monkeypatch, failure
):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    now = [time.time()]
    w = GitWatcher(slack=120, clock=lambda: now[0])
    common = w.watch(str(repo))
    assert common is not None
    git("push", "-q", "origin", "main", cwd=repo)
    git("pack-refs", "--all", "--prune", cwd=repo)
    rd = common / "refs" / "remotes" / "origin"
    if rd.exists():
        rd.rmdir()
    log_root = common / "logs" / "refs" / "remotes"
    log = log_root / "origin" / "main"
    assert [e.kind for e in w.poll()] == ["commit"]
    now[0] += 300
    with monkeypatch.context() as patch:
        if failure == "walk":
            original_walk = os.walk

            def fail_walk(top, *args, **kwargs):
                if Path(top) == log_root:
                    onerror = kwargs.get("onerror")
                    if onerror is not None:
                        onerror(PermissionError("transient directory failure"))
                    return
                yield from original_walk(top, *args, **kwargs)

            patch.setattr(os, "walk", fail_walk)
        else:
            import builtins

            target, name = (builtins, "open") if failure == "open" else (os, "stat")
            original = getattr(target, name)

            def fail_log(path, *args, **kwargs):
                if Path(path) == log:
                    raise PermissionError("transient reflog failure")
                return original(path, *args, **kwargs)

            patch.setattr(target, name, fail_log)
        assert w.poll(rediscover=True) == []
    # The next sweep must retry even after the failed sweep's slack expires.
    now[0] += 300
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("push", "s1")]
    assert w.poll(rediscover=True) == []


@pytest.mark.parametrize("failure", ["head", "remote", "stat", "walk"])
def test_persistent_error_does_not_pin_healthy_remote_reflogs(repo, tmp_path, monkeypatch, failure):
    import builtins

    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    now = [time.time()]
    w = GitWatcher(slack=120, clock=lambda: now[0])
    common = w.watch(str(repo))
    assert common is not None
    git("push", "-q", "origin", "main", "main:blocked/branch", cwd=repo)
    w.poll()
    root = common / "logs" / "refs" / "remotes"
    blocked = root / "origin" / "blocked"
    failed_log = common / "logs" / "HEAD" if failure == "head" else blocked / "branch"
    original_open, original_stat, original_walk = builtins.open, os.stat, os.walk

    def fail_open(path, *args, **kwargs):
        if failure != "stat" and Path(path) == failed_log:
            raise PermissionError(13, "unreadable log", str(path))
        return original_open(path, *args, **kwargs)

    def fail_stat(path, *args, **kwargs):
        if Path(path) == failed_log:
            raise PermissionError(13, "unreadable log", str(path))
        return original_stat(path, *args, **kwargs)

    def fail_walk(top, *args, **kwargs):
        for directory, subdirs, files in original_walk(top, *args, **kwargs):
            if Path(directory) == blocked:
                kwargs["onerror"](PermissionError(13, "unreadable directory", directory))
                continue
            yield directory, subdirs, files

    # Give both the healthy and failed logs data that must be read this sweep.
    commit(repo, "c2", "s2")
    git("push", "-q", "origin", "main", "main:blocked/branch", cwd=repo)
    now[0] += 300
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", fail_open)
        if failure == "stat":
            patch.setattr(os, "stat", fail_stat)
        if failure == "walk":
            patch.setattr(os, "walk", fail_walk)
        w.poll(rediscover=True)
        # Once the slack has elapsed, healthy logs must leave the candidate set
        # even while the failed file/subtree still needs to be retried.
        now[0] += 300
        candidates = []
        original_new_lines = w._new_lines

        def track_candidates(log, since):
            candidates.append(log)
            return original_new_lines(log, since)

        patch.setattr(w, "_new_lines", track_candidates)
        w.poll(rediscover=True)
        assert root / "origin" / "main" not in candidates
    # Recovery still reports the missed event after multiple failed sweeps.
    expected_kind = "commit" if failure == "head" else "push"
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [(expected_kind, "s2")]
    assert not w._retry
    assert w.poll(rediscover=True) == []


def test_full_sweep_reads_tracked_reflog_whose_mtime_lags_the_clock(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    git("push", "-q", "origin", "main", cwd=repo)
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    w.poll()
    log = common / "logs" / "refs" / "remotes" / "origin" / "main"
    assert log in w._logs
    rd = common / "refs" / "remotes" / "origin"
    before = rd.stat().st_mtime_ns
    commit(repo, "c2", "s2")
    git("push", "-q", "origin", "main", cwd=repo)
    os.utime(rd, ns=(before, before))  # hot poll cannot see it
    # A filesystem clock behind the process clock (NFS/sshfs/9p, a stepped-back
    # host clock) makes the appended reflog look older than the sweep floor even
    # though it grew; its stored offset still shows the new push.
    hour_ago = int((w.clock() - 3600) * 1e9)
    os.utime(log, ns=(hour_ago, hour_ago))
    assert [e.kind for e in w.poll()] == ["commit"]
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("push", "s2")]
    assert w.poll(rediscover=True) == []


@pytest.mark.parametrize("lost_cursor", [False, True])
def test_full_sweep_reports_untracked_packed_reflog_with_old_mtime(repo, tmp_path, lost_cursor):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    git("push", "-q", "origin", "main", cwd=repo)
    git("pack-refs", "--all", "--prune", cwd=repo)
    rd = common / "refs" / "remotes" / "origin"
    if rd.exists():
        rd.rmdir()
    log = common / "logs" / "refs" / "remotes" / "origin" / "main"
    if lost_cursor:
        w.poll()
        assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("push", "s1")]
        # A removed/recreated log has lost its offset and replay guard.
        w._logs.pop(log)
        w._reported.pop(log)
        commit(repo, "c2", "s2")
        git("push", "-q", "origin", "main", cwd=repo)
        git("pack-refs", "--all", "--prune", cwd=repo)
        if rd.exists():
            rd.rmdir()
    hour_ago = int((w.clock() - 3600) * 1e9)
    os.utime(log, ns=(hour_ago, hour_ago))
    assert [e.kind for e in w.poll()] == ["commit"]
    assert log not in w._logs
    pushes = [(e.kind, e.session) for e in w.poll(rediscover=True)]
    # Dropping both the cursor and replay guard intentionally loses knowledge
    # of s1. Recovery replays that registration-window entry along with s2;
    # pin the exact result rather than hiding the replay in a membership check.
    assert pushes == ([("push", "s1"), ("push", "s2")] if lost_cursor else [("push", "s1")])
    assert w.poll(rediscover=True) == []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file permissions")
def test_unreadable_repository_is_still_watched_once_it_can_be_read(repo):
    commit(repo, "c1", "s1")
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    w.poll()
    commit(repo, "c2", "s2")
    mode = repo.stat().st_mode
    repo.chmod(0)
    try:
        assert w.poll(rediscover=True) == []
        assert w.poll() == []
    finally:
        repo.chmod(mode)
    assert [(e.kind, e.session) for e in w.poll(rediscover=True)] == [("commit", "s2")]
    assert w.poll(rediscover=True) == []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file permissions")
@pytest.mark.parametrize("unreadable", [".", ".git/refs/remotes/origin"])
def test_unreadable_directory_does_not_make_cold_branches_tracked(repo, tmp_path, unreadable):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    git("push", "-q", "origin", "main:cold/branch", cwd=repo)
    refs = repo / ".git" / "refs" / "remotes"
    for d in (refs, refs / "origin", refs / "origin" / "cold"):
        os.utime(d, (1, 1))  # untouched since long before the watch began
    w = GitWatcher(slack=0, clock=lambda: time.time() + 100)
    assert w.watch(str(repo)) is not None
    w.poll()
    cold = repo / ".git" / "logs" / "refs" / "remotes" / "origin" / "cold" / "branch"
    assert cold.exists() and cold not in w._logs
    blocked = repo / unreadable
    mode = blocked.stat().st_mode
    blocked.chmod(0)
    try:
        w.poll(rediscover=True)
        w.poll()
    finally:
        blocked.chmod(mode)
    os.utime(refs)  # another remote appeared
    w.poll()
    assert cold not in w._logs


def test_directory_replaced_by_a_file_is_forgotten(repo):
    commit(repo, "c1", "s1")
    sub = repo / "sub"
    sub.mkdir()
    w = GitWatcher()
    assert w.watch(str(sub)) is not None
    sub.rmdir()
    sub.write_text("a file now")
    w.poll(rediscover=True)
    assert not w.watches(str(sub))


def test_branch_namespace_replaced_by_a_branch_is_forgotten(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    commit(repo, "c1", "s1")
    git("push", "-q", "origin", "main:foo/bar", cwd=repo)
    w = GitWatcher(slack=120)
    common = w.watch(str(repo))
    assert common is not None
    w.poll()
    foo = common / "refs" / "remotes" / "origin" / "foo"
    assert foo in w._ref_dirs[common]
    git("push", "-q", "origin", ":foo/bar", cwd=repo)
    git("push", "-q", "origin", "main:foo", cwd=repo)
    assert foo.is_file()
    w.poll(rediscover=True)
    assert foo not in w._ref_dirs[common]

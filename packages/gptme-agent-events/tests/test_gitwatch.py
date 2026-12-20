"""Commits and pushes come from git's reflogs, attributed by Git-Session-Id."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gptme_agent_events import Follower
from gptme_agent_events.extractors import _github_slug
from gptme_agent_events.follow import claude_code_source
from gptme_agent_events.gitwatch import GitWatcher

ENV = {
    **os.environ,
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


def test_commits_attributed_by_trailer_and_history_not_replayed(repo):
    commit(repo, "old", "sess-old")
    w = GitWatcher("bob", slack=0, clock=lambda: 1e10)  # registered "now": old is history
    assert w.watch(str(repo)) is not None
    assert w.poll() == []
    w.slack = 1e11  # from here on, anything new counts
    sha = commit(repo, "new", "sess-1")
    (ev,) = w.poll()
    assert (ev.kind, ev.session, ev.agent, ev.harness) == ("commit", "sess-1", "bob", "git")
    assert ev.detail == {
        "sha": sha[:12],
        "source": "git",
        "repo": "gptme/gptme",
        "dir": str(repo / ".git"),
    }
    assert ev.ts.endswith("+00:00")


def test_recent_commit_before_registration_is_kept(repo):
    """A commit written just before the repo was registered (the usual race) counts."""
    commit(repo, "just now", "sess-2")
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    assert [e.session for e in w.poll()] == ["sess-2"]
    assert w.poll() == []


def test_reset_and_checkout_are_not_commits(repo):
    commit(repo, "a", "s")
    commit(repo, "b", "s")
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    w.poll()
    git("reset", "-q", "--hard", "HEAD~1", cwd=repo)
    git("checkout", "-q", "-b", "other", cwd=repo)
    assert w.poll() == []


def test_push_attributed_through_pushed_commit(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    git("config", "remote.origin.url", str(remote), cwd=repo)
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    w.poll()
    commit(repo, "c", "sess-3")
    git("push", "-q", "origin", "main", cwd=repo)
    events = w.poll(rediscover=True)  # the remote-tracking reflog is new
    assert [(e.kind, e.session) for e in events] == [("commit", "sess-3"), ("push", "sess-3")]
    assert events[1].detail["ref"] == "origin/main"


def test_worktree_commits(repo, tmp_path):
    commit(repo, "base", "s")
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    w.poll()
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=repo)
    sha = commit(wt, "in worktree", "sess-wt")
    events = [e for e in w.poll(rediscover=True) if e.kind == "commit"]
    assert [(e.session, e.detail["sha"]) for e in events] == [("sess-wt", sha[:12])]
    assert w.watches(str(wt))  # same common dir


def test_rediscovery_releases_removed_worktree_state(repo, tmp_path):
    commit(repo, "base", "sess-base")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=repo)
    commit(wt, "in worktree", "sess-wt")
    watcher = GitWatcher()
    common = watcher.watch(str(wt))
    assert common is not None
    worktree_log = common / "worktrees" / "wt" / "logs" / "HEAD"
    assert {event.session for event in watcher.poll()} == {"sess-base", "sess-wt"}
    assert worktree_log in watcher._logs and worktree_log in watcher._reported

    git("worktree", "remove", str(wt), cwd=repo)
    assert watcher.poll(rediscover=True) == []
    assert worktree_log not in watcher._logs
    assert worktree_log not in watcher._reported
    assert not watcher.watches(str(wt))

    commit(repo, "still watching", "sess-main")
    assert [event.session for event in watcher.poll()] == ["sess-main"]


@pytest.mark.parametrize("remove_checkout", [True, False])
def test_rediscovery_releases_removed_repository_state(repo, remove_checkout):
    now = [1e10]
    watcher = GitWatcher(slack=0, clock=lambda: now[0])
    common = watcher.watch(str(repo))
    assert common is not None
    commit(repo, "old history", "sess-old")
    assert watcher.poll() == []
    assert all(common in cache for cache in (watcher._repos, watcher._log_lists, watcher._ref_dirs))
    assert str(repo) in watcher._common
    assert watcher._logs and watcher._reported

    shutil.rmtree(repo if remove_checkout else common)
    assert watcher.poll(rediscover=True) == []
    assert all(
        not cache
        for cache in (
            watcher._repos,
            watcher._log_lists,
            watcher._ref_dirs,
            watcher._common,
            watcher._logs,
            watcher._reported,
        )
    )

    repo.mkdir(exist_ok=True)
    git("init", "-q", "-b", "main", cwd=repo)
    git("remote", "add", "origin", "https://github.com/gptme/gptme-contrib.git", cwd=repo)
    now[0] = 0  # Fresh registration must not inherit the old history floor.
    assert watcher.watch(str(repo)) == common
    sha = commit(repo, "replacement", "sess-new")
    (event,) = watcher.poll()
    assert event.detail["sha"] == sha[:12]
    assert event.detail["repo"] == "gptme/gptme-contrib"
    assert event.session == "sess-new"
    assert watcher.poll() == []


def test_non_repo_dirs_are_ignored(tmp_path):
    w = GitWatcher()
    assert w.watch(str(tmp_path)) is None
    assert w.watch("relative/path") is None
    assert w.poll() == []


@pytest.mark.parametrize("session", ["sess-cc", None])
def test_follower_reports_one_commit_from_git_with_session_harness(repo, tmp_path, session):
    """The shell-detected commit is replaced by the git one: no double chime."""
    _github_slug.cache_clear()
    proj = tmp_path / "projects" / "p"
    proj.mkdir(parents=True)
    t = proj / "sess-cc.jsonl"
    t.write_text("")
    f = Follower(
        [claude_code_source(tmp_path / "projects")],
        agent="bob",
        rescan_interval=0,
        git=GitWatcher("bob", slack=120),
    )
    f.poll()
    sha = commit(repo, "via agent", session)
    rows = [
        {
            "type": "assistant",
            "sessionId": "sess-cc",
            "cwd": str(repo),
            "timestamp": "2099-01-01T00:00:00.000Z",
            "message": {
                "id": "m1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "c1",
                        "name": "Bash",
                        "input": {"command": "git commit -m 'via agent'"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "sess-cc",
            "cwd": str(repo),
            "timestamp": "2099-01-01T00:00:01.000Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "c1",
                        "content": f"[main {sha[:7]}] via agent",
                    }
                ]
            },
        },
    ]
    with t.open("a") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))
    commits = [e for e in f.poll() if e.kind == "commit"]
    assert len(commits) == 1
    (c,) = commits
    assert (c.session, c.harness, c.detail["source"]) == ("sess-cc", "claude-code", "git")
    if session is None:
        assert c.tool == "Bash"


def test_repo_discovery_retries_after_git_init(tmp_path):
    w = GitWatcher()
    assert w.watch(str(tmp_path)) is None
    git("init", "-q", cwd=tmp_path)
    assert w.watch(str(tmp_path)) == tmp_path / ".git"


@pytest.mark.parametrize("rewrite", ["replace", "truncate"])
def test_reflog_rewrite_does_not_replay_but_keeps_new_same_second_commit(repo, rewrite):
    w = GitWatcher()
    w.watch(str(repo))
    commit(repo, "first", "s")
    assert len(w.poll()) == 1
    log = repo / ".git" / "logs" / "HEAD"
    old = log.read_bytes()
    # A new entry may share the second-resolution timestamp of the old entry.
    sha = commit(repo, "second", "s")
    new = log.read_bytes()[len(old) :]
    if rewrite == "replace":
        replacement = log.with_suffix(".replacement")
        replacement.write_bytes(old + new)
        replacement.replace(log)
    else:
        log.write_bytes(b"")
        assert w.poll() == []
        log.write_bytes(old + new)
    assert [e.detail["sha"] for e in w.poll()] == [sha[:12]]
    assert w.poll() == []


@pytest.mark.parametrize("shell_first", [True, False])
def test_follower_correlates_across_polls(repo, shell_first):
    from gptme_agent_events.event import AgentEvent

    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "delayed", None)
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="codex",
        session="s",
        tool="exec_command",
        detail={"dir": str(repo), "sha": sha[:7]},
    )
    if shell_first:
        # Simulate a reflog becoming visible on the next pass.
        log = repo / ".git" / "logs" / "HEAD"
        saved = log.read_bytes()
        log.write_bytes(b"")
        assert f._with_git([shell], False) == []
        log.write_bytes(saved)
        events = f._with_git([], False)
    else:
        assert f._with_git([], False) == []
        now[0] += 1
        events = f._with_git([shell], False)
    (event,) = events
    assert (event.session, event.harness, event.tool) == ("s", "codex", "exec_command")
    now[0] += 10
    assert f._with_git([], False) == []


def test_follower_falls_back_without_reflogs(repo):
    from gptme_agent_events.event import AgentEvent

    now = [100.0]
    f = Follower([], git=GitWatcher(), clock=lambda: now[0])
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="gptme",
        session="s",
        tool="shell",
        detail={"dir": str(repo)},
    )
    assert f._with_git([shell], False) == []
    now[0] += 6
    assert f._with_git([], False) == [shell]
    assert f._with_git([], False) == []


def test_follower_does_not_guess_between_concurrent_sessions(repo):
    from gptme_agent_events.event import AgentEvent

    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "ambiguous", None)
    shells = [
        AgentEvent(
            kind="commit",
            ts="2099-01-01T00:00:00+00:00",
            harness="codex",
            session=s,
            detail={"dir": str(repo), "sha": sha[:7]},
        )
        for s in ("s1", "s2")
    ]
    assert f._with_git(shells, False) == []
    now[0] += 6
    events = f._with_git([], False)
    assert events[0].session == "" and events[0].harness == "git"
    # Attribution stays unknown, but exact commit identity still keeps the two
    # shell reports from turning one reflog commit into three landings (#2547).
    assert len(events) == 1


def test_repo_discovery_retries_transient_git_failure(repo, monkeypatch):
    from gptme_agent_events import gitwatch

    real_git = gitwatch._git
    monkeypatch.setattr(gitwatch, "_git", lambda args: None)
    w = GitWatcher()
    assert w.watch(str(repo)) is None
    monkeypatch.setattr(gitwatch, "_git", real_git)
    assert w.watch(str(repo)) == repo / ".git"


def test_follower_push_without_trailer_keeps_shell_attribution(repo, tmp_path):
    from gptme_agent_events.event import AgentEvent

    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "set-url", "origin", str(remote), cwd=repo)
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w)
    commit(repo, "push me", None)
    w.poll()  # consume the commit separately
    git("push", "-q", "origin", "main", cwd=repo)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="gptme",
        session="pusher",
        tool="shell",
        detail={"dir": str(repo)},
    )
    (event,) = f._with_git([shell], True)
    assert (event.kind, event.session, event.harness, event.tool) == (
        "push",
        "pusher",
        "gptme",
        "shell",
    )
    assert event.detail["source"] == "git"


def test_follower_never_overwrites_a_trailer_with_another_session(repo):
    from gptme_agent_events.event import AgentEvent

    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "owned", "author-session")
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="codex",
        session="other",
        detail={"dir": str(repo), "sha": sha[:7]},
    )
    events = f._with_git([shell], False)
    assert len(events) == 1 and events[0].session == "author-session"
    now[0] += 6
    assert f._with_git([], False) == []


def test_hashless_result_is_not_assigned_to_first_of_two_commits(repo):
    from gptme_agent_events.event import AgentEvent

    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "one", None)
    commit(repo, "two", None)
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="codex",
        session="second",
        detail={"dir": str(repo)},
    )
    assert f._with_git([shell], False) == []
    now[0] += 6
    events = f._with_git([], False)
    assert [e.session for e in events[:2]] == ["", ""]


def test_git_reflog_rewrite_changing_old_sha_does_not_replay(repo, monkeypatch):
    monkeypatch.setitem(ENV, "GIT_COMMITTER_DATE", "2026-11-12T17:00:00+00:00")
    w = GitWatcher(clock=lambda: 1794502800.0)
    w.watch(str(repo))
    for msg in ("one", "two", "three"):
        commit(repo, msg, "s")
    assert len(w.poll()) == 3
    git("reflog", "delete", "--rewrite", "HEAD@{1}", cwd=repo)
    assert w.poll() == []


def test_push_uses_destination_not_public_origin(repo, tmp_path):
    remote = tmp_path / "private.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "add", "backup", str(remote), cwd=repo)
    w = GitWatcher()
    w.watch(str(repo))
    commit(repo, "private destination", "s")
    git("push", "-q", "backup", "main", cwd=repo)
    push = next(e for e in w.poll() if e.kind == "push")
    assert not push.detail.get("repo")
    assert push.detail["ref"] == "backup/main"


@pytest.mark.parametrize(
    ("destination", "expected_repo"),
    [
        ("ssh://git@internal-github.com/gptme/gptme.git", None),
        ("https://internal-github.com/gptme/gptme.git", None),
        ("git@internal-github.com:gptme/gptme.git", None),
        ("https://github.com.evil.example/gptme/gptme.git", None),
        ("/private/github.com/gptme/gptme.git", None),
        ("https://github.com/gptme/gptme.git", "gptme/gptme"),
        ("ssh://git@github.com/gptme/gptme.git", "gptme/gptme"),
        ("git@github.com:gptme/gptme.git", "gptme/gptme"),
        ("https://github.com:2222/gptme/gptme.git", None),
        ("ssh://git@github.com:2222/gptme/gptme.git", None),
        ("https://github.com:bad/gptme/gptme.git", None),
        ("https://github.com:443/gptme/gptme.git", "gptme/gptme"),
        ("ssh://git@github.com:22/gptme/gptme.git", "gptme/gptme"),
    ],
)
def test_only_exact_github_hosts_authorize_repository_details(
    repo, tmp_path, destination, expected_repo
):
    from gptme_agent_events.extractors import github_slug

    remote = tmp_path / "private.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "add", "backup", str(remote), cwd=repo)
    w = GitWatcher()
    w.watch(str(repo))
    commit(repo, "private destination", "s")
    git("push", "-q", "backup", "main", cwd=repo)
    # Change metadata after the local push: never contact any test URL.
    git("remote", "set-url", "backup", destination, cwd=repo)
    push = next(e for e in w.poll() if e.kind == "push")
    # The reflog proves a push happened, not its historical destination URL.
    # Even a now-public remote must not authorize this earlier private push.
    assert push.detail.get("repo") is None

    git("remote", "set-url", "origin", destination, cwd=repo)
    _github_slug.cache_clear()
    assert github_slug(str(repo)) == expected_repo
    watcher = GitWatcher()
    watcher.watch(str(repo))
    commit(repo, "origin provenance", "s")
    commits = [e for e in watcher.poll() if e.kind == "commit"]
    assert commits[-1].detail.get("repo") == expected_repo


def test_new_worktree_commit_discovered_without_full_scan(repo, tmp_path):
    """A worktree created after startup must have its HEAD reflog discovered on
    the next hot poll (rediscover=False), without waiting for a full sweep."""
    w = GitWatcher()
    w.watch(str(repo))
    assert w.poll(rediscover=False) == []

    wt = tmp_path / "wt-new"
    git("worktree", "add", "-q", "-b", "feat-wt", str(wt), cwd=repo)
    sha = commit(wt, "worktree commit", "sess-wt")

    events = [e for e in w.poll(rediscover=False) if e.kind == "commit"]
    assert [(e.session, e.detail["sha"]) for e in events] == [("sess-wt", sha[:12])]
    # Subsequent full sweep must not re-emit the same commit.
    assert [e for e in w.poll(rediscover=True) if e.kind == "commit"] == []


def test_worktree_polled_before_logs_head_exists_still_reports_commit(repo, tmp_path):
    """If a poll lands after worktrees/<id> is created but before logs/HEAD
    exists, the later commit must still be discovered on hot polls."""
    w = GitWatcher()
    w.watch(str(repo))
    assert w.poll(rediscover=False) == []

    # Create a real commit first (so git won't prune the synthetic admin dir),
    # consume it from the main HEAD reflog, then replay its reflog line into a
    # newly created worktree admin dir whose logs/HEAD appears after a poll.
    sha = commit(repo, "wt-backed", "sess-delayed-wt")
    head_log = (repo / ".git" / "logs" / "HEAD").read_text().splitlines()[-1]
    assert len([e for e in w.poll(rediscover=False) if e.kind == "commit"]) == 1

    admin = repo / ".git" / "worktrees" / "pending-wt"
    admin.mkdir(parents=True)
    assert w.poll(rediscover=False) == []

    logs_dir = admin / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "HEAD").write_text(head_log + "\n")

    events = [e for e in w.poll(rediscover=False) if e.kind == "commit"]
    assert [(e.session, e.detail["sha"]) for e in events] == [("sess-delayed-wt", sha[:12])]


@pytest.mark.parametrize("tree", ["refs", "logs/refs"])
def test_symlink_loop_among_remote_refs_is_skipped(repo, tmp_path, tree):
    bare = tmp_path / "bare.git"
    git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    git("remote", "add", "backup", str(bare), cwd=repo)
    commit(repo, "one")
    git("push", "-q", "backup", "main", cwd=repo)
    w = GitWatcher()
    w.watch(str(repo))
    w.poll()

    (repo / ".git" / tree / "remotes/backup/loop").symlink_to("loop")
    commit(repo, "two")
    # An existing ref beside the loop, and a new namespace found only by listing.
    git("push", "-q", "backup", "main", "main:topic/x", cwd=repo)

    pushed = sorted(str(e.detail.get("ref")) for e in w.poll() if e.kind == "push")
    assert pushed == ["backup/main", "backup/topic/x"]

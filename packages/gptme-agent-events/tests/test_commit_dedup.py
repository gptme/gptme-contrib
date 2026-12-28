"""One commit is reported once, whichever source arrives first (gptme/gptme-contrib#2547)."""

from __future__ import annotations

import hashlib

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest


from gptme_agent_events import Follower
from gptme_sessions import shell_parse
from gptme_agent_events.event import AgentEvent
from gptme_agent_events.extractors import landing_detail
from gptme_agent_events.gitwatch import GitWatcher

NOW = 1_794_484_800.0  # 2026-11-12T12:00:00Z

ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_DEFAULT_HASH": "sha1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=ENV,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        text=True,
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
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote), cwd=tmp_path)
    git("remote", "add", "origin", str(remote), cwd=r)
    return r.resolve()


def test_ambiguous_commit_prefix_does_not_hide_distinct_commit(repo):
    """An ambiguous shell abbreviation is not proof of commit identity."""
    tree = git("mktree", cwd=repo)
    seen: dict[str, tuple[str, bytes]] = {}
    for i in range(100_000):
        body = (
            f"tree {tree}\nauthor t <t@example.com> 100 +0000\n"
            f"committer t <t@example.com> 100 +0000\n\ncollision {i}\n"
        ).encode()
        sha = hashlib.sha1(f"commit {len(body)}\0".encode() + body).hexdigest()
        prefix = sha[:7]
        if prefix in seen:
            other_sha, other_body = seen[prefix]
            for data in (other_body, body):
                subprocess.run(
                    ["git", "hash-object", "-w", "-t", "commit", "--stdin"],
                    input=data,
                    cwd=repo,
                    env=ENV,
                    check=True,
                    capture_output=True,
                )
            break
        seen[prefix] = (sha, body)
    else:
        pytest.fail("deterministic collision search exhausted")

    assert git("rev-parse", "--verify", f"{sha}^{{commit}}", cwd=repo) == sha
    assert git("rev-parse", "--verify", f"{other_sha}^{{commit}}", cwd=repo) == other_sha
    ambiguous = subprocess.run(
        ["git", "rev-parse", "--verify", f"{prefix}^{{commit}}"],
        cwd=repo,
        env=ENV,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    assert ambiguous.returncode != 0

    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])

    def event(value):
        return AgentEvent(
            kind="commit",
            ts=iso(NOW),
            harness="claude-code",
            session="s",
            detail={"dir": str(repo), "sha": value},
        )

    events = follower._with_git([event(prefix)], False)
    now[0] += 6
    events += follower._with_git([], False)
    events += follower._with_git([event(sha), event(other_sha)], False)
    now[0] += 6
    events += follower._with_git([], False)
    assert [e.detail["sha"] for e in events] == [prefix, sha, other_sha]


def _write_collision_pair(repo) -> tuple[str, str]:
    """Write two distinct commits sharing a 7-hex prefix; return (sha, other_sha)."""
    tree = git("mktree", cwd=repo)
    seen: dict[str, tuple[str, bytes]] = {}
    for i in range(100_000):
        body = (
            f"tree {tree}\nauthor t <t@example.com> 100 +0000\n"
            f"committer t <t@example.com> 100 +0000\n\ncollision {i}\n"
        ).encode()
        sha = hashlib.sha1(f"commit {len(body)}\0".encode() + body).hexdigest()
        prefix = sha[:7]
        if prefix in seen:
            other_sha, other_body = seen[prefix]
            for data in (other_body, body):
                subprocess.run(
                    ["git", "hash-object", "-w", "-t", "commit", "--stdin"],
                    input=data,
                    cwd=repo,
                    env=ENV,
                    check=True,
                    capture_output=True,
                )
            return sha, other_sha
        seen[prefix] = (sha, body)
    pytest.fail("deterministic collision search exhausted")


def test_pairing_survives_ambiguous_shell_prefix(repo):
    """An ambiguous shell abbreviation still pairs with the reflog event it
    names: the reflog sha is authoritative, a prefix of it is sound evidence."""
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    sha, other_sha = _write_collision_pair(repo)
    prefix = sha[:7]
    assert prefix == other_sha[:7]
    # A reflog entry for the collision commit, with the watcher's own clock so
    # the registration-time filter keeps it.
    reflog = repo / ".git" / "logs" / "HEAD"
    reflog.write_text(f"{base} {sha} t <t@example.com> {int(NOW)} +0000\tcommit: collision\n")

    now = [100.0]
    watcher = GitWatcher(clock=lambda: NOW)
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    shell = AgentEvent(
        kind="commit",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": prefix},
    )
    events = follower._with_git([shell], False)
    commits = [e for e in events if e.kind == "commit"]
    assert len(commits) == 1, [(e.session, e.detail.get("sha")) for e in commits]
    assert commits[0].session == "s"


def test_pairing_survives_unresolvable_reflog_sha(repo):
    """An unresolvable reflog sha (transient git failure) still pairs with the
    shell event that names the same commit by prefix."""
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
    base = git("rev-parse", "HEAD", cwd=repo)
    # 40 hex chars that git cannot resolve: the object does not exist.
    missing = ("deadbeefcafe" * 3 + "dead")[:40]
    reflog = repo / ".git" / "logs" / "HEAD"
    reflog.write_text(f"{base} {missing} t <t@example.com> {int(NOW)} +0000\tcommit: missing\n")

    now = [100.0]
    watcher = GitWatcher(clock=lambda: NOW)
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    shell = AgentEvent(
        kind="commit",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": missing[:7]},
    )
    events = follower._with_git([shell], False)
    commits = [e for e in events if e.kind == "commit"]
    assert len(commits) == 1, [(e.session, e.detail.get("sha")) for e in commits]
    assert commits[0].session == "s"


def test_duplicate_shell_commits_in_same_batch_are_emitted_once(repo):
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    sha = commit(repo, "one commit")
    (repo / ".git" / "logs" / "HEAD").write_bytes(b"")
    events = follower._with_git(
        [
            AgentEvent(
                kind="commit",
                ts=iso(NOW),
                harness="claude-code",
                session="s",
                detail={"dir": str(repo), "sha": value},
            )
            for value in (sha[:7], sha)
        ],
        False,
    )
    now[0] += 6
    events += follower._with_git([], False)
    assert len(events) == 1


# -- R1-1 ---------------------------------------------------------------------


def test_r1_5_commit_double_reported_when_tool_result_lags_reflog(repo):
    """`git commit && git push` (or a slow post-commit/pre-push hook) writes the tool
    result well after the reflog entry. The git event is flushed after 5s, then the
    shell event, carrying the very same sha, is flushed too: two commit chimes."""
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "then push", None)
    events = f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)  # git commit flushed, unmatched
    now[0] += 20  # push / pre-push hook finishes, tool result arrives
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": sha[:7]},
    )
    events += f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    commits = [e for e in events if e.kind == "commit"]
    assert len(commits) == 1, [
        (e.session, e.detail.get("source"), e.detail.get("sha")) for e in commits
    ]


def test_r1_5b_shell_commit_flushed_without_reflog_not_repeated_when_reflog_lands(repo):
    """A shell commit released after 5s with no reflog (core.logAllRefUpdates=false
    or a late reflog) must count as reported: when the reflog entry for that same
    sha shows up later, it is not a second landing."""
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "late reflog", None)
    log = repo / ".git" / "logs" / "HEAD"
    saved = log.read_bytes()
    log.write_bytes(b"")  # the reflog entry is not visible yet
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": sha[:7]},
    )
    events = f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)  # released from shell evidence alone
    assert [e.session for e in events] == ["s"]
    log.write_bytes(saved)
    now[0] += 20
    events += f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)
    commits = [e for e in events if e.kind == "commit"]
    assert len(commits) == 1, [
        (e.session, e.detail.get("source"), e.detail.get("sha")) for e in commits
    ]


def test_r1_5c_reflog_commit_not_repeated_when_tool_result_lags_past_two_minutes(repo):
    """Review finding on gptme/gptme-contrib#2371: a reflog commit flushed unmatched
    stays reported when the shell evidence arrives minutes later (a slow push or a
    pre-push hook running the full suite), not only within 120s."""
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "slow hook", None)
    events = f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)  # released from the reflog alone
    now[0] += 150
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": sha[:7]},
    )
    events += f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    commits = [e for e in events if e.kind == "commit"]
    assert len(commits) == 1, [
        (e.session, e.detail.get("source"), e.detail.get("sha")) for e in commits
    ]


# -- pushes -------------------------------------------------------------------


def test_late_shell_push_not_reported_twice(repo):
    """A push reflog flushed before the slow push's tool result is one landing."""
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "slow push", None)
    git("push", "-q", "origin", "main", cwd=repo)
    events = f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)  # released from the reflog alone
    now[0] += 150  # pre-push hook still running
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "sha": sha[:7], "ref": "origin/main"},
    )
    events += f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    pushes = [e for e in events if e.kind == "push"]
    assert len(pushes) == 1, [
        (e.session, e.detail.get("source"), e.detail.get("sha")) for e in pushes
    ]


def test_commit_and_push_of_one_sha_are_distinct_landings(repo):
    """Dedupe is keyed by kind: a commit and its push are both reported."""
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "both", None)
    git("push", "-q", "origin", "main", cwd=repo)
    events = f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)
    kinds = [e.kind for e in events]
    assert kinds.count("commit") == 1
    assert kinds.count("push") == 1


@pytest.mark.parametrize("same_batch", [True, False])
def test_distinct_push_refs_with_same_tip_are_preserved(repo, tmp_path, same_batch):
    """One tip pushed to two branches and two remotes is three landings."""
    other = tmp_path / "other.git"
    git("init", "-q", "--bare", str(other), cwd=tmp_path)
    git("remote", "add", "upstream", str(other), cwd=repo)
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    commit(repo, "shared tip")
    events = []
    for remote, branch in [("origin", "main"), ("origin", "release"), ("upstream", "main")]:
        git("push", "-q", remote, f"HEAD:{branch}", cwd=repo)
        if not same_batch:
            events += follower._with_git([], True)
            now[0] += 6
            events += follower._with_git([], True)
    events += follower._with_git([], True)
    now[0] += 6
    events += follower._with_git([], True)
    assert sorted(e.detail["ref"] for e in events if e.kind == "push") == [
        "origin/main",
        "origin/release",
        "upstream/main",
    ]


def test_shell_push_receipt_consumed_by_only_one_reflog(repo):
    """A shell-first push may suppress one reflog, never every push of its tip."""
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    sha = commit(repo, "shared tip")
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail={"dir": str(repo), "sha": sha[:7], "ref": "origin/main"},
    )
    events = follower._with_git([shell], False)
    now[0] += 6
    events += follower._with_git([], False)
    for branch in ["main", "release"]:
        git("push", "-q", "origin", f"HEAD:{branch}", cwd=repo)
        events += follower._with_git([], True)
        now[0] += 6
        events += follower._with_git([], True)
    assert len([e for e in events if e.kind == "push"]) == 2


def test_paired_push_does_not_hide_later_push_of_same_tip(repo):
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    sha = commit(repo, "shared tip")
    git("push", "-q", "origin", "HEAD:main", cwd=repo)
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail={"dir": str(repo), "sha": sha[:7], "ref": "origin/main"},
    )
    events = follower._with_git([shell], True)
    git("push", "-q", "origin", "HEAD:release", cwd=repo)
    shell.detail["ref"] = "origin/release"
    events += follower._with_git([shell], True)
    now[0] += 6
    events += follower._with_git([], True)
    assert len([e for e in events if e.kind == "push"]) == 2


def test_reflog_push_receipt_consumed_by_only_one_shell(repo):
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    sha = commit(repo, "shared tip")
    git("push", "-q", "origin", "main", cwd=repo)
    events = follower._with_git([], False)
    now[0] += 6
    events += follower._with_git([], False)
    for _ in range(2):
        shell = AgentEvent(
            kind="push",
            ts=iso(NOW),
            harness="claude-code",
            session="s",
            detail={"dir": str(repo), "sha": sha[:7], "ref": "origin/main"},
        )
        events += follower._with_git([shell], False)
        now[0] += 6
        events += follower._with_git([], False)
    assert len([e for e in events if e.kind == "push"]) == 2


@pytest.mark.parametrize("shell_first", [True, False])
@pytest.mark.parametrize("delay", [0, 20])
def test_push_to_untracked_url_does_not_consume_named_remote_push(
    repo, tmp_path, shell_first, delay
):
    """The same tip sent to a URL and origin is two pushes, in either order."""
    from gptme_agent_events.extractors import landing_detail

    other = tmp_path / "url.git"
    git("init", "-q", "--bare", str(other), cwd=tmp_path)
    now = [100.0]
    watcher = GitWatcher()
    watcher.watch(str(repo))
    follower = Follower([], git=watcher, clock=lambda: now[0])
    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    git("push", "-q", str(other), "main", cwd=repo)
    # Ignore the initial pushes, so both later updates print a range.
    watcher.poll()
    commit(repo, "shared tip")

    def shell_push():
        output = subprocess.run(
            ["git", "push", str(other), "HEAD:main"],
            cwd=repo,
            env=ENV,
            capture_output=True,
            text=True,
            check=True,
        ).stderr
        return AgentEvent(
            kind="push",
            ts=iso(NOW),
            harness="claude-code",
            session="s",
            detail=landing_detail("push", f"git push {other} HEAD:main", str(repo), output),
        )

    events = []
    if shell_first:
        events += follower._with_git([shell_push()], True)
    else:
        git("push", "-q", "origin", "main", cwd=repo)
        events += follower._with_git([], True)
    now[0] += delay
    events += follower._with_git([], True)
    if shell_first:
        git("push", "-q", "origin", "main", cwd=repo)
        events += follower._with_git([], True)
    else:
        events += follower._with_git([shell_push()], True)
    now[0] += 6
    events += follower._with_git([], True)
    pushes = [e for e in events if e.kind == "push"]
    assert len(pushes) == 2, [(e.detail, e.session) for e in pushes]


@pytest.mark.parametrize("shell_first", [True, False])
def test_real_push_output_pairs_with_late_reflog_for_same_destination(repo, shell_first):
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    now = [100.0]
    follower = Follower([], git=watcher, clock=lambda: now[0])
    commit(repo, "next")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert shell.detail["ref"] == "origin/main"
    log = repo / ".git/logs/refs/remotes/origin/main"
    saved = log.read_bytes()
    if shell_first:
        log.write_bytes(b"")
    events = follower._with_git([shell] if shell_first else [], True)
    now[0] += 6
    events += follower._with_git([], True)
    now[0] += 150
    if shell_first:
        log.write_bytes(saved)
    events += follower._with_git([] if shell_first else [shell], True)
    now[0] += 6
    events += follower._with_git([], True)
    assert len([e for e in events if e.kind == "push"]) == 1


def test_fast_push_to_ambiguous_destination_reported_once(repo):
    """A destination no single remote names still pairs by proximity, as before #3204."""
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    # Same URL as origin: git's printed destination maps to two remotes.
    git("remote", "add", "mirror", git("remote", "get-url", "origin", cwd=repo), cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    now = [100.0]
    follower = Follower([], git=watcher, clock=lambda: now[0])
    commit(repo, "next")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert "ref" not in shell.detail
    events = follower._with_git([shell], True)
    now[0] += 6
    events += follower._with_git([], True)
    assert len([e for e in events if e.kind == "push"]) == 1


def test_late_reflog_for_ambiguous_destination_reported_once(repo, monkeypatch):
    """The shell push is emitted alone after 5 s; its reflog turns up later.

    The shell event carries no single ref, but its candidate refs let the late
    reflog consume its receipt instead of being reported a second time.
    """
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    git("remote", "add", "mirror", git("remote", "get-url", "origin", cwd=repo), cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    commit(repo, "next")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert "ref" not in shell.detail
    assert shell.detail["refs"] == "mirror/main origin/main"
    real_poll = watcher.poll
    hold = [True]
    monkeypatch.setattr(watcher, "poll", lambda **k: [] if hold[0] else real_poll(**k))
    now = [100.0]
    follower = Follower([], git=watcher, clock=lambda: now[0])
    events = follower._with_git([shell], True)
    now[0] += 6
    events += follower._with_git([], True)  # shell flushed alone
    hold[0] = False
    now[0] += 1
    events += follower._with_git([], True)  # the reflog lands late
    now[0] += 6
    events += follower._with_git([], True)
    assert len([e for e in events if e.kind == "push"]) == 1


def test_proximity_ignores_reflog_push_outside_shell_candidate_refs(repo, tmp_path, monkeypatch):
    """A shell push with candidate refs must not pair with another remote's push.

    The agent pushes to origin (whose URL mirror shares), so the shell event
    carries ``refs`` but no single ``ref``. An unrelated sessionless push to
    upstream is the only reflog push in the batch. Proximity alone used to
    pair them and give the upstream push the agent's session.
    """
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    git("remote", "add", "mirror", git("remote", "get-url", "origin", cwd=repo), cwd=repo)
    upstream = tmp_path / "upstream.git"
    git("init", "-q", "--bare", str(upstream), cwd=tmp_path)
    git("remote", "add", "upstream", str(upstream), cwd=repo)
    git("push", "-q", "upstream", "main", cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    commit(repo, "next")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert "ref" not in shell.detail
    assert shell.detail["refs"] == "mirror/main origin/main"
    git("push", "-q", "upstream", "main", cwd=repo)

    # First batch holds only the upstream reflog; origin's arrives a tick later.
    real_poll = watcher.poll
    held: list[AgentEvent] = []

    def poll(**kwargs):
        out = real_poll(**kwargs) + held
        held.clear()
        first = [e for e in out if e.detail.get("ref") == "upstream/main"]
        if first:
            held.extend(e for e in out if e not in first)
            return first
        return out

    monkeypatch.setattr(watcher, "poll", poll)
    now = [100.0]
    follower = Follower([], git=watcher, clock=lambda: now[0])
    events = follower._with_git([shell], True)
    for _ in range(3):
        now[0] += 3
        events += follower._with_git([], True)
    pushes = [e for e in events if e.kind == "push"]
    by_ref = {e.detail.get("ref"): e for e in pushes if e.detail.get("ref")}
    assert by_ref["upstream/main"].session != "s"
    assert by_ref["origin/main"].session == "s"
    assert len(pushes) == 2


def test_candidate_ref_shell_push_rejects_reflog_push_of_another_tip(repo, monkeypatch):
    """A candidate-ref shell push must not pair with an overlapping push of another tip.

    The agent pushes tip A to origin (whose URL mirror shares), so the shell event
    carries ``refs`` and a printed ``old..new`` range but no single ``ref``. A
    sessionless push of tip B to mirror lands first and is unique in proximity;
    origin's reflog arrives a tick later. The printed tip must break that pair.
    """
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    git("remote", "add", "mirror", git("remote", "get-url", "origin", cwd=repo), cwd=repo)
    git("fetch", "-q", "mirror", cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    commit(repo, "tip a")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert "ref" not in shell.detail
    assert shell.detail["refs"] == "mirror/main origin/main"
    assert shell.detail.get("sha")
    commit(repo, "tip b")
    git("push", "-q", "mirror", "main", cwd=repo)

    # First batch holds only the mirror reflog; origin's arrives a tick later.
    real_poll = watcher.poll
    held: list[AgentEvent] = []

    def poll(**kwargs):
        out = real_poll(**kwargs) + held
        held.clear()
        first = [e for e in out if e.detail.get("ref") == "mirror/main"]
        if first:
            held.extend(e for e in out if e not in first)
            return first
        return out

    monkeypatch.setattr(watcher, "poll", poll)
    now = [100.0]
    follower = Follower([], git=watcher, clock=lambda: now[0])
    events = follower._with_git([shell], True)
    for _ in range(3):
        now[0] += 3
        events += follower._with_git([], True)
    pushes = [e for e in events if e.kind == "push"]
    by_ref = {e.detail.get("ref"): e for e in pushes if e.detail.get("ref")}
    assert by_ref["mirror/main"].session != "s"
    assert by_ref["origin/main"].session == "s"
    assert len(pushes) == 2


def test_pending_pushes_resolve_each_sha_once_per_pass(repo, monkeypatch):
    """Comparing many pending reflog pushes with one shell push must not re-fork.

    The shell push has candidate refs (a URL mirror shares) and a printed tip, so
    every pending reflog push, and every ``possible`` candidate per pair, is
    compared with it. Resolving each sha afresh made that O(N^2) forks
    (gptme/gptme-contrib#3301 review). A multi-ref push cannot drive this: it
    prints no single tip, so the comparison never runs.
    """
    from gptme_agent_events import follow
    from gptme_agent_events.extractors import landing_detail

    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    git("remote", "add", "mirror", git("remote", "get-url", "origin", cwd=repo), cwd=repo)
    git("fetch", "-q", "mirror", cwd=repo)
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()
    commit(repo, "tip a")
    output = subprocess.run(
        ["git", "push", "origin", "main"],
        cwd=repo,
        env=ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    shell = AgentEvent(
        kind="push",
        ts=iso(NOW),
        harness="claude-code",
        session="s",
        detail=landing_detail("push", "git push origin main", str(repo), output),
    )
    assert shell.detail["refs"] == "mirror/main origin/main"
    assert shell.detail.get("sha")
    for i in range(5):
        commit(repo, f"other {i}")
        git("push", "-q", "mirror", "main", cwd=repo)

    resolved: list[str] = []
    real_git = follow._git

    def counting_git(args, *a, **kw):
        if "rev-parse" in args:
            resolved.append(args[-1])
        return real_git(args, *a, **kw)

    monkeypatch.setattr(follow, "_git", counting_git)
    follower = Follower([], git=watcher, clock=lambda: 100.0)
    follower._with_git([shell], True)
    shell_rev = f"{shell.detail['sha']}^{{commit}}"
    assert resolved.count(shell_rev) == 1, "shell tip never compared, or re-resolved"
    assert len(resolved) == len(set(resolved))


# -- shell results without a hash -----------------------------------------------


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("subdirectory", [False, True])
def test_late_result_without_a_hash_is_not_a_second_commit(repo, tmp_path, linked, subdirectory):
    if linked:
        commit(repo, "base")
        checkout = tmp_path / "linked"
        git("worktree", "add", "-b", "linked", str(checkout), cwd=repo)
        repo = checkout
    directory = repo / "subdir" if subdirectory else repo
    directory.mkdir(exist_ok=True)
    now = [100.0]
    w = GitWatcher()
    w.watch(str(directory))
    w.poll()  # Drain the base commit needed to create a linked worktree.
    f = Follower([], git=w, clock=lambda: now[0])
    sha = commit(repo, "quiet", None)
    assert w.has_head_reflog(str(directory))
    events = f._with_git([], False)
    now[0] += 6
    events += f._with_git([], False)  # released from the reflog alone
    now[0] += 20
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(directory)},  # `git commit -q` prints no hash
    )
    events += f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    assert [e.detail.get("sha") for e in events if e.kind == "commit"] == [sha[:12]]


def test_refused_commit_behind_a_pipe_is_not_a_commit(repo):
    now = [100.0]
    commit(repo, "earlier", None)
    w = GitWatcher(clock=lambda: 4e9)  # the earlier commit is history
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    f._with_git([], False)
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo)},
    )
    events = f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    assert events == []


def test_quiet_commit_without_a_reflog_is_still_reported(repo):
    """core.logAllRefUpdates=false: the shell result is the only evidence."""
    git("config", "core.logAllRefUpdates", "false", cwd=repo)
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "quiet", None)
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo)},
    )
    assert f._with_git([shell], False) == []
    now[0] += 6
    assert f._with_git([], False) == [shell]


def test_quiet_commit_in_an_unknown_directory_is_still_reported(repo):
    """`cd "$WT" && git commit -q`: the session cwd's reflog proves nothing."""
    now = [100.0]
    commit(repo, "earlier", None)
    w = GitWatcher(clock=lambda: 4e9)
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    shell = AgentEvent(
        kind="commit",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"cwd": str(repo)},
    )
    assert f._with_git([shell], False) == []
    now[0] += 6
    assert f._with_git([], False) == [shell]


@pytest.mark.parametrize(
    "detail", [{"ref": "origin/main"}, {"remote": "origin"}], ids=["new-branch", "quiet"]
)
def test_late_push_result_without_a_hash_is_not_a_second_push(repo, detail):
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "c", None)
    git("push", "-q", "origin", "main", cwd=repo)
    events = f._with_git([], True)
    now[0] += 6
    events += f._with_git([], True)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), **detail},
    )
    now[0] += 20
    events += f._with_git([shell], False)
    now[0] += 6
    events += f._with_git([], False)
    assert [e.detail.get("source") for e in events if e.kind == "push"] == ["git"]
    # The receipt is used up: a further push without a reflog is a push of its own.
    f._with_git([shell], False)
    now[0] += 6
    assert f._with_git([], False) == [shell]


@pytest.mark.parametrize(
    "detail", [{"ref": ""}, {"remote": "mirror"}, {}], ids=["url", "other-remote", "unknown"]
)
def test_push_that_went_elsewhere_does_not_use_up_a_receipt(repo, detail):
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "c", None)
    git("push", "-q", "origin", "main", cwd=repo)
    f._with_git([], True)
    now[0] += 6
    f._with_git([], True)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), **detail},
    )
    f._with_git([shell], False)
    now[0] += 6
    assert f._with_git([], False) == [shell]


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize(
    "command", ["git push -q origin feature", "git push -q origin", "git push -q"]
)
def test_quiet_push_in_a_single_branch_clone_is_not_a_late_report_of_another_branch(
    repo, monkeypatch, command
):
    """A feature push leaves no receipt, so it must not use up main's."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    now = [100.0]
    git(
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/main:refs/remotes/origin/main",
        cwd=repo,
    )
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "c", None)
    git("push", "-q", "origin", "main", cwd=repo)
    f._with_git([], True)
    now[0] += 6
    f._with_git([], True)
    git("checkout", "-q", "-b", "feature", cwd=repo)
    git("config", "push.default", "current", cwd=repo)
    git(*command.split()[1:], cwd=repo)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail=landing_detail("push", command, str(repo), ""),
    )
    assert shell.detail["ref"] == ""
    f._with_git([shell], False)
    now[0] += 6
    assert f._with_git([], False) == [shell]


@pytest.mark.parametrize("late", [False, True], ids=["fast", "late"])
@pytest.mark.parametrize("pushed", [("main", "other"), ("main",)], ids=["both", "one-twice"])
def test_quiet_push_of_two_branches_is_reported_once_per_branch(repo, late, pushed):
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "c", None)
    git("branch", "other", cwd=repo)
    git("push", "-q", "origin", *pushed, cwd=repo)
    if len(pushed) == 1:  # two receipts, but none for the other branch
        commit(repo, "d", None)
        git("push", "-q", "origin", "main", cwd=repo)
    events = f._with_git([], True)
    if late:
        now[0] += 26
        events += f._with_git([], True)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="s",
        tool="Bash",
        detail={"dir": str(repo), "refs": "origin/main origin/other"},
    )
    events += f._with_git([shell], False)
    for _ in range(2):
        now[0] += 6
        events += f._with_git([], False)
    pushes = [e for e in events if e.kind == "push"]
    assert sorted(e.detail["ref"] for e in pushes if e is not shell) == [
        f"origin/{b}" for b in (pushed if len(pushed) == 2 else ("main", "main"))
    ]
    assert (shell in pushes) is (len(pushed) == 1)


@pytest.mark.parametrize("command", ["git push -q origin main", "git push origin main"])
@pytest.mark.parametrize("late", [False, True], ids=["fast", "late"])
def test_push_of_another_sessions_tip_is_reported_once(repo, command, late, monkeypatch):
    """After a rebase the tip's trailer names its author, not the session that pushed (#2372)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    now = [100.0]
    w = GitWatcher()
    w.watch(str(repo))
    f = Follower([], git=w, clock=lambda: now[0])
    commit(repo, "authored earlier", "sess-A")
    pushed = subprocess.run(
        command.split(), cwd=repo, env=ENV, check=True, capture_output=True, text=True
    )
    events = f._with_git([], True)
    if late:
        now[0] += 26
        events += f._with_git([], True)
    shell = AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session="sess-B",
        tool="Bash",
        detail=landing_detail("push", command, str(repo), pushed.stderr),
    )
    events += f._with_git([shell], False)
    for _ in range(2):
        now[0] += 6
        events += f._with_git([], False)
    assert [e.detail.get("source") for e in events if e.kind == "push"] == ["git"]


# -- renamed remotes ----------------------------------------------------------


def test_first_sight_of_many_remote_branches_compares_namesakes_only(tmp_path, monkeypatch):
    """Comparing every new reflog with every known one took 11 s for 1,000 branches."""
    watcher = GitWatcher()
    root = watcher._remote_root = tmp_path / "logs" / "refs" / "remotes"
    (root / "origin").mkdir(parents=True)
    compared = []
    is_relative_to = Path.is_relative_to

    def counted(self, *other):
        compared.append(self)
        return is_relative_to(self, *other)

    monkeypatch.setattr(Path, "is_relative_to", counted)
    for i in range(50):
        log = root / "origin" / f"b{i}"
        log.write_text(f"{0:040x} {i:040x} A <a@b> 2000000000 +0000\tupdate by push\n")
        assert len(watcher._new_lines(log, 0.0)) == 1
    assert len(compared) <= 100  # was 50 * 50 / 2


def test_remote_rename_does_not_repeat_pushes(repo):
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    w.poll()
    commit(repo, "c", "s")
    git("push", "-q", "origin", "main", cwd=repo)
    assert [e.kind for e in w.poll(rediscover=True)] == ["commit", "push"]
    git("remote", "rename", "origin", "upstream", cwd=repo)
    assert w.poll(rediscover=True) == []
    # Pushes after the rename are reported, once each.
    commit(repo, "d", "s")
    git("push", "-q", "upstream", "main", cwd=repo)
    refs = [e.detail.get("ref") for e in w.poll(rediscover=True) if e.kind == "push"]
    assert refs == ["upstream/main"]


def test_remote_rename_seen_by_a_hot_poll_does_not_repeat_pushes(repo):
    w = GitWatcher(slack=120)
    w.watch(str(repo))
    w.poll()
    commit(repo, "c", "s")
    git("push", "-q", "origin", "main", cwd=repo)
    assert [e.kind for e in w.poll(rediscover=True)] == ["commit", "push"]
    git("remote", "rename", "origin", "upstream", cwd=repo)
    assert w.poll() == []
    assert w.poll(rediscover=True) == []

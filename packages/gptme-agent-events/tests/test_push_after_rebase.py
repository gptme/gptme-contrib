"""A push whose tip carries another session's trailer is one push, by the pusher.

After a rebase or cherry-pick the tip keeps its author's ``Git-Session-Id``
(gptme/gptme-contrib#2372).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from gptme_agent_events import Follower
from gptme_agent_events.event import AgentEvent
from gptme_agent_events.gitwatch import GitWatcher

# The repo runs pytest with --import-mode=importlib, which leaves sibling test
# modules off sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_commit_dedup import commit, git, repo  # noqa: E402, F401  (fixture)


def _follower(repo, now):  # noqa: F811
    watcher = GitWatcher()
    watcher.watch(str(repo))
    watcher.poll()  # everything so far is old news
    return Follower([], git=watcher, clock=lambda: now[0])


def _shell(repo, session, **detail):  # noqa: F811
    return AgentEvent(
        kind="push",
        ts="2099-01-01T00:00:00+00:00",
        harness="claude-code",
        session=session,
        tool="Bash",
        detail={"dir": str(repo), **detail},
    )


def _drain(follower, now, shells):
    events = follower._with_git(shells, True)
    for _ in range(2):
        now[0] += 6
        events += follower._with_git([], True)
    return _pushes(events)


def _pushes(events):
    return sorted((e.session, e.detail.get("ref", "")) for e in events if e.kind == "push")


@pytest.mark.parametrize("printed", [False, True])
def test_push_of_another_sessions_commit_is_reported_once(repo, printed):  # noqa: F811
    now = [100.0]
    commit(repo, "base")
    git("push", "-q", "origin", "main", cwd=repo)
    follower = _follower(repo, now)
    sha = commit(repo, "authored earlier", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    detail = {"sha": sha[:7], "ref": "origin/main"} if printed else {}
    pushes = _drain(follower, now, [_shell(repo, "sess-B", **detail)])
    assert pushes == [("sess-B", "origin/main")]


def test_sessions_pushing_together_keep_their_own_push(repo):  # noqa: F811
    """Two sessions push their own commits inside the window: still paired by session."""
    now = [100.0]
    follower = _follower(repo, now)
    commit(repo, "a", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    git("checkout", "-q", "-b", "other", cwd=repo)
    commit(repo, "b", "sess-B")
    git("push", "-q", "origin", "other", cwd=repo)
    pushes = _drain(follower, now, [_shell(repo, "sess-B"), _shell(repo, "sess-A")])
    assert pushes == [("sess-A", "origin/main"), ("sess-B", "origin/other")]


@pytest.mark.parametrize("extra", ["shell", "reflog"])
def test_ambiguous_push_of_another_sessions_commit_is_not_guessed(repo, extra):  # noqa: F811
    """With two candidates on either side nothing is paired, so nothing is lost."""
    now = [100.0]
    follower = _follower(repo, now)
    commit(repo, "a", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    shells = [_shell(repo, "sess-B")]
    if extra == "shell":
        shells.append(_shell(repo, "sess-C"))
    else:
        git("checkout", "-q", "-b", "other", cwd=repo)
        commit(repo, "d", "sess-D")
        git("push", "-q", "origin", "other", cwd=repo)
    sessions = [session for session, _ in _drain(follower, now, shells)]
    assert sessions == (
        ["sess-A", "sess-B", "sess-C"] if extra == "shell" else ["sess-A", "sess-B", "sess-D"]
    )


@pytest.mark.parametrize("rival_first", [False, True])
def test_late_result_of_the_author_still_gets_its_own_push(repo, rival_first):  # noqa: F811
    """A's result lags its reflog entry while a push by B is already waiting."""
    now = [100.0]
    follower = _follower(repo, now)
    if rival_first:
        events = follower._with_git([_shell(repo, "sess-B")], True)
        now[0] += 3
    else:
        events = []
    commit(repo, "a", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    events += follower._with_git([] if rival_first else [_shell(repo, "sess-B")], True)
    now[0] += 1
    events += follower._with_git([_shell(repo, "sess-A")], True)
    for _ in range(3):
        now[0] += 6
        events += follower._with_git([], True)
    assert _pushes(events) == [("sess-A", "origin/main"), ("sess-B", "")]


def test_shell_push_waits_for_a_later_reflog_entry(repo):  # noqa: F811
    """The reflog push is held for its own session, so the shell push is held for it."""
    now = [100.0]
    follower = _follower(repo, now)
    events = follower._with_git([_shell(repo, "sess-B")], True)
    now[0] += 3
    commit(repo, "a", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    for _ in range(6):
        events += follower._with_git([], True)
        now[0] += 2
    assert _pushes(events) == [("sess-B", "origin/main")]


def test_released_reflog_push_still_counts_as_a_rival(repo):  # noqa: F811
    """Two reflog pushes could be B's; the first one's release does not settle it."""
    now = [100.0]
    follower = _follower(repo, now)
    commit(repo, "a", "sess-A")
    git("push", "-q", "origin", "main", cwd=repo)
    events = follower._with_git([], True)
    now[0] += 2
    events += follower._with_git([_shell(repo, "sess-B")], True)
    now[0] += 1
    git("checkout", "-q", "-b", "other", cwd=repo)
    commit(repo, "d", "sess-D")
    git("push", "-q", "origin", "other", cwd=repo)
    for _ in range(6):
        events += follower._with_git([], True)
        now[0] += 2
    assert _pushes(events) == [
        ("sess-A", "origin/main"),
        ("sess-B", ""),
        ("sess-D", "origin/other"),
    ]


@pytest.mark.parametrize("rebased_first", [False, True])
def test_push_paired_with_its_own_session_is_no_rival(repo, rebased_first):  # noqa: F811
    """C's own push is settled by session, which leaves B's as the only candidate."""
    now = [100.0]
    follower = _follower(repo, now)
    pushes = [("main", "sess-A"), ("other", "sess-C")]
    for branch, author in pushes if rebased_first else pushes[::-1]:
        git("checkout", "-q", "-B", branch, cwd=repo)
        commit(repo, author, author)
        git("push", "-q", "origin", branch, cwd=repo)
    # C's result arrives last, when both reflog pushes have waited long enough.
    events = follower._with_git([_shell(repo, "sess-B")], True)
    now[0] += 5
    events += follower._with_git([_shell(repo, "sess-C")], True)
    for _ in range(3):
        now[0] += 6
        events += follower._with_git([], True)
    assert _pushes(events) == [("sess-B", "origin/main"), ("sess-C", "origin/other")]

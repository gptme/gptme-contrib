"""A push whose tip carries another session's trailer is one push, by the pusher.

After a rebase or cherry-pick the tip keeps its author's ``Git-Session-Id``
(gptme/gptme-contrib#2372).
"""

from __future__ import annotations

import pytest
from gptme_agent_events import Follower
from gptme_agent_events.event import AgentEvent
from gptme_agent_events.gitwatch import GitWatcher

from test_commit_dedup import commit, git, repo  # noqa: F401  (fixture)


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
    return sorted((e.session, e.harness) for e in events if e.kind == "push")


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
    assert pushes == [("sess-B", "claude-code")]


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
    assert [session for session, _ in pushes] == ["sess-A", "sess-B"]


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

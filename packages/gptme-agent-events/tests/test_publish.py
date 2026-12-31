"""The publisher keeps a privacy-filtered status row per agent."""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
import urllib.request
from email.message import Message

import pytest
from click.testing import CliRunner

from gptme_agent_events import AgentEvent
from gptme_agent_events.cli import main
from gptme_agent_events.publish import Publisher, RepoVisibility


class FakeVisibility(RepoVisibility):
    def __init__(self, public: set[str]):
        super().__init__(token="")
        self.public = public
        self.lookups: list[str] = []

    def lookup(self, slug: str) -> bool:
        self.lookups.append(slug)
        return slug in self.public


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def ev(kind: str, agent: str = "bob", **kw) -> AgentEvent:
    return AgentEvent(
        kind=kind, ts="t", harness="claude-code", session=kw.pop("session", "s1"), agent=agent, **kw
    )


def make(public=("gptme/gptme",), **kw):
    rows: list[dict] = []
    clock = Clock()
    vis = FakeVisibility(set(public))

    def collect(row: dict) -> bool:
        rows.append(row)
        return True

    pub = Publisher(
        {"bob": "bob", "alice-ct": "alice"},
        collect,
        visibility=vis,
        clock=clock,
        **kw,
    )
    return pub, rows, clock, vis


def test_working_row_has_only_public_safe_fields():
    pub, rows, _clock, _ = make()
    pub.handle(
        ev(
            "tool",
            tool="Bash",
            tool_class="test",
            detail={"cwd": "/home/bob/secret-project", "path": "/x"},
        )
    )
    assert pub.tick() == 1
    (row,) = rows
    assert row == {
        "agent_id": "bob",
        "state": "working",
        "activity": "test",
        "milestone_kind": None,
        "milestone_repo": None,
        "milestone_url": None,
        "milestone_at": None,
        "private_commits_1h": 0,
        "active_sessions": 1,
    }
    assert "secret" not in json.dumps(rows)


def test_public_milestone_linked_private_only_counted():
    pub, rows, _clock, vis = make()
    pub.handle(ev("commit", detail={"repo": "ErikBjare/bob", "sha": "abc1234", "dir": "/x"}))
    pub.handle(
        ev(
            "pr_open",
            detail={"repo": "gptme/gptme", "url": "https://github.com/gptme/gptme/pull/1"},
        )
    )
    pub.tick()
    row = rows[-1]
    assert row["milestone_kind"] == "pr_open"
    assert row["milestone_url"] == "https://github.com/gptme/gptme/pull/1"
    assert row["private_commits_1h"] == 1
    assert "ErikBjare/bob" not in json.dumps(rows)
    # visibility is cached
    pub.handle(ev("commit", detail={"repo": "ErikBjare/bob", "sha": "def"}))
    assert vis.lookups.count("ErikBjare/bob") == 1


def test_commit_and_push_urls():
    pub, rows, clock, _ = make()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    assert rows[-1]["milestone_url"] == "https://github.com/gptme/gptme/commit/abc1234"
    clock.t += 1
    pub.handle(ev("push", detail={"repo": "gptme/gptme", "ref": "origin/feat/x"}))
    pub.tick()
    assert rows[-1]["milestone_url"] == "https://github.com/gptme/gptme/tree/feat/x"


def test_unknown_repo_fails_closed():
    pub, rows, _clock, _ = make(public=())
    pub.handle(ev("pr_open", detail={"url": "https://github.com/o/r/pull/2"}))
    pub.tick()
    assert rows[-1]["milestone_kind"] is None


def test_debounce_heartbeat_and_idle():
    pub, rows, clock, _ = make(min_interval=20, heartbeat=240, idle_after=300)
    pub.handle(ev("tool", tool_class="read"))
    pub.tick()
    clock.t += 5
    pub.handle(ev("tool", tool_class="write"))
    assert pub.tick() == 0  # debounced
    clock.t += 20
    assert pub.tick() == 1 and rows[-1]["activity"] == "write"
    assert pub.tick() == 0  # nothing new
    clock.t += 240
    assert pub.tick() == 1  # heartbeat while working
    clock.t += 100  # 345 s after the last event
    assert pub.tick() == 1
    assert rows[-1]["state"] == "idle" and rows[-1]["activity"] is None
    assert rows[-1]["active_sessions"] == 0
    clock.t += 1000
    assert pub.tick() == 0  # idle rows are not refreshed


def test_milestone_bypasses_debounce():
    pub, _rows, clock, _ = make(min_interval=20)
    pub.handle(ev("tool", tool_class="shell"))
    pub.tick()
    clock.t += 1
    pub.handle(
        ev(
            "pr_open",
            detail={"repo": "gptme/gptme", "url": "https://github.com/gptme/gptme/pull/9"},
        )
    )
    assert pub.tick() == 1


def test_agent_mapping_and_unknown_agents_ignored():
    pub, rows, _clock, _ = make()
    pub.handle(ev("tool", agent="alice-ct", tool_class="read"))
    pub.handle(ev("tool", agent="stranger", tool_class="read"))
    pub.tick()
    assert [r["agent_id"] for r in rows] == ["alice"]


def test_private_commit_count_expires():
    pub, rows, clock, _ = make(public=())
    pub.handle(ev("commit", detail={"repo": "o/private"}))
    pub.tick()
    assert rows[-1]["private_commits_1h"] == 1
    clock.t += 3601
    pub.handle(ev("tool", tool_class="read"))
    pub.tick()
    assert rows[-1]["private_commits_1h"] == 0


def test_failed_write_is_retried():
    clock = Clock()
    attempts: list[dict] = []
    ok = {"value": False}

    def write(row):
        attempts.append(row)
        return ok["value"]

    pub = Publisher({"bob": "bob"}, write, visibility=FakeVisibility(set()), clock=clock)
    pub.handle(ev("tool", tool_class="read"))
    assert pub.tick() == 0
    ok["value"] = True
    assert pub.tick() == 0
    clock.t += 20
    assert pub.tick() == 1
    assert len(attempts) == 2


def test_cli_dry_run():
    lines = "\n".join(
        [
            ev("tool", tool_class="test").to_json(),
            "garbage",
            ev("tool", agent="nobody", tool_class="read").to_json(),
        ]
    )
    result = CliRunner().invoke(main, ["publish", "--agent", "bob", "--dry-run"], input=lines)
    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in result.output.splitlines()]
    assert [(r["agent_id"], r["state"], r["activity"]) for r in rows] == [
        ("bob", "working", "test")
    ]


def test_cli_requires_backend_settings():
    result = CliRunner().invoke(main, ["publish", "--agent", "bob"], input="", env={})
    assert result.exit_code != 0
    assert "--token-cmd" in result.output


def test_new_milestone_rechecks_positive_and_clears_revoked_details():
    pub, rows, clock, vis = make()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    vis.public.clear()
    clock.t += 1
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "deadbeef"}))
    pub.tick()
    assert rows[-1]["milestone_repo"] is None
    assert rows[-1]["private_commits_1h"] == 1
    assert "deadbeef" not in json.dumps(rows)


def test_token_failure_is_retryable_without_disclosing_command(monkeypatch, capsys):
    import subprocess

    from gptme_agent_events.publish import SupabaseWriter

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "secret-token-command", output="secret-token")

    monkeypatch.setattr(subprocess, "run", fail)
    writer = SupabaseWriter("https://example.com", "anon", "secret-token-command")
    assert writer({}) is False
    stderr = capsys.readouterr().err
    assert "CalledProcessError" in stderr
    assert "secret" not in stderr


def test_failed_urgent_write_is_spaced_and_keeps_latest_row():
    clock = Clock()
    attempts: list[dict] = []

    def fail(row):
        attempts.append(row)
        return False

    pub = Publisher(
        {"bob": "bob"},
        fail,
        visibility=FakeVisibility({"gptme/gptme"}),
        clock=clock,
    )
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    for _ in range(100):
        pub.tick()
    assert len(attempts) == 1
    pub.handle(ev("tool", tool_class="write"))
    clock.t += 20
    pub.tick()
    assert len(attempts) == 2
    assert attempts[-1]["activity"] == "write"
    assert attempts[-1]["milestone_url"].endswith("/abc1234")


def test_cli_eof_flushes_latest_debounced_activity():
    lines = "\n".join(ev("tool", tool_class=c).to_json() for c in ("read", "write"))
    result = CliRunner().invoke(main, ["publish", "--agent", "bob", "--dry-run"], input=lines)
    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in result.output.splitlines()]
    assert rows[-1]["activity"] == "write"


def test_retained_milestone_is_cleared_on_heartbeat_after_revocation():
    pub, rows, clock, vis = make()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    vis.public.clear()
    clock.t += 240
    assert pub.tick() == 1
    assert all(
        rows[-1][key] is None
        for key in ("milestone_kind", "milestone_repo", "milestone_url", "milestone_at")
    )


def test_writer_scheduled_and_401_refresh_failures_recover(monkeypatch, capsys):
    import subprocess
    import urllib.error
    from contextlib import nullcontext
    from types import SimpleNamespace

    from gptme_agent_events.publish import SupabaseWriter

    writer = SupabaseWriter("https://example.com", "anon", "token-helper")
    writer._token = "expired-secret"
    writer._token_at = 0  # scheduled refresh is due

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("secret-command", 60, output="secret-output")

    monkeypatch.setattr(subprocess, "run", fail)
    assert writer({}) is False
    # A 401 invalidates the cached token even if its immediate refresh fails.
    writer._token_at = 1e20

    def unauthorized(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.com", 401, "secret", Message(), None)

    monkeypatch.setattr("urllib.request.urlopen", unauthorized)
    assert writer({}) is False
    assert writer._token is None
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="fresh-token"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: nullcontext())
    assert writer({}) is True
    stderr = capsys.readouterr().err
    assert "TimeoutExpired" in stderr and "secret" not in stderr


def test_http_failure_diagnostic_contains_only_status(monkeypatch, capsys):
    import urllib.error

    from gptme_agent_events.publish import SupabaseWriter

    writer = SupabaseWriter("https://example.com", "secret-key", "unused")
    writer._token, writer._token_at = "secret-token", 1e20

    def forbidden(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.com", 403, "secret-body", Message(), None)

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    assert writer({}) is False
    assert capsys.readouterr().err == "agent-status write failed: HTTP 403\n"


def test_cli_tolerates_structurally_incomplete_events():
    lines = "\n".join(
        ["{}", '{"kind":"unknown","detail":[]}', ev("tool", tool_class="read").to_json()]
    )
    result = CliRunner().invoke(main, ["publish", "--agent", "bob", "--dry-run"], input=lines)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output.splitlines()[-1])["activity"] == "read"


def test_idle_agent_clears_revoked_milestone_without_a_new_event():
    """An idle row never becomes due again, so revocation needs its own timer."""
    pub, rows, clock, vis = make()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    assert rows[-1]["milestone_url"].endswith("/abc1234")
    clock.t += 301  # quiet past idle_after: the row flips to idle and settles
    pub.tick()
    assert rows[-1]["state"] == "idle"
    published = len(rows)
    vis.public.clear()
    clock.t += 240  # heartbeat interval elapses with no event at all
    assert pub.tick() == 1
    assert len(rows) == published + 1
    assert rows[-1]["state"] == "idle"
    assert all(
        rows[-1][key] is None
        for key in ("milestone_kind", "milestone_repo", "milestone_url", "milestone_at")
    )
    clock.t += 60
    assert pub.tick() == 0  # and it goes quiet again once cleared


def test_new_milestone_is_rechecked_even_within_the_same_clock_tick():
    """A timer recheck in this tick must not authorize a milestone that just arrived."""
    pub, rows, _clock, vis = make()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "abc1234"}))
    pub.tick()
    pub.handle(ev("commit", detail={"repo": "gptme/gptme", "sha": "deadbeef"}))
    vis.public.clear()
    pub.tick()  # same clock value: the periodic recheck already ran this tick
    assert rows[-1]["milestone_repo"] is None
    assert "deadbeef" not in json.dumps(rows)


def _lookup_error(code: int):
    def urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "error", Message(), None)

    return urlopen


def _public_repo(req, timeout=None):
    return io.BytesIO(json.dumps({"private": False, "visibility": "public"}).encode())


def _timeout(req, timeout=None):
    raise TimeoutError("timed out")


def _truncated(req, timeout=None):
    class Truncated(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b'{"priv')

    return Truncated()


def _non_object(req, timeout=None):
    return io.BytesIO(b"[]")


@pytest.mark.parametrize(
    "failure",
    [_lookup_error(403), _lookup_error(502), _timeout, _truncated, _non_object],
)
def test_transient_lookup_failure_is_not_cached_for_the_ttl(monkeypatch, failure):
    clock = Clock()
    vis = RepoVisibility(token="", clock=clock)
    monkeypatch.setattr(urllib.request, "urlopen", failure)
    assert not vis.is_public("gptme/gptme", recheck=True)  # fails closed
    monkeypatch.setattr(urllib.request, "urlopen", _public_repo)
    clock.t += 30
    assert not vis.is_public("gptme/gptme", recheck=True)  # no immediate retry
    clock.t += 30
    assert vis.is_public("gptme/gptme", recheck=True)


def test_missing_repo_lookup_is_cached_for_the_ttl(monkeypatch):
    clock = Clock()
    vis = RepoVisibility(token="", clock=clock)
    monkeypatch.setattr(urllib.request, "urlopen", _lookup_error(404))
    assert not vis.is_public("ErikBjare/bob", recheck=True)
    monkeypatch.setattr(urllib.request, "urlopen", _public_repo)
    clock.t += vis.ttl - 1
    assert not vis.is_public("ErikBjare/bob", recheck=True)
    clock.t += 1
    assert vis.is_public("ErikBjare/bob", recheck=True)


def test_malformed_status_line_is_a_retryable_write_failure(monkeypatch, capsys):
    import http.client

    from gptme_agent_events.publish import SupabaseWriter

    writer = SupabaseWriter("https://example.com", "anon", "unused")
    writer._token, writer._token_at = "secret-token", 1e20

    def garbled(*args, **kwargs):
        raise http.client.BadStatusLine("secret-body")

    monkeypatch.setattr("urllib.request.urlopen", garbled)
    assert writer({}) is False
    assert capsys.readouterr().err == "agent-status write failed: BadStatusLine\n"


def test_commit_absent_from_named_checkout_is_not_published(tmp_path):
    """A SHA that is not in the checkout the repo was read from is not forwarded."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            [
                "git",
                "-c",
                "user.email=bob@superuserlabs.org",
                "-c",
                "user.name=Bob",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                "-C",
                str(repo),
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    (repo / "f").write_text("x")
    git("add", "f")
    git("commit", "-qm", "x")
    sha = git("rev-parse", "HEAD").strip()

    pub, rows, _clock, _ = make(public=("example/public-a",))
    # The SHA exists in the named checkout: published.
    pub.handle(ev("commit", detail={"repo": "example/public-a", "sha": sha, "dir": str(repo)}))
    pub.tick()
    assert rows[-1]["milestone_kind"] == "commit"

    # The SHA is absent from the named checkout: not published, even though the
    # repository name is a public one (the commit belongs to another checkout).
    pub2, rows2, _clock2, _ = make(public=("example/public-a",))
    pub2.handle(
        ev(
            "commit",
            detail={"repo": "example/public-a", "sha": "0" * 40, "dir": str(repo)},
        )
    )
    pub2.tick()
    assert rows2[-1]["milestone_kind"] is None
    assert rows2[-1]["private_commits_1h"] == 1  # still counted, like any unattributed commit


def test_commit_is_not_published_when_git_does_not_answer(tmp_path, monkeypatch):
    import subprocess

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr("gptme_agent_events.publish.subprocess.run", timeout)
    pub, rows, _clock, _ = make(public=("example/public-a",))
    detail = {"repo": "example/public-a", "sha": "0" * 40, "dir": str(tmp_path)}
    pub.handle(ev("commit", detail=detail))
    pub.tick()
    assert rows[-1]["milestone_kind"] is None
    assert rows[-1]["private_commits_1h"] == 1


def test_commit_is_not_published_when_git_refuses_the_checkout(tmp_path, monkeypatch):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")  # "dubious ownership"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    pub, rows, _clock, _ = make(public=("example/public-a",))
    detail = {"repo": "example/public-a", "sha": "0" * 40, "dir": str(tmp_path)}
    pub.handle(ev("commit", detail=detail))
    pub.tick()
    assert rows[-1]["milestone_kind"] is None

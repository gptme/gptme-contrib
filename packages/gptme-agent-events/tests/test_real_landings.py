"""Only what really happened is an event: not previews, mentions, or background and stopped commands."""

from __future__ import annotations

import os
import subprocess

import pytest

from gptme_agent_events import ClaudeCodeExtractor, GptmeExtractor
from gptme_agent_events.classify import landing_kinds
from gptme_agent_events.extractors import landing_detail
from gptme_sessions import shell_parse


@pytest.mark.parametrize(
    "command, expected",
    [
        ('grep -rn "gh pr create" docs/', []),
        ("echo 'gh pr create'", []),
        ("cat > t.py <<'PY'\ns = 'gh pr create'\nPY", []),
        ("gh pr create --title t --body 'supports --dry-run'", ["pr_open"]),
        ("gh pr create --fill", ["pr_open"]),
        ("gh pr create --fill --dry-run", []),
        ("make test && gh pr create --fill", ["pr_open"]),
        ("make test && gh pr create --help", []),
    ],
)
@pytest.mark.parametrize("tree_sitter", [True, False])
def test_pr_open_needs_a_real_gh_pr_create(monkeypatch, tree_sitter, command, expected):
    if not tree_sitter:  # an optional extra, so a plain install runs without it
        monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", False)
    assert landing_kinds(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "git commit --dry-run",
        "git commit -a --dry-run",
        "git commit --help",
        "git-safe-commit --help",
        "git push --dry-run",
        "git push -n origin master",
    ],
)
def test_commands_that_land_nothing(command):
    assert landing_kinds(command) == []


def test_message_that_mentions_dry_run_is_still_a_commit():
    assert landing_kinds('git commit -m "support --dry-run"') == ["commit"]
    assert landing_kinds("git commit -n -m x") == ["commit"]  # -n is --no-verify here


@pytest.mark.parametrize(
    "notice",
    [
        "Command running in background with ID: b1. Output is being written to: /tmp/b1.output.",
        "Command did not complete within its 120s timeout and was moved to the background"
        " (ID: b1). Output is being written to: /tmp/b1.output.",
        "Command was moved to the background (ID: b1) so that a message that arrived while it"
        " was running could be handled.",
    ],
)
def test_background_launch_is_not_a_landing(notice):
    x = ClaudeCodeExtractor("s")
    args = {"command": "git commit -m x", "run_in_background": True}
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": args}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = notice
    assert x.feed({"type": "user", "message": {"content": [result]}}) == []


def test_foreground_output_that_quotes_the_notice_still_lands():
    x = ClaudeCodeExtractor("s")
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git commit -m x"}}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = "[m abc1234] x\nCommand running in background with ID: b1."
    events = x.feed({"type": "user", "message": {"content": [result]}})
    assert [e.kind for e in events] == ["commit"]


@pytest.mark.parametrize("start", ["Promoted to", "Started"])
def test_gptme_background_job_is_not_a_landing(start):
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = f"{start} background shell job #1: `git commit -m x`"
    assert x.feed(result) == []
    assert not x.has_open_calls


@pytest.mark.parametrize(
    "status", ["Command timed out (after 8.0s)", "Command killed (output exceeded 10 MiB cap)"]
)
def test_a_stopped_command_is_an_error(status):
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = f"{status}: `git commit -m x`\n\nNo output before timeout\n"
    assert [e.kind for e in x.feed(result)] == ["error"]


def test_printing_a_timeout_line_is_not_a_timeout():
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = "Ran command\n\n```stdout\nCommand timed out (after 8s)\n```"
    assert [e.kind for e in x.feed(result)] == ["commit"]


@pytest.mark.parametrize(
    "content", ["All done.\n\n```complete\n```", "All done.\n@complete(c1): {}"]
)
def test_complete_ends_the_turn(content):
    record = {"role": "assistant", "content": content, "timestamp": "2026-12-28T10:00:00"}
    assert [e.kind for e in GptmeExtractor("s").feed(record)] == ["tool", "turn_end"]


def test_pr_that_already_exists_is_not_opened():
    x = ClaudeCodeExtractor("s")
    args = {"command": "gh pr create --fill 2>&1 || true"}
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": args}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = (
        'a pull request for branch "fix" into branch "master" already exists:\n'
        "https://github.com/o/r/pull/5"
    )
    assert x.feed({"type": "user", "message": {"content": [result]}}) == []


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
def test_quiet_push_says_where_it_went(tmp_path, monkeypatch):
    """The follower may only take it for a late report of a push to the same remote."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    url = "https://example.com/o/r.git"

    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    def where(command):
        detail = landing_detail("push", command, str(tmp_path), "")
        return {k: v for k, v in detail.items() if k != "dir"}

    subprocess.run(["git", "init", "-q", "-b", "main", tmp_path], check=True)
    git("remote", "add", "origin", url)
    assert where("git push -q https://example.com/other.git main") == {"ref": ""}
    assert where("git push -q -o ci.skip 'https://u:p@example.com/other.git' main") == {"ref": ""}
    assert where("git push -q origin main") == {"ref": "origin/main"}
    assert where(f"git push -q {url} main") == {"ref": "origin/main"}
    for unknown in ('git push -q "$URL" main', "git push -q --repo=x", "git push -q"):
        assert where(unknown) == {}, unknown

    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("branch", "-q", "--set-upstream-to=origin/main")
    assert where("git push -q") == {"ref": "origin/main"}
    # Pushes that write no refs/remotes reflog entry must not be paired with
    # (and so dropped for) an earlier branch push's receipt.
    git("tag", "v1")
    for command in (
        "git push -q origin v1",
        "git push -q origin --tags",
        "git push -q origin --delete main",
        "git push -q origin :main",
        "git push -q origin HEAD:refs/for/main",
    ):
        assert where(command) == {}, command
    assert where("git push -q origin HEAD:main") == {"ref": "origin/main"}
    assert where("git push -q origin +main:main") == {"ref": "origin/main"}
    assert where("git push -q origin HEAD") == {"ref": "origin/main"}
    assert where("git push -q origin main other") == {"refs": "origin/main origin/other"}


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
def test_quiet_push_of_an_untracked_branch_leaves_no_receipt(tmp_path, monkeypatch):
    """A single-branch clone updates no refs/remotes entry for any other branch."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    def where(command):
        detail = landing_detail("push", command, str(tmp_path), "")
        return {k: v for k, v in detail.items() if k != "dir"}

    subprocess.run(["git", "init", "-q", "-b", "main", tmp_path], check=True)
    git("remote", "add", "-t", "main", "origin", "https://example.com/o/r.git")
    git("checkout", "-q", "-b", "feature")
    assert where("git push -q origin feature") == {"ref": ""}
    assert where("git push -q origin HEAD") == {"ref": ""}
    assert where("git push -q origin feature:feature2") == {"ref": ""}
    assert where("git push -q origin feature:main") == {"ref": "origin/main"}
    assert where("git push -q origin main feature") == {"ref": "origin/main"}
    # Wildcard and renamed tracking namespaces map the branch where git stores it.
    git("config", "--replace-all", "remote.origin.fetch", "+refs/heads/rel/*:refs/remotes/o/r-*")
    assert where("git push -q origin rel/1") == {"ref": "o/r-1"}
    assert where("git push -q origin feature") == {"ref": ""}
    git("config", "--unset-all", "remote.origin.fetch")
    assert where("git push -q origin feature") == {"ref": ""}


def test_pr_url_with_a_rival_is_not_linked():
    old, new = (f"https://github.com/o/r/pull/{n}" for n in (12, 13))
    command = "gh pr view 12 --json url -q .url && gh pr create --fill"
    assert landing_detail("pr_open", command, None, f"{old}\n{new}\n") == {}
    assert landing_detail("pr_open", command, None, f"{new}\n") == {}
    assert landing_detail("pr_open", "gh pr create --fill", None, f"{new}\n")["url"] == new

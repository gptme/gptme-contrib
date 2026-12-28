"""Only what really happened is an event: not previews, mentions, or background and stopped commands."""

from __future__ import annotations

import subprocess

import pytest

from gptme_agent_events import ClaudeCodeExtractor, GptmeExtractor
from gptme_agent_events.classify import landing_kinds
from gptme_agent_events.extractors import landing_detail


@pytest.mark.parametrize(
    "command, expected",
    [
        ('grep -rn "gh pr create" docs/', []),
        ("echo 'gh pr create'", []),
        ("cat > t.py <<'PY'\ns = 'gh pr create'\nPY", []),
        ("gh pr create --title t --body 'supports --dry-run'", ["pr_open"]),
        ("gh pr create --fill", ["pr_open"]),
        ("gh pr create --fill --dry-run", []),
    ],
)
def test_pr_open_needs_a_real_gh_pr_create(command, expected):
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


def test_quiet_push_to_an_unconfigured_url_says_so(tmp_path):
    """Otherwise the follower takes it for a late report of someone else's push."""
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    url = "https://example.com/o/r.git"
    subprocess.run(["git", "-C", tmp_path, "remote", "add", "origin", url], check=True)

    def ref(command):
        return landing_detail("push", command, str(tmp_path), "").get("ref")

    assert ref("git push -q https://example.com/other.git main") == ""
    assert ref("git push -q -o ci.skip 'https://u:p@example.com/other.git' main") == ""
    # These may leave a reflog entry, so nothing is claimed about them.
    for command in (
        f"git push -q {url} main",
        "git push -q origin main",
        "git push -q",
        'git push -q "$URL" main',
    ):
        assert ref(command) is None, command

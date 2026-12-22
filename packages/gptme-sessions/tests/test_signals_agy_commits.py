"""Commits and PRs in agy runner logs must reach the shared deliverable shape."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.agy import agy_command_results
from gptme_sessions.signals import extract_from_path

PR_URL = "https://github.com/gptme/gptme-contrib/pull/3430"
COMMIT_LINE = "[perf/cache e19eae77a] perf(usage): cache config"


def _extract(tmp_path: Path, command: str, output: str, *, code: int | None = 0) -> dict:
    # Runner output uses CRLF and states the exit code in its header.
    header = f"Duration: 48s\nCommand exited with code {code}.\n\n" if code is not None else ""
    step = {
        "conversation_id": "c1",
        "step_index": 1,
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {
            "name": "run_command",
            "parameters": {"CommandLine": command},
            "output": f"{header}Command output:\n{output}\r\n",
        },
    }
    records = [
        {"type": "session_meta", "harness": "agy", "session_id": "s1", "model": "m"},
        # The runner can repeat a terminal update; it must count once.
        {"type": "stream_event", "event": {"event": "step_update", "step_update": step}},
        {"type": "stream_event", "event": {"event": "step_update", "step_update": step}},
    ]
    path = tmp_path / "agy.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    result = extract_from_path(path)
    assert result["format"] == "agy"
    return result


def test_commit_recorded_once_in_shared_shape(tmp_path: Path) -> None:
    result = _extract(
        tmp_path, "git add x && git commit -m 'perf(usage): cache config'", COMMIT_LINE
    )
    value = "perf(usage): cache config (e19eae77a)"
    assert result["git_commits"] == [value]
    assert result["deliverables"] == [value]
    (detail,) = result["deliverable_details"]
    assert (detail["value"], detail["kind"], detail["provenance_class"]) == (
        value,
        "commit",
        "session_committed",
    )


def test_commit_line_from_another_command_is_ignored(tmp_path: Path) -> None:
    result = _extract(tmp_path, "cat old-output.txt", COMMIT_LINE)
    assert result["git_commits"] == []
    assert result["deliverables"] == []


def test_created_pr_recorded(tmp_path: Path) -> None:
    result = _extract(tmp_path, "gh pr create --title x", f"Creating pull request\r\n{PR_URL}")
    assert result["prs_submitted"] == ["PR #3430"]
    assert result["deliverables"] == [PR_URL]
    (detail,) = result["deliverable_details"]
    assert (detail["kind"], detail["provenance_class"]) == ("pull_request", "session_committed")


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("gh pr create --title x", 1),
        ("gh pr create --title x", None),
        ("gh pr view 3430", 0),
        ("rg 'gh pr create' scripts/ ; gh pr list --json url -q '.[].url'", 0),
    ],
    ids=["failed", "unknown-exit", "not-a-create", "quoted-mention"],
)
def test_unproven_pr_not_recorded(tmp_path: Path, command: str, code: int | None) -> None:
    result = _extract(tmp_path, command, PR_URL, code=code)
    assert result["prs_submitted"] == []
    assert result["deliverables"] == []


@pytest.mark.parametrize(
    "command",
    [
        'grep -rn "git commit" notes/',
        "rg -A2 'git commit' old.log",
        'rg -A2 "git commit" old.log',
        "rg 'git-safe-commit' old.log",
    ],
    ids=["grep-double", "rg-single", "rg-double", "safe-commit"],
)
def test_quoted_commit_in_read_only_command_is_not_a_commit(tmp_path: Path, command: str) -> None:
    # Exit 0, no stated subject, no failure text: only the command-position
    # check keeps old "[branch sha] subject" lines out of the deliverables.
    result = _extract(tmp_path, command, COMMIT_LINE)
    assert result["git_commits"] == []
    assert result["deliverables"] == []


def test_repeated_terminal_update_yields_one_command(tmp_path: Path) -> None:
    _extract(tmp_path, "git commit -m 'fix: y'", "[main abc1234] fix: y")
    records = [json.loads(line) for line in (tmp_path / "agy.jsonl").read_text().splitlines()]
    assert len(agy_command_results(records)) == 1


def test_stale_commit_line_in_compound_command_is_ignored(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "cat notes/last-run.txt && git commit -m 'fix: y'",
        "[main abc1234] feat: x\r\nnothing to commit, working tree clean",
        code=1,
    )
    assert result["git_commits"] == []


@pytest.mark.parametrize(
    ("command", "output", "code"),
    [
        (
            "cat notes/last-run.txt && git commit -F /tmp/msg",
            "[main abc1234] feat: x\r\nnothing to commit",
            1,
        ),
        (
            "cat notes/last-run.txt; git commit --amend --no-edit; echo done",
            "[main abc1234] feat: x\r\nnothing to commit",
            0,
        ),
    ],
)
def test_stale_commit_line_without_stated_subject_is_ignored(
    tmp_path: Path, command: str, output: str, code: int
) -> None:
    assert _extract(tmp_path, command, output, code=code)["git_commits"] == []


def test_commit_without_stated_subject_recorded_on_success(tmp_path: Path) -> None:
    result = _extract(tmp_path, "git commit -F /tmp/msg", COMMIT_LINE)
    assert result["git_commits"] == ["perf(usage): cache config (e19eae77a)"]


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "fix: handle \\`foo\\` args"',
        'git add -A && git commit -m "fix: handle \\`foo\\` args" && git push',
    ],
    ids=["escaped-backticks", "quiet-setup-and-push"],
)
def test_shell_rewritten_subject_still_recorded(tmp_path: Path, command: str) -> None:
    result = _extract(tmp_path, command, "[main def5678] fix: handle `foo` args")
    assert result["git_commits"] == ["fix: handle `foo` args (def5678)"]


@pytest.mark.parametrize(
    "command",
    [
        "cat notes/last-run.txt && git commit -F /tmp/msg",
        "cat notes/last-run.txt; git commit -qm 'fix: y'",
        'MSG="fix: z"; git commit -m "$MSG"',
    ],
    ids=["stale-with-F", "stale-quiet-commit", "variable-subject"],
)
def test_compound_commit_with_unmatched_subject_is_not_guessed(
    tmp_path: Path, command: str
) -> None:
    result = _extract(tmp_path, command, "[main abc1234] feat: x")
    assert result["git_commits"] == []


def test_prs_listed_after_a_create_are_not_recorded(tmp_path: Path) -> None:
    result = _extract(
        tmp_path,
        "gh pr create --fill; gh pr list --json url -q '.[].url'",
        f"{PR_URL}\r\n{PR_URL[:-1]}1",
    )
    assert result["prs_submitted"] == []

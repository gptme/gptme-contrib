"""`sync` follows all tracked issues of a task together; `fetch` reads what a task waits for."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import fetch_github_issue_details as _GH_DETAILS, load_tasks

U = "https://github.com/o/r"
STATES = {"1": "CLOSED", "2": "OPEN", "3": "MERGED", "4": "CLOSED"}  # 9 can't be read


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks").mkdir()
    monkeypatch.chdir(tmp_path)

    def details(repo: str, number: str) -> dict[str, str] | None:
        state = STATES.get(number)
        return {"state": state, "updatedAt": "2026-12-12T10:30:00Z"} if state else None

    monkeypatch.setattr("gptodo.utils.fetch_github_issue_details", details)
    monkeypatch.setattr("gptodo.cli.fetch_github_issue_details", details)
    return tmp_path


def _task(repo: Path, state: str, field: str) -> None:
    (repo / "tasks/t.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-12-01\n{field}\n---\n# T\n"
    )


def _state(repo: Path) -> str | None:
    return load_tasks(repo / "tasks")[0].state


def _sync(*args: str) -> dict:
    result = CliRunner().invoke(cli, ["sync", "--json", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    ("refs", "before", "after"),
    [
        (["issues/1", "issues/2"], "active", "active"),
        (["issues/2", "issues/1"], "active", "active"),
        (["issues/1", "issues/2"], "done", "todo"),
        (["issues/1", "issues/4"], "active", "done"),
        (["pull/3"], "active", "done"),
        (["pull/3", "issues/2"], "active", "active"),
        (["pull/3"], "cancelled", "cancelled"),
        (["issues/1", "issues/9"], "active", "active"),
        (["issues/1", "issues/9"], "done", "done"),
        (["issues/2"], "ready_for_review", "ready_for_review"),
    ],
)
def test_update_decides_once_and_a_second_run_changes_nothing(
    repo: Path, refs: list[str], before: str, after: str
) -> None:
    _task(repo, before, f"tracking: [{', '.join(f'{U}/{r}' for r in refs)}]")
    first = _sync("--update")
    assert _state(repo) == after
    assert first["updated"] == (before != after)
    known = [row for row in first["synced_tasks"] if not row.get("error")]
    assert all(row["in_sync"] or row["new_state"] == after for row in known)

    second = _sync("--update")
    assert _state(repo) == after
    assert second["updated"] == 0
    assert all(row["in_sync"] for row in second["synced_tasks"] if not row.get("error"))


def test_a_merged_pull_request_from_the_cache_closes_the_task(repo: Path) -> None:
    _task(repo, "active", f"tracking: {U}/pull/3")
    assert CliRunner().invoke(cli, ["fetch"]).exit_code == 0
    assert _sync("--update", "--use-cache")["updated"] == 1
    assert _state(repo) == "done"


@pytest.mark.parametrize("field", ["requires", "depends"])
@pytest.mark.parametrize(("number", "ready"), [("2", False), ("1", True)])
def test_fetch_reads_the_issues_a_task_waits_for(
    repo: Path, field: str, number: str, ready: bool
) -> None:
    _task(repo, "todo", f"{field}: [{U}/issues/{number}]")
    fetched = CliRunner().invoke(cli, ["fetch"])
    assert "No external URLs" not in fetched.output
    result = CliRunner().invoke(cli, ["ready", "--use-cache", "--json"])
    assert ('"id": "t"' in result.stdout) is ready


@pytest.mark.parametrize("before", ["active", "done"])
@pytest.mark.parametrize(
    "refs", [["issues/1", "issues/9"], ["issues/9", "issues/1"], ["issues/1", "bad-ref"]]
)
@pytest.mark.parametrize("use_cache", [False, True])
def test_unreadable_tracking_is_not_reported_in_sync(
    repo: Path, before: str, refs: list[str], use_cache: bool
) -> None:
    tracking = [f"{U}/{ref}" if ref != "bad-ref" else ref for ref in refs]
    _task(repo, before, f"tracking: [{', '.join(tracking)}]")
    if use_cache:
        fetched = CliRunner().invoke(cli, ["fetch"])
        assert fetched.exit_code == 0, fetched.output
    result = _sync("--update", *(["--use-cache"] if use_cache else []))
    assert _state(repo) == before  # An unreadable issue is not evidence to close or reopen.
    assert result["updated"] == 0
    assert result["in_sync"] == 0
    assert all(row.get("error") for row in result["synced_tasks"])


@pytest.mark.parametrize(
    "raw_state", ["MERGED", "merged", "CLOSED", "closed", "OPEN", "open", "unexpected"]
)
@pytest.mark.parametrize("use_cache", [False, True])
def test_sync_uses_gh_payload_through_fetch_and_cache(
    repo: Path, monkeypatch: pytest.MonkeyPatch, raw_state: str, use_cache: bool
) -> None:
    import subprocess

    from gptodo import utils

    # Exercise the actual gh decoder and cache writer, not the fixture's details stub.
    monkeypatch.setattr("gptodo.utils.fetch_github_issue_details", _GH_DETAILS)
    monkeypatch.setattr("gptodo.cli.fetch_github_issue_details", _GH_DETAILS)
    calls: list[list[str]] = []

    def gh(args: list[str], **kwargs) -> subprocess.CompletedProcess:
        calls.append(args)
        assert args in [
            ["gh", kind, "view", "3", "--repo", "o/r", "--json", "state,updatedAt"]
            for kind in ("issue", "pr")
        ]
        if args[1] == "issue":
            return subprocess.CompletedProcess(args, 1, "", "not an issue")
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"state": raw_state, "updatedAt": "2026-12-12T10:30:00Z"})
        )

    monkeypatch.setattr(utils.subprocess, "run", gh)
    _task(repo, "active", f"tracking: {U}/pull/3")
    if use_cache:
        fetched = CliRunner().invoke(cli, ["fetch"])
        assert fetched.exit_code == 0, fetched.output
        cache = utils.load_cache(utils.get_cache_path(repo))
        assert cache[f"{U}/pull/3"]["state"] == raw_state
        calls.clear()
    result = _sync("--update", *(["--use-cache"] if use_cache else []))
    closed = raw_state.upper() in ("CLOSED", "MERGED")
    assert _state(repo) == ("done" if closed else "active")
    assert result["updated"] == int(closed)
    if raw_state == "unexpected":
        assert result["in_sync"] == 0
        assert result["synced_tasks"][0].get("error")
    attempts = [
        ["gh", kind, "view", "3", "--repo", "o/r", "--json", "state,updatedAt"]
        for kind in ("issue", "pr")
    ]
    assert calls == ([] if use_cache else attempts * (1 if raw_state == "unexpected" else 2))


@pytest.mark.parametrize("raw_state", ["completed", "canceled", "done", "started", "backlog"])
@pytest.mark.parametrize("use_cache", [False, True])
def test_linear_sync_agrees_with_fetch_cache(
    repo: Path, monkeypatch: pytest.MonkeyPatch, raw_state: str, use_cache: bool
) -> None:
    from gptodo import utils

    calls: list[str] = []

    def linear(identifier: str) -> str:
        calls.append(identifier)
        assert identifier == "ABC-123"
        return raw_state

    monkeypatch.setattr("gptodo.cli.fetch_linear_issue_state", linear)
    monkeypatch.setattr("gptodo.utils.fetch_linear_issue_state", linear)
    url = "https://linear.app/team/issue/ABC-123"
    _task(repo, "active", f"tracking: {url}")
    closed = raw_state in ("completed", "canceled", "done")
    if use_cache:
        fetched = CliRunner().invoke(cli, ["fetch"])
        assert fetched.exit_code == 0, fetched.output
        cache = utils.load_cache(utils.get_cache_path(repo))
        assert cache[url]["state"] == ("CLOSED" if closed else "OPEN")
        calls.clear()
    result = _sync("--update", *(["--use-cache"] if use_cache else []))
    assert _state(repo) == ("done" if closed else "active")
    assert result["updated"] == int(closed)
    assert result["synced_tasks"][0]["issue_state"] == ("CLOSED" if closed else "OPEN")
    assert calls == ([] if use_cache else ["ABC-123"])

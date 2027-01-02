"""Each guard with a made-up regression, and the rules behind the numbers."""

from __future__ import annotations

import json
import random
import sqlite3
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from gptme_ci_ledger import cli, collect, github, measure
from gptme_ci_ledger.config import DEFAULT_LIMITS, GUARDS, Config, Repo, load
from gptme_ci_ledger.store import connect

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
REPO = Repo(
    "o/r",
    budget=100,
    partial_on_pr=("test.yml",),
    junit_artifacts=("junit-*",),
    guards=GUARDS,
)


@pytest.fixture
def db() -> sqlite3.Connection:
    return connect(":memory:")


@pytest.fixture(autouse=True)
def no_network(monkeypatch) -> None:
    """A test that forgot to stand in for GitHub fails instead of asking it."""

    def gh(*args: str) -> bytes:
        raise AssertionError(f"gh api {args[0]} was called")

    monkeypatch.setattr(github, "_gh", gh)


def files(
    monkeypatch, tree: dict[tuple[str, str], str], seconds: float = 0
) -> list[tuple[str, str]]:
    """Stand in for the files at each commit; returns the reads in order."""
    reads: list[tuple[str, str]] = []

    def file_text(repo: str, path: str, commit: str) -> str | None:
        reads.append((path, commit))
        time.sleep(seconds)
        return tree.get((path, commit))

    monkeypatch.setattr(github, "file_text", file_text)
    return reads


def ago(**delta: float) -> str:
    return github.iso(NOW - timedelta(**delta))


def add_pr(db: sqlite3.Connection, number: int, merged: str | None = None) -> None:
    db.execute(
        "INSERT INTO prs VALUES ('o/r', ?, 'o/r', ?, ?, ?, '[]')",
        (number, f"b{number}", ago(days=13), merged),
    )


def add_run(db: sqlite3.Connection, id: int, created: str, **values: Any) -> None:
    row: dict[str, Any] = {
        "repo": "o/r",
        "id": id,
        "workflow": "test.yml",
        "stage": "queue",
        "event": "merge_group",
        "pr": None,
        "head_sha": f"sha{id}",
        "tree": f"tree{id}",
        "status": "completed",
        "conclusion": "success",
        "attempt": 1,
        "created": created,
        "completed": created,
        "minutes": 10.0,
        "tests_read": 0,
        **values,
    }
    marks = ", ".join(f":{name}" for name in row)
    db.execute(f"INSERT INTO runs ({', '.join(row)}) VALUES ({marks})", row)


def add_failure(
    db: sqlite3.Connection, run: int, test: str, attempt: int = 1, left_out: Any = None
) -> None:
    db.execute(
        "INSERT INTO failures VALUES ('o/r', ?, ?, ?, ?)",
        (run, attempt, test, left_out),
    )


def guards(db: sqlite3.Connection) -> dict[str, Any]:
    result = measure.report(db, Config((REPO,), DEFAULT_LIMITS), NOW)
    found: dict[str, Any] = result["repos"]["o/r"]["guards"]
    return found


def broken(db: sqlite3.Connection) -> set[str]:
    return {name for name, guard in guards(db).items() if guard["broken"]}


# --- the guards ---------------------------------------------------------------


@pytest.mark.parametrize(("minutes", "expected"), [(124, set()), (126, {"cost"})])
def test_cost_over_budget(db, minutes, expected) -> None:
    add_pr(db, 1, merged=ago(days=1))
    add_run(db, 1, ago(days=2), minutes=minutes)
    assert broken(db) == expected


def test_cost_uses_the_budget_file_and_only_seven_days(db) -> None:
    add_pr(db, 1, merged=ago(days=1))
    add_run(db, 1, ago(days=2), minutes=126)
    add_run(db, 2, ago(days=9), minutes=5000)
    db.execute("INSERT INTO budgets VALUES ('o/r', 110)")
    assert broken(db) == set()


def test_no_merges_gives_no_cost_instead_of_an_alert(db) -> None:
    add_run(db, 1, ago(days=2), minutes=500)
    assert "cost" not in guards(db)


def test_repeat_of_a_passed_tree(db) -> None:
    add_run(db, 1, ago(hours=5), tree="t", minutes=95)
    add_run(db, 2, ago(hours=4), tree="t", stage="master", minutes=5)
    assert broken(db) == {"repeats"}


@pytest.mark.parametrize(
    "first",
    [
        {"conclusion": "failure"},
        {"workflow": "lint.yml"},
        {"stage": "pr"},  # test.yml runs only some of the tests there
        {"stage": "draft", "workflow": "all.yml"},  # long jobs may be skipped there
        {"completed": ago(hours=3)},  # not done yet when the second one started
    ],
)
def test_not_a_repeat(db, first) -> None:
    add_run(db, 1, ago(hours=5), **{"tree": "t", **first})
    workflow = "all.yml" if first.get("stage") == "draft" else "test.yml"
    add_run(db, 2, ago(hours=4), tree="t", workflow=workflow)
    assert broken(db) == set()


def test_false_alarm_three_times(db) -> None:
    for i in range(3):
        assert broken(db) == set() if i else True
        # Failed, then passed on the second attempt.
        add_run(db, i, ago(days=i + 1), attempt=2)
        add_failure(db, i, "tests/test_a.py::flaky")
    assert broken(db) == {"false_alarms"}


def test_parameters_of_one_test_count_together(db) -> None:
    for i in range(3):
        add_run(db, i, ago(days=i + 1), attempt=2)
        add_failure(db, i, f"tests/test_a.py::flaky[{i}]")
        add_failure(db, i, f"tests/test_a.py::flaky[{i}-b]")
    config = Config((REPO,), DEFAULT_LIMITS)
    alarms = measure.report(db, config, NOW)["repos"]["o/r"]["false_alarms"]
    assert alarms["tests"] == {"tests/test_a.py::flaky": 3}


def test_false_alarm_seen_in_a_new_run_of_the_same_tree(db) -> None:
    for i in range(3):
        add_run(db, i, ago(days=i + 1), conclusion="failure", tree=f"t{i}")
        add_run(db, 10 + i, ago(days=i + 0.9), conclusion="success", tree=f"t{i}")
        add_failure(db, i, "tests/test_a.py::flaky")
    assert "false_alarms" in broken(db)


def test_a_real_failure_is_no_false_alarm(db) -> None:
    for i in range(5):
        add_run(db, i, ago(days=i + 1), conclusion="failure", attempt=2)
        add_failure(db, i, "tests/test_a.py::real", attempt=1)
        add_failure(db, i, "tests/test_a.py::real", attempt=2)
        # Green on a pull request says nothing: its base may have changed.
        add_run(db, 10 + i, ago(days=i), stage="pr", tree=f"tree{i}", minutes=0)
    assert guards(db)["false_alarms"]["ratio"] < 1


def test_missed_faults(db) -> None:
    for pr in (1, 2):
        add_run(db, pr, ago(days=pr), conclusion="failure", pr=pr)
    add_failure(db, 1, "tests/test_a.py::x", left_out=1)
    add_failure(db, 2, "tests/test_a.py::x", left_out=0)
    assert "missed_faults" not in broken(db)  # one is within 1 in 100
    add_run(db, 3, ago(days=3), conclusion="failure", pr=3)
    add_failure(db, 3, "tests/test_b.py::y", left_out=1)
    assert "missed_faults" in broken(db)
    # The same test passing unchanged is a false alarm, not a missed fault.
    add_run(db, 4, ago(days=2), tree="tree3", pr=3)
    assert "missed_faults" not in broken(db)


@pytest.mark.parametrize("first", [1, collect.NOT_THERE_YET])
def test_a_pr_behind_a_broken_one_is_neither_missed_nor_unknown(db, first) -> None:
    # PR 1 brings the broken test; PR 2, queued behind it, never had the test.
    add_run(db, 1, ago(days=2), conclusion="failure", pr=1)
    add_run(db, 2, ago(days=1), conclusion="failure", pr=2)
    add_failure(db, 1, "tests/test_a.py::x", left_out=first)
    add_failure(db, 2, "tests/test_a.py::x", left_out=collect.NOT_THERE_YET)
    measured = measure.missed_faults(db, REPO, set(), 100, ago(days=7))
    assert measured is not None
    assert (measured["prs"], measured["unknown"]) == (
        ({1: ["tests/test_a.py::x"]}, 0) if first == 1 else ({}, 1)
    )


def test_one_fault_in_the_queue_is_missed_once(db) -> None:
    for pr in (1, 2, 3):
        add_run(db, pr, ago(days=4 - pr), conclusion="failure", pr=pr)
        add_failure(db, pr, "tests/test_a.py::x", left_out=1)
    numbers = measure.missed_faults(db, REPO, set(), 0, ago(days=14))
    assert numbers is not None
    assert numbers["prs"] == {1: ["tests/test_a.py::x"]}


def full_runs(db: sqlite3.Connection, seconds: Sequence[float]) -> None:
    for i, value in enumerate(seconds):
        add_run(db, i, ago(hours=len(seconds) - i), pr=i, tests_read=1, minutes=1)
        times = {f"tests.test_{name}::y": 30.0 for name in "bcd"}
        times["tests.test_a::x"] = value
        collect.store_test_times(db, "o/r", i, times)


def test_slower_tests_names_the_pr_that_did_it(db) -> None:
    full_runs(db, [10] * 8 + [95] * 5)
    assert broken(db) == {"slower_tests"}
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert list(slower["prs"]) == [8]
    assert slower["prs"][8] == {
        "seconds": 85.0,
        "modules": {"tests.test_a": 85.0},
        "tests": ["tests.test_a::x"],
    }


@pytest.mark.parametrize(
    "seconds",
    [
        [10] * 8 + [95] + [10] * 4,  # once: noise
        [10] * 8 + [95] * 2,  # not confirmed yet
        [10] * 4 + [95] * 5,  # no usual time yet
    ],
)
def test_not_slower(db, seconds) -> None:
    full_runs(db, seconds)
    assert broken(db) == set()


def test_a_slow_machine_is_not_a_slower_test(db) -> None:
    for i in range(12):
        add_run(db, i, ago(hours=12 - i), pr=i, tests_read=1, minutes=1)
        times = {f"tests.test_{m}::x": 100.0 * (2 if i >= 8 else 1) for m in "abc"}
        collect.store_test_times(db, "o/r", i, times)
    assert broken(db) == set()


def test_a_new_module_counts_in_full(db) -> None:
    full_runs(db, [10] * 12)
    for i in range(8, 12):
        collect.store_test_times(db, "o/r", i, {"tests.test_new::z": 70})
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert slower["prs"][8]["modules"] == {"tests.test_new": 70.0}


def test_note_is_posted_once(db, monkeypatch, capsys) -> None:
    full_runs(db, [10] * 8 + [95] * 5)
    calls = []

    def run(command, **_):
        calls.append(command)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(cli.subprocess, "run", run)
    config = Config((REPO,), DEFAULT_LIMITS)
    cli.note_prs(db, config, NOW, post=False)
    assert not calls
    for _ in range(2):
        assert cli.note_prs(db, config, NOW, post=True) == 0
    assert len(calls) == 1
    assert calls[0][:6] == ["gh", "pr", "comment", "8", "--repo", "o/r"]
    assert "about 85 seconds" in calls[0][-1]


def test_a_guard_that_is_off_is_still_measured(db) -> None:
    add_pr(db, 1, merged=ago(days=1))
    add_run(db, 1, ago(days=2), minutes=500)
    quiet = Config((Repo("o/r", budget=100),), DEFAULT_LIMITS)
    guard = measure.report(db, quiet, NOW)["repos"]["o/r"]["guards"]["cost"]
    assert guard["broken"] and not guard["enabled"]


# --- estimates and sampling ---------------------------------------------------


def test_unread_runs_get_the_mean_of_their_kind(db) -> None:
    add_run(db, 1, ago(days=1), minutes=10)
    add_run(db, 2, ago(days=1), minutes=30)
    add_run(db, 3, ago(days=1), minutes=None)
    add_run(db, 4, ago(days=1), minutes=2, conclusion="cancelled")
    add_run(db, 5, ago(days=1), minutes=None, conclusion="cancelled")
    add_run(db, 6, ago(days=1), minutes=None, conclusion="skipped")
    runs = measure.run_minutes(db, "o/r", ago(days=7), ago(days=0))
    assert {run["id"]: run["minutes"] for run in runs} == {
        1: 10,
        2: 30,
        3: 20,
        4: 2,
        5: 2,
    }


def test_the_sample_reads_new_runs_of_a_well_known_kind(db) -> None:
    for i in range(100):
        add_run(db, i, ago(days=5), minutes=20 if i < 80 else None)
        add_run(db, 1000 + i, ago(days=1), minutes=None)
    picked = collect.pick_sample(db, "o/r", ago(days=7), 20, random.Random(1))
    assert sum(run >= 1000 for run in picked) == 20


def test_publishing_on_master_is_not_a_repeat(db) -> None:
    add_run(db, 1, ago(days=2), stage="pr", tree="t", workflow="infra.yml")
    add_run(db, 2, ago(days=1), stage="master", tree="t", workflow="infra.yml")
    week = measure.run_minutes(db, "o/r", ago(days=7), ago(days=0))
    assert measure.repeats(REPO, week)["value"] == 0.5
    publishes = Repo("o/r", publish_on_master=("infra.yml",))
    assert measure.repeats(publishes, week)["value"] == 0


def test_the_sample_goes_where_the_minutes_are(db) -> None:
    for i in range(100):
        add_run(db, i, ago(days=1), minutes=50 if i < 2 else None)
        add_run(db, 1000 + i, ago(days=1), stage="pr", minutes=1 if i < 2 else None)
    picked = collect.pick_sample(db, "o/r", ago(days=7), 20, random.Random(1))
    assert len(set(picked)) == 20
    assert sum(run < 1000 for run in picked) > 15


def test_only_time_on_a_runner_counts() -> None:
    job = {
        "name": "test",
        "run_attempt": 1,
        "runner_name": "r",
        "labels": ["ubuntu-latest"],
        "created_at": "2026-03-01T10:00:00Z",
        "started_at": "2026-03-01T10:00:00Z",
        "completed_at": "2026-03-01T10:06:00Z",
    }
    waited = {**job, "runner_name": ""}
    skipped = {**job, "completed_at": "2026-03-01T09:59:59Z"}
    assert collect.runner_minutes([job, waited, skipped]) == 6


def test_a_partial_rerun_counts_the_jobs_it_did_not_repeat_once() -> None:
    """GitHub lists them again under the new attempt: new id, same runner and times."""

    def ran(name: str, attempt: int, start: str, end: str, runner: str) -> dict:
        return {
            "name": name,
            "run_attempt": attempt,
            "runner_name": runner,
            "labels": ["ubuntu-latest"],
            "created_at": "2026-03-01T10:00:00Z",
            "started_at": f"2026-03-01T{start}:00Z",
            "completed_at": f"2026-03-01T{end}:00Z",
        }

    jobs = [
        ran("test (1/2)", 1, "10:00", "10:30", "runner 1"),
        ran("test (2/2)", 1, "10:00", "10:20", "runner 2"),
        ran("test (1/2)", 2, "10:00", "10:30", "runner 1"),  # not run again
        ran("test (2/2)", 2, "11:00", "11:05", "runner 3"),
        ran("test (1/2)", 3, "12:00", "12:30", "runner 4"),  # everything again
        ran("test (2/2)", 3, "12:00", "12:05", "runner 5"),
    ]
    assert collect.runner_minutes(jobs) == 30 + 20 + 5 + 30 + 5
    assert collect.runner_minutes(jobs[::-1]) == 30 + 20 + 5 + 30 + 5


# --- reading GitHub -------------------------------------------------------------


def pr_node(number: int, events: list[tuple[str, str]], draft: bool = False) -> dict:
    return {
        "number": number,
        "isDraft": draft,
        "createdAt": "2026-03-01T00:00:00Z",
        "mergedAt": None,
        "headRefName": "fix",
        "headRepository": {"nameWithOwner": "fork/r"},
        "timelineItems": {
            "nodes": [{"__typename": kind, "createdAt": at} for kind, at in events]
        },
    }


def api_run(**values: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "path": ".github/workflows/test.yml",
        "event": "pull_request",
        "head_branch": "fix",
        "head_sha": "s",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "created_at": "2026-03-01T01:00:00Z",
        "updated_at": "2026-03-01T01:10:00Z",
        "tree": "t",
        "head_repo": "fork/r",
        **values,
    }


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        ({}, ("draft", 7)),
        ({"created_at": "2026-03-01T03:00:00Z"}, ("pr", 7)),
        ({"head_repo": "other/r"}, ("pr", None)),
        (
            {
                "event": "merge_group",
                "head_branch": "gh-readonly-queue/master/pr-9-abc1",
            },
            ("queue", 9),
        ),
        ({"event": "push", "head_branch": "master"}, ("master", None)),
        ({"event": "push", "path": ".github/workflows/deploy-x.yml"}, ("deploy", None)),
        ({"event": "schedule"}, ("nightly", None)),
        ({"event": "issue_comment"}, ("other", None)),
    ],
)
def test_stage_and_pull_request(db, run, expected) -> None:
    ready = [("ReadyForReviewEvent", "2026-03-01T02:00:00Z")]
    collect.store_prs(db, "o/r", [pr_node(7, ready)])
    collect.store_runs(db, "o/r", [api_run(**run)])
    row = db.execute("SELECT stage, pr FROM runs").fetchone()
    assert tuple(row) == expected


def test_a_new_attempt_is_read_again(db) -> None:
    collect.store_runs(db, "o/r", [api_run()])
    db.execute("UPDATE runs SET minutes = 5")
    collect.store_runs(db, "o/r", [api_run()])
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] == 5
    collect.store_runs(db, "o/r", [api_run(run_attempt=2)])
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] is None


def test_a_long_range_is_halved(monkeypatch) -> None:
    asked = []

    def gh(url: str, *_: str) -> bytes:
        start, end = url.split("created=")[1].split("&")[0].split("..")
        asked.append((start, end))
        long = github.parse_time(end) - github.parse_time(start) > timedelta(hours=6)
        return json.dumps(
            {"total": 1500 if long else 1, "runs": [{"id": len(asked)}]}
        ).encode()

    monkeypatch.setattr(github, "_gh", gh)
    found = list(github.runs("o/r", NOW - timedelta(hours=12), NOW))
    assert [run["id"] for run in found] == [2, 3]


def test_it_leaves_quota_for_others(db, monkeypatch) -> None:
    monkeypatch.setattr(github, "calls_left", lambda _: collect.CALLS_RESERVED - 1)
    with pytest.raises(github.QuotaError, match="not started"):
        collect.collect(db, REPO, NOW, timedelta(hours=1), 10)


def test_the_quota_is_the_one_that_runs_and_jobs_are_counted_on(monkeypatch) -> None:
    def gh(path: str, *args: str) -> bytes:
        # The other counter, which these reads never touch, is nearly full.
        if path == "rate_limit":
            return b"4900"
        assert (path, args) == ("repos/o/r", ("-i",))
        return b'HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 12\r\n\r\n{"id": 1}'

    monkeypatch.setattr(github, "_gh", gh)
    assert github.calls_left("o/r") == 12


def test_an_answer_without_a_quota_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(github, "_gh", lambda *_: b"HTTP/2.0 200 OK\r\n\r\n{}")
    with pytest.raises(github.ApiError, match="no rate limit"):
        github.calls_left("o/r")


def test_another_pass_can_write_while_the_runs_are_listed(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "ci.sqlite"
    db = connect(path)
    other = sqlite3.connect(path, timeout=0)
    node: dict[str, Any] = {
        "number": 1,
        "headRepository": None,
        "headRefName": "b",
        "createdAt": ago(days=1),
        "mergedAt": None,
        "isDraft": False,
        "timelineItems": {"nodes": []},
    }
    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "pull_requests", lambda *_: [node])
    monkeypatch.setattr(github, "default_branch", lambda *_: "master")
    monkeypatch.setattr(github, "budget", lambda *_: None)

    def listing(items: Any, read: Any) -> list[Any]:
        # Raises "database is locked" while the pull requests are uncommitted.
        other.execute("INSERT INTO notes SELECT 'o/r', count(*) FROM notes")
        other.commit()
        return [(item, []) for item in items]

    monkeypatch.setattr(collect, "_each", listing)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=1), 0)
    assert other.execute("SELECT count(*) FROM notes").fetchone()[0] > 0


@pytest.mark.parametrize(
    ("before", "hours", "expected"),
    [
        (ago(hours=30), 12, ago(hours=30)),
        (ago(hours=30), 48, ago(hours=0)),
        # A long backfill ends after a pass that began later.
        (ago(hours=-3), 48, ago(hours=-3)),
    ],
)
def test_collected_at_stops_at_a_gap_until_it_is_closed(
    db, monkeypatch, before, hours, expected
) -> None:
    db.execute("INSERT INTO collected VALUES ('o/r', ?)", (before,))
    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(github, "default_branch", lambda *_: "master")
    monkeypatch.setattr(github, "budget", lambda *_: None)
    monkeypatch.setattr(github, "runs", lambda *_: [])
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=hours), 0)
    assert db.execute("SELECT at FROM collected").fetchone()[0] == expected


def test_a_gap_in_the_list_of_runs_is_an_error(db, monkeypatch) -> None:
    def runs(repo: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if start == NOW - timedelta(days=1):
            raise github.ApiError("server error")
        return [api_run()]

    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(github, "default_branch", lambda *_: "master")
    monkeypatch.setattr(github, "runs", runs)
    with pytest.raises(github.ApiError, match="1 of 2 days"):
        collect.collect(db, REPO, NOW, timedelta(days=2), 10)
    # What was listed is kept for the next pass, but it is no complete pass.
    assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    gap = github.iso(NOW - timedelta(days=1))
    assert db.execute("SELECT at FROM collected").fetchone()[0] == gap
    # Nor does a later short pass hide the gap, also when it was the first pass ever.
    monkeypatch.setattr(github, "runs", lambda *_: [])
    monkeypatch.setattr(github, "budget", lambda *_: None)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=12), 0)
    assert db.execute("SELECT at FROM collected").fetchone()[0] == gap


def test_a_failed_backfill_records_gap_after_an_overlapping_short_pass(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "overlapping.sqlite"
    db = connect(path)

    def runs(repo: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if start == NOW - timedelta(days=1):
            # A short pass completes while the older backfill is listing runs.
            with connect(path) as other:
                collect.collect(other, Repo("o/r"), NOW, timedelta(hours=12), 0)
            raise github.ApiError("server error")
        return []

    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(github, "default_branch", lambda *_: "master")
    monkeypatch.setattr(github, "runs", runs)
    monkeypatch.setattr(github, "budget", lambda *_: None)
    with pytest.raises(github.ApiError, match="1 of 2 days"):
        collect.collect(db, Repo("o/r"), NOW, timedelta(days=2), 0)
    gap = ago(days=1)
    assert db.execute("SELECT at FROM collected").fetchone()[0] == gap
    monkeypatch.setattr(github, "runs", lambda *_: [])
    monkeypatch.setattr(github, "budget", lambda *_: None)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=12), 0)
    assert db.execute("SELECT at FROM collected").fetchone()[0] == gap
    db.close()


def test_reading_stops_when_the_quota_is_used_up(monkeypatch) -> None:
    monkeypatch.setattr(collect, "THREADS", 1)
    asked = []

    def read(item: int) -> int:
        asked.append(item)
        if item == 2:
            raise github.QuotaError("rate limit")
        return item * 10

    assert collect._each(range(5), read) == [(0, 0), (1, 10)]
    assert asked == [0, 1, 2]


def test_failed_tests_of_three_runners() -> None:
    log = (
        "2026-03-01T10:00:00.1Z FAILED tests/test_a.py::T::test_x[a b] - assert 1\n"
        "2026-03-01T10:00:00.1Z \x1b[31mFAILED\x1b[0m tests/test_b.py::test_y\n"
        "2026-03-01T10:00:00.1Z [gw2] [ 9%] FAILED tests/test_c.py::test_z[a-b] \n"
        "2026-03-01T10:00:00.1Z  FAIL  src/a.test.ts > group > works\n"
        "2026-03-01T10:00:00.1Z   1) [chromium] › e2e/a.spec.ts:12:3 › opens ─────\n"
        "2026-03-01T10:00:00.1Z the build FAILED badly\n"
    )
    assert github.failed_tests(log) == {
        "tests/test_a.py::T::test_x[a b]",
        "tests/test_b.py::test_y",
        "tests/test_c.py::test_z[a-b]",
        "src/a.test.ts > group > works",
        "[chromium] › e2e/a.spec.ts › opens",
    }


def test_junit_names_match_the_names_in_the_log() -> None:
    xml = (
        b'<testsuites><testsuite><testcase classname="tests.sub.test_a.TestT" '
        b'name="test_x" time="1.5"/></testsuite></testsuites>'
    )
    times = github.junit_times(xml)
    assert times == {"tests.sub.test_a::TestT::test_x": 1.5}
    assert collect.module_of(next(iter(times))) == collect.module_of(
        "tests/sub/test_a.py::TestT::test_x"
    )


def test_failures_the_guards_need_are_always_read(db, monkeypatch) -> None:
    add_run(db, 1, ago(hours=5), stage="nightly", conclusion="failure", minutes=None)
    add_run(
        db, 2, ago(hours=5), stage="pr", conclusion="success", minutes=None, attempt=2
    )
    add_run(db, 3, ago(hours=5), stage="pr", conclusion="failure", minutes=None)

    def jobs(repo: str, run_id: int) -> list[dict[str, Any]]:
        job = {
            "id": run_id * 10,
            "name": "test",
            "conclusion": "failure",
            "runner_name": "r",
            "labels": ["ubuntu-latest"],
            "created_at": "2026-03-01T10:00:00Z",
            "run_attempt": 1,
            "started_at": "2026-03-01T10:00:00Z",
            "completed_at": "2026-03-01T10:06:00Z",
        }
        return [job]

    monkeypatch.setattr(github, "jobs", jobs)
    monkeypatch.setattr(github, "job_failures", lambda repo, job: {f"test-{job}"})
    collect._read_jobs(db, REPO, ago(days=7), 10)
    rows = db.execute("SELECT run, test FROM failures ORDER BY run").fetchall()
    assert [tuple(row) for row in rows] == [(1, "test-10"), (2, "test-20")]
    minutes = db.execute("SELECT minutes FROM runs").fetchall()
    assert [row[0] for row in minutes] == [6, 6, 6]


@pytest.mark.parametrize(
    ("junit", "expected"),
    [
        ({"tests.test_b::y": 1.0}, 1),
        # The module ran, but another test in it: this one was left out.
        ({"tests.test_a::y": 1.0}, 1),
        ({"tests.test_a::x": 1.0}, 0),
        # Another parameter ran; this one was left out.
        ({"tests.test_a::x[1-2]": 1.0}, 1),
        ({}, None),
    ],
)
def test_left_out_reads_the_pull_requests_own_run(
    db, monkeypatch, junit, expected
) -> None:
    add_run(db, 1, ago(hours=5), stage="pr", pr=4)
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    add_failure(db, 2, "tests/test_a.py::x")
    monkeypatch.setattr(github, "run_test_times", lambda repo, run, patterns: junit)
    files(monkeypatch, {("tests/test_a.py", "sha1"): "def x():\n    pass\n"})
    collect._read_left_out(db, REPO, ago(days=1))
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] == expected


def test_other_test_runners_stay_unknown(db, monkeypatch) -> None:
    add_run(db, 1, ago(hours=5), stage="pr", pr=4)
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    add_failure(db, 2, "src/a.test.ts > group > works")
    add_failure(db, 2, "tests/test_a.py::x")
    monkeypatch.setattr(github, "run_test_times", lambda *_: {"tests.test_a::x": 1.0})
    collect._read_left_out(db, REPO, ago(days=1))
    rows = db.execute("SELECT left_out FROM failures ORDER BY test").fetchall()
    assert [row[0] for row in rows] == [None, 0]


def _newer_test(db, monkeypatch, event: str = "pull_request") -> None:
    # Master was at m1 when the PR's green run tested sha1; m2 came later.
    add_run(db, 10, ago(hours=6), stage="master", event="push", head_sha="m1")
    add_run(db, 1, ago(hours=5), stage="pr", pr=4, event=event)
    add_run(db, 11, ago(hours=4.5), stage="master", event="push", head_sha="m2")
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    add_failure(db, 2, "tests/test_jobs.py::test_new")
    monkeypatch.setattr(github, "run_test_times", lambda *_: {"tests.test_jobs::x": 1})


NEW = collect.NOT_THERE_YET


@pytest.mark.parametrize(
    ("event", "tree", "expected"),
    [
        # gptme/gptme#7754: the test reached master after the green run started.
        ("pull_request", {("tests/test_jobs.py", "m2"): "def test_new(): ..."}, NEW),
        # The test file itself is new since then.
        ("pull_request", {("tests/test_jobs.py", "sha1"): "def x(): ..."}, NEW),
        # The branch has it: the selection left it out.
        ("pull_request", {("tests/test_jobs.py", "sha1"): "def test_new(): ..."}, 1),
        ("push", {("tests/test_jobs.py", "sha1"): "async def test_new(x): ..."}, 1),
        # Master had it when the run started, and GitHub tested the merge with it.
        ("pull_request", {("tests/test_jobs.py", "m1"): "def test_new(): ..."}, 1),
        # A push run tested the branch alone: master's test wasn't in it.
        ("push", {("tests/test_jobs.py", "m1"): "def test_new(): ..."}, NEW),
        # Named in a comment or a longer name only.
        (
            "pull_request",
            {("tests/test_jobs.py", "m1"): "# test_new\ndef test_newer(): ..."},
            NEW,
        ),
    ],
)
def test_a_test_newer_than_the_green_run_is_no_missed_fault(
    db, monkeypatch, event, tree, expected
) -> None:
    _newer_test(db, monkeypatch, event)
    reads = files(monkeypatch, tree)
    collect._read_left_out(db, REPO, ago(days=1))
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] == expected
    assert reads[0] == ("tests/test_jobs.py", "sha1")
    assert ("tests/test_jobs.py", "m2") not in reads
    # Master is read only when the branch lacks the test and GitHub merged it in.
    branch_has_it = "def test_new(" in tree.get(("tests/test_jobs.py", "sha1"), "")
    looked_at_master = ("tests/test_jobs.py", "m1") in reads
    assert looked_at_master == (event == "pull_request" and not branch_has_it)
    measured = measure.missed_faults(db, REPO, set(), 100, ago(days=7))
    assert measured is not None
    assert (measured["prs"], measured["unknown"]) == (
        ({4: ["tests/test_jobs.py::test_new"]}, 0) if expected == 1 else ({}, 1)
    )
    # Settled: the next pass neither downloads the artifacts nor reads files again.
    monkeypatch.setattr(github, "run_test_times", lambda *_: pytest.fail("read again"))
    collect._read_left_out(db, REPO, ago(days=1))


def test_each_file_is_read_once_per_commit(db, monkeypatch) -> None:
    add_run(db, 1, ago(hours=5), stage="pr", pr=4, event="push")
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    add_run(db, 3, ago(hours=3), pr=4, conclusion="failure")
    for run in (2, 3):
        add_failure(db, run, "tests/test_a.py::TestA::test_x[1]")
        add_failure(db, run, "tests/test_a.py::test_y")
    monkeypatch.setattr(github, "run_test_times", lambda *_: {"tests.test_a::z": 1})
    text = "class TestA:\n    def test_x(self, n): ...\n"
    # Slow enough that both runs, read in parallel, ask while the first read is on.
    reads = files(monkeypatch, {("tests/test_a.py", "sha1"): text}, seconds=0.2)
    collect._read_left_out(db, REPO, ago(days=1))
    rows = db.execute("SELECT run, test, left_out FROM failures ORDER BY run, test")
    assert [tuple(row) for row in rows] == [
        (2, "tests/test_a.py::TestA::test_x[1]", 1),
        (2, "tests/test_a.py::test_y", NEW),
        (3, "tests/test_a.py::TestA::test_x[1]", 1),
        (3, "tests/test_a.py::test_y", NEW),
    ]
    assert reads == [("tests/test_a.py", "sha1")]


@pytest.mark.parametrize(
    "path", ["../../../user.py", "tests/../../x.py", "/etc/x.py", "tests/a b.py"]
)
def test_a_test_path_from_a_log_is_not_requested_as_it_is(db, monkeypatch, path):
    add_run(db, 1, ago(hours=5), stage="pr", pr=4, event="push")
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    add_failure(db, 2, f"{path}::test_x")
    monkeypatch.setattr(github, "run_test_times", lambda *_: {"tests.test_a::z": 1})
    reads = files(monkeypatch, {})
    collect._read_left_out(db, REPO, ago(days=1))
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] is None
    assert reads == []


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("gh: Not Found (HTTP 404)", None),
        # The commit is gone: that says nothing about the file.
        ("gh: No commit found for the ref sha1 (HTTP 404)", github.ApiError),
        ("gh: Server Error (HTTP 502)", github.ApiError),
        ("gh: API rate limit exceeded (HTTP 403)", github.QuotaError),
    ],
)
def test_a_missing_file_is_told_from_a_missing_commit(monkeypatch, stderr, expected):
    calls = []

    def run(argv, **_):
        calls.append(argv)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=stderr.encode())

    monkeypatch.undo()  # the real _gh, not the autouse stand-in
    monkeypatch.setattr(github.subprocess, "run", run)
    if expected is None:
        assert github.file_text("o/r", "tests/test a.py", "sha1") is None
    else:
        with pytest.raises(expected):
            github.file_text("o/r", "tests/test a.py", "sha1")
    assert calls[0][2] == "repos/o/r/contents/tests/test%20a.py?ref=sha1"


def test_a_failed_read_of_the_commit_leaves_the_failure_for_the_next_pass(
    db, monkeypatch
) -> None:
    _newer_test(db, monkeypatch)

    def gone(*_):
        raise github.ApiError(
            "gh api x: gh: No commit found for the ref sha1 (HTTP 404)"
        )

    monkeypatch.setattr(github, "file_text", gone)
    collect._read_left_out(db, REPO, ago(days=1))
    # Not NOT_THERE_YET: the next pass tries again.
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] is None


@pytest.mark.parametrize("partial", [(), ("test.yml",)])
def test_test_times_are_read_with_and_without_a_named_workflow(
    db, monkeypatch, partial
) -> None:
    add_run(db, 1, ago(hours=5))
    monkeypatch.setattr(
        github,
        "junit_artifacts",
        lambda *_: {"junit-1": {"tests.test_a::x": 2.0}, "junit-2": None},
    )
    monkeypatch.setattr(github, "workflow_blob", lambda *_: "abc")
    repo = Repo("o/r", junit_artifacts=("junit-*",), partial_on_pr=partial)
    collect._read_test_times(db, repo, ago(days=1), most=5)
    assert db.execute("SELECT count(*) FROM test_times").fetchone()[0] == 2
    reports = db.execute("SELECT artifact, tests FROM run_reports ORDER BY 1")
    assert [tuple(row) for row in reports] == [("junit-1", 1), ("junit-2", None)]
    assert db.execute("SELECT blob FROM run_workflow").fetchone()[0] == "abc"


def test_a_run_started_again_is_no_test_time_measurement(db, monkeypatch) -> None:
    """Its artifacts hold the reports of both attempts: 90 s would read as 180 s."""
    add_run(db, 1, ago(hours=5), attempt=2)
    monkeypatch.setattr(
        github, "junit_artifacts", lambda *_: {"junit-1": {"tests.test_a::x": 180.0}}
    )
    monkeypatch.setattr(github, "workflow_blob", lambda *_: "abc")
    collect._read_test_times(db, REPO, ago(days=1), most=5)
    assert db.execute("SELECT count(*) FROM test_times").fetchone()[0] == 0
    # The slowdown guard only looks at runs whose times were read.
    assert db.execute("SELECT tests_read FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize(
    "text", [b"{", b"{}", b'{"runner_minutes_per_merged_pr": null}', b"[]"]
)
def test_a_bad_budget_file_is_an_api_error(monkeypatch, text) -> None:
    monkeypatch.setattr(github, "_gh", lambda *_: text)
    with pytest.raises(github.ApiError, match="ci-budget.json"):
        github.budget("o/r")


# --- configuration -------------------------------------------------------------


def test_one_line_adds_a_repository(tmp_path) -> None:
    path = tmp_path / "c.toml"
    path.write_text('[repos."a/b"]\n[limits]\nrepeat_share = 0.5\n')
    config = load(path)
    assert config.repos == (Repo("a/b"),)
    assert config.limits["repeat_share"] == 0.5
    assert config.limits["slower_seconds"] == 60


@pytest.mark.parametrize(
    "text", ['[repos."a/b"]\nguards = ["typo"]\n', "[repos]\n[limits]\ntypo = 1\n"]
)
def test_a_typo_is_an_error(tmp_path, text) -> None:
    path = tmp_path / "c.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="typo"):
        load(path)


@pytest.mark.parametrize(
    "stage,attempt", [("queue", 1), ("master", 1), ("nightly", 1), ("pr", 2)]
)
def test_job_budget_never_loses_required_failure_logs(db, monkeypatch, stage, attempt):
    for run_id in range(1, 4):
        add_run(
            db,
            run_id,
            ago(hours=run_id),
            stage=stage,
            attempt=attempt,
            conclusion="failure",
            minutes=None,
        )
    asked = []

    def jobs(repo, run_id):
        asked.append(run_id)
        return [
            {
                "id": run_id * 10,
                "name": "test",
                "conclusion": "failure",
                "runner_name": "r",
                "labels": ["ubuntu-latest"],
                "created_at": "2026-03-01T10:00:00Z",
                "run_attempt": 1,
                "started_at": "2026-03-01T10:00:00Z",
                "completed_at": "2026-03-01T10:06:00Z",
            }
        ]

    monkeypatch.setattr(github, "jobs", jobs)
    monkeypatch.setattr(
        github, "job_failures", lambda repo, job: {f"tests/test_a.py::test_{job}"}
    )
    # Make the old overflow sampling path deterministic: always sample run 3
    # when there is budget, while required reads start with the newer runs.
    monkeypatch.setattr(
        collect,
        "pick_sample",
        lambda db, repo, since, budget, rng, exclude=(): [3] if budget else [],
    )
    for _ in range(3):
        collect._read_jobs(db, REPO, ago(days=7), 1)
    assert db.execute("SELECT count(*) FROM failures").fetchone()[0] == 3
    assert sorted(asked) == [1, 2, 3]


@pytest.mark.parametrize("module", ["test_foo", "foo_test"])
@pytest.mark.parametrize("class_name", ["", ".TestX", ".TestX.TestNested"])
def test_junit_module_names_do_not_invent_missed_faults(
    db, monkeypatch, module, class_name
):
    xml = (
        f'<testsuites><testsuite><testcase classname="tests.{module}{class_name}" '
        'name="test_y" time="1.5"/></testsuite></testsuites>'
    ).encode()
    path = class_name.replace(".", "::")
    log = f"FAILED tests/{module}.py{path}::test_y - assertion"
    add_run(db, 1, ago(hours=5), stage="pr", pr=4)
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    for test in github.failed_tests(log):
        add_failure(db, 2, test)
    monkeypatch.setattr(github, "run_test_times", lambda *_: github.junit_times(xml))
    collect._read_left_out(db, REPO, ago(days=1))
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] == 0


@pytest.mark.parametrize("default_branch", ["master", "main"])
@pytest.mark.parametrize("branch", ["fix", "v1.0", "master", "main"])
def test_push_stage_uses_repository_default_branch(db, default_branch, branch):
    collect.store_runs(
        db,
        "o/r",
        [api_run(event="push", head_branch=branch)],
        default_branch=default_branch,
    )
    stage = db.execute("SELECT stage FROM runs").fetchone()[0]
    assert stage == ("master" if branch == default_branch else "other")


def test_default_branch_is_read_from_repository_metadata(monkeypatch):
    calls = []

    def gh(*args):
        calls.append(args)
        return b"main\n"

    monkeypatch.setattr(github, "_gh", gh)
    assert github.default_branch("o/r") == "main"
    assert calls == [("repos/o/r", "--jq", ".default_branch")]


@pytest.mark.parametrize(
    "state",
    [
        {"status": "in_progress"},
        {"status": "completed", "conclusion": "action_required"},  # approved later
    ],
)
def test_collect_classifies_listed_and_late_pushes_with_default_branch(
    db, monkeypatch, state
):
    collect.store_runs(
        db,
        "o/r",
        [
            api_run(
                id=10,
                event="push",
                head_branch="main",
                **state,
                created_at=ago(hours=2),
            )
        ],
    )
    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "default_branch", lambda repo: "main")
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(
        github,
        "runs",
        lambda *_: [
            api_run(
                id=11, event="push", head_branch="main", created_at=ago(minutes=30)
            ),
            api_run(id=12, event="push", head_branch="fix", created_at=ago(minutes=30)),
        ],
    )
    monkeypatch.setattr(
        github,
        "run",
        lambda *_: api_run(
            id=10, event="push", head_branch="main", created_at=ago(hours=2)
        ),
    )
    monkeypatch.setattr(github, "budget", lambda *_: None)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=1), 0)
    rows = db.execute("SELECT id, stage FROM runs ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [
        (10, "master"),
        (11, "master"),
        (12, "other"),
    ]
    assert numbers(db)["collected_at"] == github.iso(NOW)


def test_failed_log_download_keeps_run_retryable(db, monkeypatch):
    add_run(db, 1, ago(hours=1), conclusion="failure", minutes=None)
    monkeypatch.setattr(
        github,
        "jobs",
        lambda *_: [
            {
                "id": 10,
                "name": "test",
                "conclusion": "failure",
                "run_attempt": 1,
                "runner_name": "r",
                "labels": ["ubuntu-latest"],
                "created_at": "2026-03-01T10:00:00Z",
                "started_at": "2026-03-01T10:00:00Z",
                "completed_at": "2026-03-01T10:06:00Z",
            }
        ],
    )

    def unavailable(*_):
        raise github.ApiError("HTTP 503")

    monkeypatch.setattr(github, "job_failures", unavailable)
    collect._read_jobs(db, REPO, ago(days=7), 1)
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] is None
    monkeypatch.setattr(github, "job_failures", lambda *_: {"tests/test_a.py::x"})
    collect._read_jobs(db, REPO, ago(days=7), 1)
    assert db.execute("SELECT test FROM failures").fetchone()[0] == "tests/test_a.py::x"
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] == 6


def test_an_earlier_green_run_does_not_make_later_failures_false_alarms(db):
    add_run(db, 10, ago(days=5), tree="unchanged", stage="nightly")
    for i in range(3):
        add_run(
            db,
            i,
            ago(days=i + 1),
            tree="unchanged",
            stage="nightly",
            conclusion="failure",
        )
        add_failure(db, i, "tests/test_a.py::real")
    report = measure.report(db, Config((REPO,), DEFAULT_LIMITS), NOW)
    assert report["repos"]["o/r"]["false_alarms"]["tests"] == {}


def test_junit_matrix_artifacts_add_durations_instead_of_overwriting(monkeypatch):
    import io
    import zipfile

    blobs = {}
    for artifact, seconds in [(1, [40, 20]), (2, [50])]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for i, duration in enumerate(seconds):
                archive.writestr(
                    f"junit-{i}.xml",
                    f'<testsuite><testcase classname="tests.test_a" name="test_x" time="{duration}"/></testsuite>',
                )
        blobs[f"repos/o/r/actions/artifacts/{artifact}/zip"] = stream.getvalue()

    def gh(url, *args):
        if "artifacts?per_page=100" in url:
            return json.dumps(
                [{"id": i, "name": f"junit-{i}", "expired": False} for i in (1, 2)]
            ).encode()
        return blobs[url]

    monkeypatch.setattr(github, "_gh", gh)
    assert github.run_test_times("o/r", 1, ("junit-*",)) == {
        "tests.test_a::test_x": 110
    }


def test_different_workflows_do_not_become_slowdown_baselines(db):
    full_runs(db, [10] * 5 + [100] * 3)
    db.execute("UPDATE runs SET workflow = 'different.yml' WHERE id >= 5")
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert slower["prs"] == {}


def test_interleaved_workflows_keep_their_own_slowdown_history(db):
    full_runs(db, [10] * 8 + [95] * 5)
    for i in range(13):
        add_run(
            db,
            100 + i,
            ago(hours=13 - i, minutes=-10),
            pr=100 + i,
            tests_read=1,
            workflow="different.yml",
        )
        collect.store_test_times(
            db, "o/r", 100 + i, {f"tests.test_{m}::x": 500 for m in "abcd"}
        )
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert list(slower["prs"]) == [8]
    assert slower["prs"][8]["seconds"] == 85


def test_two_workflows_adding_time_on_one_pr_are_both_counted(db):
    full_runs(db, [10] * 8 + [95] * 5)
    for i, seconds in enumerate([20] * 8 + [100] * 5):
        add_run(
            db,
            100 + i,
            ago(hours=13 - i, minutes=-10),
            pr=i,
            tests_read=1,
            workflow="different.yml",
        )
        collect.store_test_times(
            db,
            "o/r",
            100 + i,
            {
                "tests.test_a::x": seconds,
                **{f"tests.test_{m}::y": 30 for m in "bcd"},
            },
        )
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert list(slower["prs"]) == [8]
    assert slower["prs"][8]["seconds"] == 165
    assert slower["prs"][8]["modules"] == {"tests.test_a": 165}


def test_slower_tests_evicts_runs_older_than_fortnight(db):
    # Six 16-day-old runs are in the 17-day fetch window but outside the
    # 14-day sliding baseline for a PR run 1 day ago.
    for i in range(6):
        add_run(db, i, ago(days=16, hours=-i), pr=i, tests_read=1)
        collect.store_test_times(
            db,
            "o/r",
            i,
            {"tests.test_a::x": 100, **{f"tests.test_{m}::y": 10 for m in "bcd"}},
        )
    for i in range(5):
        add_run(db, 10 + i, ago(days=5, hours=-i), pr=10 + i, tests_read=1)
        collect.store_test_times(
            db,
            "o/r",
            10 + i,
            {"tests.test_a::x": 10, **{f"tests.test_{m}::y": 10 for m in "bcd"}},
        )
    for i in range(3):
        add_run(db, 20 + i, ago(days=1, hours=-i), pr=42 + i, tests_read=1)
        collect.store_test_times(
            db,
            "o/r",
            20 + i,
            {"tests.test_a::x": 50, **{f"tests.test_{m}::y": 10 for m in "bcd"}},
        )
    slower = measure.slower_tests(db, REPO, NOW)
    assert slower is not None
    assert list(slower["prs"]) == [42]
    assert slower["prs"][42]["seconds"] == 40
    assert slower["prs"][42]["modules"] == {"tests.test_a": 40}
    assert slower["prs"][42]["tests"] == ["tests.test_a::x"]


def test_a_failure_in_a_module_that_ran_other_tests_is_left_out(db, monkeypatch):
    # The PR ran test_fast of the module; the queue failed on test_full_only.
    xml = (
        b'<testsuite><testcase classname="tests.test_a" name="test_fast" time="1"/>'
        b"</testsuite>"
    )
    add_run(db, 1, ago(hours=5), stage="pr", pr=4)
    add_run(db, 2, ago(hours=4), pr=4, conclusion="failure")
    for test in github.failed_tests("FAILED tests/test_a.py::test_full_only - boom"):
        add_failure(db, 2, test)
    monkeypatch.setattr(github, "run_test_times", lambda *_: github.junit_times(xml))
    files(monkeypatch, {("tests/test_a.py", "sha1"): "def test_full_only(): ..."})
    collect._read_left_out(db, REPO, ago(days=1))
    assert db.execute("SELECT left_out FROM failures").fetchone()[0] == 1


def test_a_test_missing_from_a_later_failed_attempt_is_no_false_alarm(db):
    # Attempt 2 failed in a prerequisite job; test_x's job was skipped, not passed.
    add_run(db, 1, ago(days=1), conclusion="failure", attempt=2)
    add_failure(db, 1, "tests/test_a.py::test_x", attempt=1)
    add_failure(db, 1, "tests/test_b.py::test_y", attempt=2)
    report = measure.report(db, Config((REPO,), DEFAULT_LIMITS), NOW)
    assert report["repos"]["o/r"]["false_alarms"]["tests"] == {}


def test_a_completed_failure_started_again_after_the_window_is_refreshed(
    db, monkeypatch
):
    collect.store_runs(
        db,
        "o/r",
        [api_run(id=10, conclusion="failure", created_at=ago(hours=30))],
    )
    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "default_branch", lambda repo: "master")
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(github, "runs", lambda *_: [])
    monkeypatch.setattr(
        github,
        "run",
        lambda *_: api_run(
            id=10, conclusion="success", run_attempt=2, created_at=ago(hours=30)
        ),
    )
    monkeypatch.setattr(github, "budget", lambda *_: None)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=1), 0)
    row = db.execute("SELECT conclusion, attempt, minutes FROM runs").fetchone()
    assert tuple(row) == ("success", 2, None)


def test_junit_artifacts_are_read_from_every_page(monkeypatch):
    import io
    import zipfile

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "junit.xml",
            '<testsuite><testcase classname="tests.test_a" name="test_x" time="1"/></testsuite>',
        )
    pages = {
        1: [{"id": i, "name": "junit-a", "expired": False} for i in range(100)],
        2: [{"id": 100, "name": "junit-a", "expired": False}],
    }

    def gh(url, *args):
        if "artifacts?per_page=100&page=" in url:
            return json.dumps(pages[int(url.rsplit("=", 1)[1])]).encode()
        return stream.getvalue()

    monkeypatch.setattr(github, "_gh", gh)
    assert github.run_test_times("o/r", 1, ("junit-*",)) == {
        "tests.test_a::test_x": 101
    }


def test_a_skipped_test_is_no_evidence_that_it_ran(db, monkeypatch):
    xml = (
        b'<testsuite><testcase classname="tests.test_a" name="x"><skipped/></testcase>'
        b'<testcase classname="tests.test_a" name="y" time="1"/></testsuite>'
    )
    assert github.junit_times(xml) == {"tests.test_a::y": 1.0}


def test_a_removed_budget_file_restores_the_configured_budget(db, monkeypatch):
    db.execute("INSERT INTO budgets VALUES ('o/r', 500)")
    monkeypatch.setattr(github, "calls_left", lambda _: 5000)
    monkeypatch.setattr(github, "default_branch", lambda repo: "master")
    monkeypatch.setattr(github, "pull_requests", lambda *_: [])
    monkeypatch.setattr(github, "runs", lambda *_: [])
    monkeypatch.setattr(github, "budget", lambda *_: None)
    collect.collect(db, Repo("o/r"), NOW, timedelta(hours=1), 0)
    assert db.execute("SELECT count(*) FROM budgets").fetchone()[0] == 0


def test_a_new_attempt_makes_the_test_times_unread_again(db):
    collect.store_runs(db, "o/r", [api_run(id=10)])
    db.execute("UPDATE runs SET tests_read = 1, minutes = 5")
    collect.store_runs(db, "o/r", [api_run(id=10, run_attempt=2)])
    assert tuple(db.execute("SELECT tests_read, minutes FROM runs").fetchone()) == (
        0,
        None,
    )


def test_a_junit_report_may_have_any_xml_name(monkeypatch):
    import io
    import zipfile

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "report.xml",
            '<testsuite><testcase classname="tests.test_a" name="test_x" time="2"/></testsuite>',
        )

    def gh(url, *args):
        if "artifacts?per_page=100" in url:
            return json.dumps(
                [{"id": 1, "name": "junit-py", "expired": False}]
            ).encode()
        return stream.getvalue()

    monkeypatch.setattr(github, "_gh", gh)
    assert github.run_test_times("o/r", 1, ("junit-*",)) == {"tests.test_a::test_x": 2}


@pytest.mark.parametrize(
    "fault", ["not a zip", "cut off", "damaged", "cut off report", "odd time"]
)
def test_a_broken_artifact_is_reported_and_the_other_runs_are_read(
    monkeypatch, capsys, fault
):
    import io
    import zipfile

    def zipped(report: str) -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("junit.xml", report)
        return stream.getvalue()

    report = '<testsuite><testcase classname="tests.test_a" name="test_x" time="2"/></testsuite>'
    good = zipped(report)
    start = 30 + len("junit.xml")  # the data follows the local header and the name
    broken = {
        "not a zip": b"<html>Bad gateway</html>",
        "cut off": good[: len(good) // 2],
        "damaged": good[:start] + b"\xff" * 8 + good[start + 8 :],
        "cut off report": zipped(report[:40]),
        "odd time": zipped(report.replace('"2"', '"1,234.5"')),
    }[fault]

    def gh(url, *args):
        if "artifacts?per_page=100" in url:
            run = int(url.split("/runs/")[1].split("/")[0])
            return json.dumps(
                [{"id": run, "name": "junit-py", "expired": False}]
            ).encode()
        return broken if url.endswith("/1/zip") else good

    monkeypatch.setattr(github, "_gh", gh)
    read = collect._each(
        [1, 2], lambda run: github.run_test_times("o/r", run, ("junit-*",))
    )
    assert read == [(2, {"tests.test_a::test_x": 2})]
    assert "junit-py of run 1 can't be read" in capsys.readouterr().err


# --- distributions, pushes and outcomes ----------------------------------------


def numbers(db: sqlite3.Connection) -> dict[str, Any]:
    result = measure.report(db, Config((REPO,), DEFAULT_LIMITS), NOW)
    found: dict[str, Any] = result["repos"]["o/r"]
    return found


def test_an_unread_run_is_estimated_from_its_own_time(db) -> None:
    for i in range(10):
        add_run(db, i, ago(days=12, minutes=-i), minutes=30)
        add_run(db, 100 + i, ago(days=2, minutes=-i), minutes=10)
    add_run(db, 200, ago(days=12, minutes=-20), minutes=None)
    add_run(db, 201, ago(days=2, minutes=-20), minutes=None)
    runs = measure.run_minutes(db, "o/r", ago(days=14), ago(days=0))
    found = {run["id"]: run["minutes"] for run in runs if run["estimated"]}
    # 200 has 10 reads of its own time before it and 5 cheaper ones after it.
    assert found == {200: 20, 201: 10}


def test_an_unread_run_costs_the_same_in_every_period(db) -> None:
    for i in range(5):
        add_run(db, i, ago(days=15, minutes=-i), minutes=30)
        add_run(db, 100 + i, ago(days=12, minutes=-i), minutes=10)
    add_run(db, 200, ago(days=13), minutes=None)
    found = [
        run["minutes"]
        for days in (14, 20)
        for run in measure.run_minutes(db, "o/r", ago(days=days), ago(days=0))
        if run["id"] == 200
    ]
    assert found == [20, 20]


def test_per_pr_is_a_distribution_over_merged_pull_requests(db) -> None:
    for pr in range(1, 6):
        add_pr(db, pr, merged=ago(days=1))
        # The draft run is older than the week and still part of the cost.
        add_run(db, pr, ago(days=9), stage="draft", pr=pr, minutes=pr * 10)
        add_run(db, 10 + pr, ago(days=2), stage="queue", pr=pr, minutes=pr * 10)
    add_pr(db, 6)  # open
    add_run(db, 6, ago(days=2), stage="pr", pr=6, minutes=999)
    add_run(db, 7, ago(days=2), stage="master", minutes=999)
    found = numbers(db)["per_pr"]
    assert (found["count"], found["mean"], found["p50"]) == (5, 60, 60)
    assert (found["p25"], found["p90"], found["p99"]) == pytest.approx((40, 92, 99.2))


@pytest.mark.parametrize("stage", ["draft", "pr", "queue"])
def test_skipped_runs_count_as_zero_in_per_pr_distributions(db, stage) -> None:
    for pr in range(1, 5):
        add_pr(db, pr, merged=ago(days=1))
    add_run(db, 1, ago(days=2), stage=stage, pr=1, minutes=20)
    # The same workflow on another merged PR skipped entirely, with no jobs read.
    add_run(db, 2, ago(days=2), stage=stage, pr=2, conclusion="skipped", minutes=None)
    # No run for PR 3; approval waiting alone for PR 4 isn't a finished zero.
    add_run(
        db,
        3,
        ago(days=2),
        stage=stage,
        pr=4,
        conclusion="action_required",
        minutes=None,
    )
    found = numbers(db)
    assert (found["per_pr"]["count"], found["per_pr"]["without_runs"]) == (2, 2)
    assert (found["per_pr"]["mean"], found["per_pr"]["p50"]) == (10, 10)
    assert found["per_pr"]["p25"] == 5
    workflow = found["workflows"]["test.yml"]["per_pr"]
    assert (workflow["count"], workflow["mean"], workflow["p50"]) == (2, 10, 10)


def test_a_pull_request_without_known_runs_is_not_a_free_one(db) -> None:
    add_pr(db, 1, merged=ago(days=1))
    add_run(db, 1, ago(days=2), stage="master")
    found = numbers(db)["per_pr"]
    assert (found["count"], found["mean"], found["without_runs"]) == (0, None, 1)


def test_a_pull_request_older_than_the_ledger_is_marked(db) -> None:
    add_pr(db, 1, merged=ago(days=1))  # created 13 days ago
    add_run(db, 1, ago(days=3), stage="pr", pr=1)
    assert numbers(db)["per_pr"]["older_than_ledger"] == 1
    add_run(db, 2, ago(days=14), stage="master")
    assert numbers(db)["per_pr"]["older_than_ledger"] == 0


def test_per_push_adds_the_workflows_of_one_commit(db) -> None:
    add_run(db, 1, ago(days=2), stage="draft", pr=1, head_sha="a", minutes=10)
    add_run(db, 2, ago(days=2), stage="pr", pr=1, head_sha="a", minutes=20)
    # All skipped: a push that cost nothing.
    skipped = {"conclusion": "skipped", "minutes": None}
    add_run(db, 3, ago(days=2), stage="pr", pr=1, head_sha="b", **skipped)
    add_run(db, 4, ago(days=9), stage="pr", pr=1, head_sha="c", minutes=50)
    add_run(db, 5, ago(days=2), stage="master", head_sha="m", minutes=7)
    add_run(db, 6, ago(days=2), stage="queue", pr=1, head_sha="q", minutes=999)
    waits = {"conclusion": "action_required", "minutes": None}
    add_run(db, 7, ago(days=2), stage="pr", pr=2, head_sha="d", **waits)
    found = numbers(db)["per_push"]
    assert (found["pr"]["count"], found["pr"]["mean"]) == (2, 15)
    assert found["pr"]["previous_week"]["mean"] == 50
    assert found["pr"]["days"] == {
        ago(days=9)[:10]: {"count": 1, "mean": 50},
        ago(days=2)[:10]: {"count": 2, "mean": 15},
    }
    assert (found["master"]["count"], found["master"]["mean"]) == (1, 7)


def test_outcomes_count_cancelled_and_skipped_runs(db) -> None:
    ends = [
        "success",
        "failure",
        "timed_out",
        "cancelled",
        "skipped",
        "action_required",
        "neutral",
        "stale",
    ]
    for i, conclusion in enumerate(ends):
        minutes = None if conclusion == "skipped" else 3
        add_run(db, i, ago(days=1), conclusion=conclusion, minutes=minutes)
    add_run(db, 19, ago(days=9), conclusion="cancelled", minutes=8)
    add_run(db, 20, ago(days=1), status="in_progress", conclusion="", minutes=None)
    found = numbers(db)["outcomes"]
    assert found["runs"] == {"ok": 2, "failed": 2, "cancelled": 2, "skipped": 1}
    assert found["days"][ago(days=9)[:10]]["cancelled"] == 1
    assert found["cancelled_minutes"] == 6


def test_workflows_keep_every_minute_and_run(db) -> None:
    add_pr(db, 1, merged=ago(days=1))
    for i in range(12):
        add_run(db, i, ago(days=2), workflow=f"w{i}.yml", pr=1, minutes=i + 1)
    add_run(db, 20, ago(days=9), workflow="old.yml", minutes=999)
    found = numbers(db)["workflows"]
    assert len(found) == measure.TOP_WORKFLOWS + 1
    assert sum(row["minutes"] for row in found.values()) == sum(range(13))
    assert found["(other)"]["runs"]["ok"] == 2
    assert found["w11.yml"]["per_pr"]["p50"] == 12


@pytest.mark.parametrize(
    ("old_stage", "new_stage", "expected"),
    [
        ("draft", "pr", 1),
        ("pr", "draft", 1),
        ("master", "master", 1),
        ("queue", "pr", 2),
        ("pr", "master", 2),
    ],
)
def test_an_old_commit_is_not_a_new_push_at_the_report_boundary(
    db, old_stage, new_stage, expected
) -> None:
    add_run(
        db,
        1,
        ago(days=15),
        stage=old_stage,
        pr=None if old_stage == "master" else 1,
        head_sha="same",
        minutes=30,
    )
    add_run(
        db,
        2,
        ago(days=1),
        stage=new_stage,
        pr=None if new_stage == "master" else 1,
        head_sha="same",
        minutes=20,
    )
    # The same SHA on a different PR remains its own push.
    add_run(
        db,
        3,
        ago(days=1),
        stage=new_stage,
        pr=None if new_stage == "master" else 2,
        head_sha="other" if new_stage == "master" else "same",
        minutes=5,
    )
    kind = "master" if new_stage == "master" else "pr"
    push = numbers(db)["per_push"][kind]
    assert push["count"] == expected
    assert push["mean"] == (5 if expected == 1 else 12.5)
    assert push["previous_week"]["count"] == 0
    assert push["days"][ago(days=1)[:10]]["count"] == expected


def test_a_repository_without_runs_is_named_as_missing(db) -> None:
    add_run(db, 1, ago(days=2))
    config = Config((REPO, Repo("o/quiet")), DEFAULT_LIMITS)
    found = measure.report(db, config, NOW)
    assert (found["missing"], list(found["repos"])) == (["o/quiet"], ["o/r"])


def test_a_repository_that_skipped_everything_is_cheap_not_missing(db) -> None:
    skipped = {"conclusion": "skipped", "minutes": None}
    add_run(db, 1, ago(days=2), stage="pr", pr=1, **skipped)
    found = numbers(db)
    assert found["outcomes"]["runs"]["skipped"] == 1
    assert (found["per_push"]["pr"]["count"], found["per_push"]["pr"]["mean"]) == (1, 0)
    assert found["cost"]["read_share"] is None


@pytest.mark.parametrize(
    "waits",
    [
        {"status": "in_progress", "conclusion": "", "minutes": None},
        # Waits for a maintainer's approval, and costs something after it.
        {"conclusion": "action_required", "minutes": None},
    ],
)
def test_a_push_that_is_still_running_is_not_a_cheap_one(db, waits) -> None:
    for sha, hours in (("now", 1), ("lost", 72)):
        add_run(db, hours, ago(hours=hours), stage="pr", pr=1, head_sha=sha, minutes=4)
        add_run(
            db, hours + 1, ago(hours=hours), stage="pr", pr=1, head_sha=sha, **waits
        )
    # The run of three days ago has lost its result; its push is not held back forever.
    assert numbers(db)["per_push"]["pr"]["count"] == 1


def test_a_waiting_run_holds_back_only_its_own_push(db) -> None:
    waits = {"status": "in_progress", "conclusion": "", "minutes": None}
    when = ago(hours=1)
    # One commit: finished on the default branch and on pull request 1, while a
    # deployment waits for approval and pull request 2 is still running it.
    add_run(db, 1, when, stage="master", head_sha="a", minutes=4)
    add_run(db, 2, when, stage="deploy", head_sha="a", **waits)
    add_run(db, 3, when, stage="pr", pr=1, head_sha="a", minutes=6)
    add_run(db, 4, when, stage="pr", pr=2, head_sha="a", **waits)
    found = numbers(db)["per_push"]
    assert (found["master"]["count"], found["master"]["mean"]) == (1, 4)
    assert (found["pr"]["count"], found["pr"]["mean"]) == (1, 6)


def test_a_push_is_dated_by_its_first_run_even_one_that_never_finished(db) -> None:
    # The first run of the commit was lost eight days ago; a workflow finished later.
    lost = {"status": "in_progress", "conclusion": "", "minutes": None}
    add_run(db, 1, ago(days=8), stage="pr", pr=1, head_sha="a", **lost)
    add_run(db, 2, ago(days=1), stage="pr", pr=1, head_sha="a", minutes=5)
    push = numbers(db)["per_push"]["pr"]
    assert (push["count"], push["previous_week"]["count"]) == (0, 1)
    assert push["days"][ago(days=8)[:10]]["count"] == 1


def test_a_run_whose_pr_was_found_between_the_reads_still_counts(
    db, monkeypatch
) -> None:
    add_run(db, 1, ago(days=1), stage="pr", pr=1, head_sha="a", minutes=5)
    real = measure._still_running

    def found_late(db, repo, now):
        # The collector attaches the pull request after the finished runs were read.
        db.execute("UPDATE runs SET pr = 2")
        return real(db, repo, now)

    monkeypatch.setattr(measure, "_still_running", found_late)
    assert numbers(db)["per_push"]["pr"]["count"] == 1


# --- jobs inside the runs -----------------------------------------------------


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled", "skipped"])
def test_partial_rerun_preserves_distinct_same_named_jobs(
    db, monkeypatch, conclusion
) -> None:
    add_run(db, 1, ago(days=1), minutes=None, attempt=2)
    all_jobs = [
        {**job("test", "success"), "id": 10},
        {**job("test", "failure"), "id": 11},
        {**job("test", conclusion, attempt=2), "id": 12},
    ]
    for value in all_jobs:
        value.update(
            runner_name="runner",
            started_at="2026-03-19T10:00:00Z",
            completed_at="2026-03-19T10:01:00Z",
        )
    all_jobs[2].update(
        started_at="2026-03-19T11:00:00Z", completed_at="2026-03-19T11:01:00Z"
    )
    latest_jobs = [all_jobs[0], all_jobs[2]]
    asked = []

    def gh(url, *args):
        asked.append(url)
        if url == "repos/o/r/actions/runs/1/jobs?filter=all&per_page=100&page=1":
            return json.dumps(all_jobs).encode()
        if url == "repos/o/r/actions/runs/1/jobs?filter=latest&per_page=100&page=1":
            return json.dumps(latest_jobs).encode()
        pytest.fail(f"Unexpected API request: {url}")

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(github, "job_failures", lambda *_: {"tests/test_a.py::x"})
    collect._read_jobs(db, REPO, ago(days=7), 10)
    expected = dict.fromkeys(collect.OUTCOMES, 0)
    expected["ok"] = 1
    expected[collect.ended(conclusion)] += 1
    found = db.execute("SELECT ok, failed, cancelled, skipped FROM job_ends").fetchone()
    assert tuple(found) == tuple(expected.values())
    # Billing and failed-test evidence still include the earlier failed execution.
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] == 3
    assert (
        db.execute("SELECT attempt FROM failures ORDER BY attempt").fetchone()[0] == 1
    )
    assert len(asked) == 2


@pytest.mark.parametrize("latest", [False, True])
def test_job_listings_read_every_page(monkeypatch, latest) -> None:
    asked = []
    first = [{**job("same name", "success"), "id": i} for i in range(100)]
    last = [{**job("same name", "skipped"), "id": 100}]
    filter_ = "latest" if latest else "all"
    urls = [
        f"repos/o/r/actions/runs/1/jobs?filter={filter_}&per_page=100&page={page}"
        for page in (1, 2)
    ]

    def gh(url, *args):
        asked.append(url)
        return json.dumps({urls[0]: first, urls[1]: last}[url]).encode()

    monkeypatch.setattr(github, "_gh", gh)
    assert github.jobs("o/r", 1, latest=latest) == first + last
    assert asked == urls


def test_unavailable_latest_jobs_leave_rerun_retryable(db, monkeypatch) -> None:
    add_run(db, 1, ago(days=1), minutes=None, attempt=2)
    available = False

    def gh(url, *args):
        if "filter=latest" in url and not available:
            raise github.ApiError("HTTP 503")
        return json.dumps([job("test", "success", attempt=2)]).encode()

    monkeypatch.setattr(github, "_gh", gh)
    collect._read_jobs(db, REPO, ago(days=7), 10)
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] is None
    assert db.execute("SELECT count(*) FROM job_ends").fetchone()[0] == 0
    available = True
    collect._read_jobs(db, REPO, ago(days=7), 10)
    assert db.execute("SELECT minutes FROM runs").fetchone()[0] == 0
    assert db.execute("SELECT ok FROM job_ends").fetchone()[0] == 1


def job(name: str, conclusion: str | None, attempt: int = 1) -> dict[str, Any]:
    return {
        "id": 1,
        "name": name,
        "conclusion": conclusion,
        "started_at": None,
        "completed_at": None,
        "runner_name": None,
        "labels": ["ubuntu-latest"],
        "created_at": "2026-03-01T10:00:00Z",
        "run_attempt": attempt,
    }


def test_latest_jobs_count_distinct_jobs_even_with_the_same_name() -> None:
    jobs = [
        job("lint", "success"),
        job("test", "success"),
        job("test", "success", attempt=2),
        job("same name", "skipped"),
        job("same name", "skipped"),
        job("slow", "cancelled"),
        job("lost", "stale"),
        job("late", "timed_out"),
        job("unfinished", None),
    ]
    assert collect.job_ends(jobs) == {
        "ok": 3,
        "failed": 1,
        "cancelled": 2,
        "skipped": 2,
    }


def add_jobs(db: sqlite3.Connection, run: int, *ends: int) -> None:
    db.execute("INSERT INTO job_ends VALUES ('o/r', ?, ?, ?, ?, ?)", (run, *ends))


def test_jobs_are_estimated_by_kind_of_run(db) -> None:
    add_run(db, 1, ago(days=1))
    add_jobs(db, 1, 4, 0, 0, 2)
    add_run(db, 2, ago(days=2))
    add_jobs(db, 2, 2, 0, 0, 4)
    add_run(db, 3, ago(days=3), minutes=None)  # as runs 1 and 2: 3 ok, 3 skipped
    add_run(db, 4, ago(days=1), conclusion="cancelled")
    add_jobs(db, 4, 1, 0, 5, 0)
    add_run(db, 5, ago(days=1), workflow="unread.yml")
    add_run(db, 6, ago(days=1), conclusion="skipped", minutes=None)
    add_run(db, 7, ago(days=9))
    add_jobs(db, 7, 100, 0, 0, 0)
    jobs = numbers(db)["jobs"]
    assert jobs["ended"] == {"ok": 10, "failed": 0, "cancelled": 5, "skipped": 9}
    assert jobs["read_runs"] == 3
    assert jobs["covered"] == pytest.approx(4 / 5)


def test_jobs_are_unknown_not_zero_until_a_run_is_read(db) -> None:
    add_run(db, 1, ago(days=1))
    # Started again since: what was read is out of date, like its minutes.
    add_run(db, 2, ago(days=1), minutes=None, attempt=2)
    add_jobs(db, 2, 9, 0, 0, 0)
    jobs = numbers(db)["jobs"]
    assert set(jobs["ended"].values()) == {None}
    assert (jobs["read_runs"], jobs["covered"]) == (0, 0)


def test_reading_a_run_keeps_how_its_jobs_ended(db, monkeypatch) -> None:
    add_run(db, 1, ago(days=1), minutes=None)
    add_jobs(db, 1, 9, 9, 9, 9)  # from an earlier attempt
    monkeypatch.setattr(
        github, "jobs", lambda repo, run: [job("a", "success"), job("b", "skipped")]
    )
    collect._read_jobs(db, REPO, ago(days=7), 10)
    row = db.execute("SELECT ok, failed, cancelled, skipped FROM job_ends").fetchall()
    assert [tuple(r) for r in row] == [(1, 0, 0, 1)]


@pytest.mark.parametrize("artifacts", [1, 2])
def test_a_run_of_many_large_reports_is_refused(monkeypatch, capsys, artifacts):
    """Each report is under the limit; the two together are not, in one artifact or two."""
    import io
    import zipfile

    monkeypatch.setattr(github, "MAX_JUNIT_BYTES", 1000)
    report = '<testsuite><testcase classname="tests.test_a" name="x" time="1"/>'
    report += " " * (600 - len(report)) + "</testsuite>"

    def zipped(count: int) -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for i in range(count):
                archive.writestr(f"junit-{i}.xml", report)
        return stream.getvalue()

    def gh(url, *args):
        if "artifacts?per_page=100" in url:
            run = int(url.split("/runs/")[1].split("/")[0])
            ids = [10, 11][:artifacts] if run == 1 else [20]
            return json.dumps(
                [{"id": i, "name": f"junit-{i}", "expired": False} for i in ids]
            ).encode()
        return zipped(1 if url.endswith("/20/zip") else 2 // artifacts)

    monkeypatch.setattr(github, "_gh", gh)
    read = collect._each(
        [1, 2], lambda run: github.run_test_times("o/r", run, ("junit-*",))
    )
    assert list(read) == [(2, {"tests.test_a::x": 1.0})]
    assert f"junit-{9 + artifacts} of run 1 can't be read" in capsys.readouterr().err

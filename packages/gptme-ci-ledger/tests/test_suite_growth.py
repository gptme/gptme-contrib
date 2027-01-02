"""The growth of the whole test run, from made-up weeks put through the real report."""

from __future__ import annotations

import io
import json
import random
import re
import sqlite3
import subprocess
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from gptme_ci_ledger import collect, github, measure, suite
from gptme_ci_ledger.config import DEFAULT_LIMITS, Config, Repo
from gptme_ci_ledger.store import connect

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
REPO = Repo(
    "o/r",
    partial_on_pr=("test.yml",),
    junit_artifacts=("junit-*",),
    junit_jobs=("Test (*",),
)
SHARDS = [f"Test ({n}/4)" for n in range(1, 5)]
#: What one pull request may add in test seconds before slower_tests says so.
ONE_PR = DEFAULT_LIMITS["slower_seconds"]


@pytest.fixture
def db() -> sqlite3.Connection:
    return connect(":memory:")


def add(
    db: sqlite3.Connection,
    days_ago: float,
    minutes: float,
    modules: dict[str, float] | None = None,
    *,
    jobs: list[str] = SHARDS,
    runner: str = "ubuntu",
    reports: int | None = 4,
    attempt: int = 1,
    blob: str = "v1",
    tests: dict[str, float] | None = None,
) -> int:
    """One green queue run of ``minutes`` that took ten minutes of wall time."""
    run: int = db.execute("SELECT count(*) + 1 FROM runs").fetchone()[0]
    created = NOW - timedelta(days=days_ago)
    db.execute(
        "INSERT INTO runs VALUES ('o/r', ?, 'test.yml', 'queue', 'merge_group', ?, "
        "'sha', 'tree', 'completed', 'success', ?, ?, ?, ?, ?)",
        (
            run,
            run + 1000,
            attempt,
            github.iso(created),
            github.iso(created),
            minutes,
            int(modules is not None),
        ),
    )
    collect.store_jobs(
        db,
        "o/r",
        run,
        [
            {
                "id": n,
                "name": name,
                "labels": [runner],
                "conclusion": "success",
                "run_attempt": attempt,
                "runner_name": "r",
                "created_at": github.iso(created),
                "started_at": github.iso(created),
                "completed_at": github.iso(created + timedelta(minutes=10)),
            }
            for n, name in enumerate(jobs)
        ],
    )
    db.execute("INSERT INTO run_workflow VALUES ('o/r', ?, ?)", (run, blob))
    if modules is not None:
        collect.store_test_times(
            db,
            "o/r",
            run,
            {f"{m}::test_fast": s for m, s in modules.items()} | (tests or {}),
        )
        for n in range(reports or 0):
            db.execute(
                "INSERT INTO run_reports VALUES ('o/r', ?, ?, 9)", (run, f"junit-{n}")
            )
    return run


def report(db: sqlite3.Connection) -> dict[str, Any]:
    data = measure.report(db, Config((REPO,), DEFAULT_LIMITS), NOW)["repos"]["o/r"]
    return {**data["suite"]["test.yml"], "guard": data["guards"].get("suite_growth")}


def history(per_day: int = 10, days: int = 14) -> list[float]:
    """Run times in days before NOW, oldest first."""
    return [
        day - (n + 0.5) / per_day for day in range(days, 0, -1) for n in range(per_day)
    ]


def test_many_additions_below_the_limit_of_one_pull_request(db) -> None:
    """30 s a day: no pull request is over the limit, the week is 3.5 minutes."""
    noise = random.Random(1)
    for when in history():
        new = int(14 - when)
        modules = {"tests.test_old": 600.0}
        modules |= {f"tests.test_new{n}": 30.0 for n in range(new)}
        assert 30 < ONE_PR
        add(db, when, 50 + new * 0.6 + noise.gauss(0, 0.5), modules)
    found = report(db)
    assert found["guard"]["broken"]
    assert not found["guard"]["enabled"]  # shown only, until someone switches it on
    changes = found["changes"]
    assert changes["by_change"]["added"] == pytest.approx(changes["seconds"])
    assert {row["change"] for row in changes["files"]} >= {"added"}
    newest = changes["files"][0]
    assert newest["example"]["url"].startswith("https://github.com/o/r/actions/runs/")


@pytest.mark.parametrize("seed", range(5))
def test_noise_without_growth(db, seed) -> None:
    noise = random.Random(seed)
    for when in history():
        add(db, when, noise.gauss(50, 4), {"tests.test_a": noise.gauss(600, 40)})
    found = report(db)
    assert found["guard"]["ratio"] < 1
    assert "added" not in found["changes"]["by_change"]


@pytest.mark.parametrize("increase", [5, 0, -5])
def test_growth_compares_each_day_with_the_same_day_a_week_before(db, increase) -> None:
    for day, baseline in enumerate((10, 50, 90)):
        for n in range(5):
            when = day + (n + 0.5) / 5
            add(db, when + 7, baseline)
            add(db, when, baseline + increase)
    found = report(db)
    assert found["growth"]["minutes"] == pytest.approx(increase)
    assert found["growth"]["before"] == 50
    assert found["growth"]["before_runs"] == 15
    assert [day["before"] for day in found["growth"]["days"]] == [90, 50, 10]
    assert [day["before_runs"] for day in found["growth"]["days"]] == [5, 5, 5]
    assert found["growth"]["peak"] == pytest.approx(increase)
    assert found["guard"]["broken"] == (increase > 3)


@pytest.mark.parametrize("days_ago", range(3))
@pytest.mark.parametrize("week", [0, 7])
@pytest.mark.parametrize("count", [0, 4])
def test_each_day_of_both_weeks_needs_enough_comparable_runs(
    db, days_ago, week, count
) -> None:
    for offset in (0, 7):
        for day in range(3):
            size = count if (day, offset) == (days_ago, week) else 10
            for n in range(size):
                add(db, offset + day + (n + 0.5) / 10, 50 if offset else 55)
    assert report(db)["growth"]["minutes"] is None


def test_one_slow_day_is_no_growth(db) -> None:
    for when in history():
        add(db, when, 70 if 1 < when < 2 else 50)
    assert report(db)["guard"]["ratio"] == 0


def test_growth_that_stopped_is_over(db) -> None:
    """A step 13 days old is in both periods: the alert ends by itself."""
    for when in history(days=17):
        add(db, when, 50 if when > 13 else 60)
    assert report(db)["guard"]["ratio"] == 0


def test_growth_near_the_limit_is_one_alert_not_several(db, monkeypatch) -> None:
    """Over, under and over again within two days stays broken; later it is over."""
    for when in history():
        add(db, when, 50)
    values = {0: 1.0, 24: 2.5, 42: 3.5}  # hours ago -> growth; the limit is 3
    real = suite._growth

    def growth(runs: Any, matrix: Any, now: datetime) -> dict[str, Any]:
        return real(runs, matrix, now) | {
            "minutes": values.get((NOW - now) // timedelta(hours=1), 0.0)
        }

    monkeypatch.setattr(suite, "_growth", growth)
    assert report(db)["guard"]["broken"]
    values[42] = 2.9
    assert not report(db)["guard"]["broken"]


def test_a_quiet_day_does_not_end_an_alert(db) -> None:
    for when in history():
        if when > 1:
            add(db, when, 50 if when > 7 else 60)
    found = report(db)
    assert found["growth"]["minutes"] is None
    assert found["guard"]["broken"]
    assert "too few runs" in found["guard"]["summary"]


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"jobs": SHARDS[:3]}, "incomplete"),
        ({"attempt": 2}, "started_again"),
        ({"jobs": []}, "unknown"),
        ({"runner": "big"}, "other_jobs"),
        ({"jobs": [*SHARDS, "Test on Windows"]}, "other_jobs"),
    ],
)
def test_runs_that_are_not_alike_are_left_out_and_counted(db, bad, reason) -> None:
    for when in history():
        add(db, when, 50)
        add(db, when + 0.01, 500, **bad) if int(when * 10) % 2 else None
    found = report(db)
    week = found["weeks"]["2026-03-09"]
    assert week["minutes"] == 50
    assert week["elapsed_minutes"] == pytest.approx(10)
    assert week["left_out"][reason] > 0
    assert sum(week["left_out"].values()) == week["runs"] - week["compared"]
    assert found["guard"]["ratio"] == 0


def test_test_time_medians_exclude_the_same_runs_as_runner_time(db) -> None:
    for n in range(10):
        add(db, 0.1 + n / 100, 50, {"tests.test_a": 100.0})
    for n in range(5):
        add(db, 8.1 + n / 100, 50, {"tests.test_a": 100.0})
    for n in range(6):
        add(
            db,
            8.1 + n / 100,
            100,
            {"tests.test_a": 200.0},
            jobs=[*SHARDS, "Test on Windows"],
        )
    day = report(db)["days"][(NOW - timedelta(days=8)).date().isoformat()]
    assert day["compared"] == 5
    assert day["left_out"]["other_jobs"] == 6
    assert day["minutes"] == 50
    assert day["test_seconds"] == 100


def test_existing_positional_repo_construction_preserves_enabled_guards() -> None:
    repo = Repo("o/r", None, (), (), ("junit-*",), ("slower_tests",))
    assert repo.guards == ("slower_tests",)
    assert repo.junit_jobs == ()
    assert not collect.has_suite(repo)


def test_a_changed_matrix_makes_the_growth_unknown_not_zero(db) -> None:
    for when in history():
        new = when < 5
        add(db, when, 90 if new else 50, runner="big" if new else "ubuntu")
    found = report(db)
    assert found["growth"]["minutes"] is None
    assert found["guard"] is None
    assert "Test (1/4) on big" in found["doubts"]["other_jobs"]
    assert "Test (1/4) on ubuntu" in found["doubts"]["other_jobs"]


def test_a_lost_report_is_not_a_removed_test(db) -> None:
    for when in history():
        lost = when < 3 and int(when * 10) % 2 == 0
        modules = {"tests.test_a": 100.0} | ({} if lost else {"tests.test_b": 100.0})
        add(db, when, 50, modules, reports=3 if lost else 4)
    found = report(db)
    assert found["changes"]["seconds"] == pytest.approx(0)
    assert found["doubts"]["incomplete"] > 0
    assert found["weeks"]["2026-03-16"]["test_runs"]["incomplete"] > 0


@pytest.mark.parametrize(("reports", "change"), [(4, "removed"), (0, "maybe_removed")])
def test_without_proof_of_all_reports_an_absent_file_is_only_maybe_gone(
    db, reports, change
) -> None:
    for when in history():
        modules = {"tests.test_a": 100.0}
        if when > 4:
            modules["tests.test_b"] = 50.0
        add(db, when, 50, modules, reports=reports)
    changes = report(db)["changes"]
    assert changes["by_change"][change] == pytest.approx(-50)
    assert changes["after"]["complete"] == (changes["after"]["runs"] if reports else 0)


def test_the_parts_add_up_and_a_slow_machine_is_not_every_files_fault(db) -> None:
    for when in history():
        late = when < 5
        speed = 1.1 if late else 1.0
        modules = {f"tests.test_{n}": 100.0 * speed for n in range(5)}
        modules["tests.test_slow"] = 40.0 * speed + (30 if late else 0)
        modules["tests.test_gone" if not late else "tests.test_new"] = 20.0
        # A single slow test is part of its file's time and must not count again.
        add(db, when, 50, modules, tests={"tests.test_slow::test_big": 5.0})
    changes = report(db)["changes"]
    assert changes["speed"] == pytest.approx(1.1)
    assert sum(changes["by_change"].values()) == pytest.approx(changes["seconds"])
    files = {row["file"]: row for row in changes["files"]}
    assert not any("::" in name for name in files)
    assert files["tests.test_slow"]["seconds"] == pytest.approx(29.5, abs=0.1)
    assert files["tests.test_0"]["seconds"] == pytest.approx(0, abs=0.01)


@pytest.mark.parametrize(
    ("old", "new", "renamed"),
    [
        ("tests.test_a", "tests.sub.test_a", True),
        ("tests.test_a", "tests.test_b", True),  # the same slow tests in it
        ("tests.test_a", "tests.test_c", False),
        ("tests.api.test_c", "tests.cli.test_c", False),  # the same name, other tests
    ],
)
def test_renames_are_flagged(db, old, new, renamed) -> None:
    for when in history():
        name = old if when > 5 else new
        slow = "test_slow" if name == old or "test_c" not in new else "test_other"
        add(db, when, 50, {name: 1.0}, tests={f"{name}::{slow}": 9.0})
    changes = report(db)["changes"]
    assert changes["renamed"] == ({new: old} if renamed else {})
    assert changes["maybe_renamed"] == {}


@pytest.mark.parametrize(
    ("gone", "added", "maybe"),
    [
        # Unrelated files of one name, and only one of them has a slow test to compare.
        (["tests.api.test_utils"], ["tests.cli.test_utils"], True),
        # Neither has one.
        (["tests.api.test_utils:"], ["tests.cli.test_utils:"], True),
        # Two old files of that name: which one would it be?
        (
            ["tests.api.test_utils", "tests.db.test_utils"],
            ["tests.cli.test_utils"],
            False,
        ),
        (
            ["tests.api.test_utils"],
            ["tests.cli.test_utils", "tests.web.test_utils"],
            False,
        ),
    ],
)
def test_the_same_file_name_alone_is_only_a_maybe_rename(
    db, gone, added, maybe
) -> None:
    """A trailing ':' marks a file with no test slow enough to be kept by name."""
    for when in history():
        modules = {"tests.test_keep": 100.0}
        tests = {}
        for name in gone if when > 5 else added:
            module = name.rstrip(":")
            modules[module] = 20.0
            if not name.endswith(":") and name in gone:
                tests[f"{module}::test_only_here"] = 9.0
        # Each file's fast test is below a second, so it is not kept by name.
        add(db, when, 50, modules, tests=tests)
        db.execute(
            "DELETE FROM test_times WHERE name LIKE '%::test_fast' AND name NOT LIKE "
            "'tests.test_keep::%'"
        )
    changes = report(db)["changes"]
    assert changes["renamed"] == {}
    names = [name.rstrip(":") for name in (*gone, *added)]
    expected = {names[-1]: names[0]} if maybe else {}
    assert changes["maybe_renamed"] == expected
    files = {row["file"]: row for row in changes["files"]}
    for name in names:
        assert "renamed_from" not in files[name] and "renamed" not in files[name]
    if maybe:
        assert files[names[-1]]["maybe_renamed_from"] == names[0]
        assert files[names[0]]["maybe_renamed"] is True
    # A maybe is a note only: the added and removed seconds still make up the change.
    assert sum(changes["by_change"].values()) == pytest.approx(changes["seconds"])
    assert changes["by_change"]["added"] == pytest.approx(20 * len(added))
    # A file's own time holds its slow test too.
    slow = sum(not name.endswith(":") for name in gone)
    assert changes["by_change"]["removed"] == pytest.approx(-20 * len(gone) - 9 * slow)


def test_a_move_does_not_make_the_other_file_of_that_name_certain(db) -> None:
    """Two old files of one name stay two candidates after one of them is paired."""
    for when in history():
        modules = {"tests.test_keep": 100.0}
        tests: dict[str, float] = {}
        if when > 5:
            modules["tests.api.test_utils"] = 20.0
            modules["tests.db.test_utils"] = 20.0
            tests["tests.api.test_utils::test_shared"] = 9.0
            tests["tests.db.test_utils::test_only_db"] = 9.0
        else:
            modules["tests.web.test_utils"] = 20.0
            modules["tests.cli.test_utils"] = 20.0
            tests["tests.web.test_utils::test_shared"] = 9.0
        add(db, when, 50, modules, tests=tests)
        db.execute(
            "DELETE FROM test_times WHERE name LIKE '%::test_fast' AND name NOT LIKE "
            "'tests.test_keep::%'"
        )
    changes = report(db)["changes"]
    assert changes["renamed"] == {"tests.web.test_utils": "tests.api.test_utils"}
    # The slow tests paired api.test_utils, but db.test_utils still had that name, so
    # cli.test_utils is no more surely a rename than it was before the pairing.
    assert changes["maybe_renamed"] == {}


def test_a_file_that_moved_is_not_also_a_maybe_rename_of_another(db) -> None:
    for when in history():
        modules = {"tests.test_keep": 100.0}
        tests: dict[str, float] = {}
        if when > 5:
            modules["tests.api.test_utils"] = 20.0
            tests["tests.api.test_utils::test_shared"] = 9.0
        else:
            modules["tests.test_b"] = 20.0
            modules["tests.cli.test_utils"] = 20.0
            tests["tests.test_b::test_shared"] = 9.0
        add(db, when, 50, modules, tests=tests)
        db.execute(
            "DELETE FROM test_times WHERE name LIKE '%::test_fast' AND name NOT LIKE "
            "'tests.test_keep::%'"
        )
    changes = report(db)["changes"]
    assert changes["renamed"] == {"tests.test_b": "tests.api.test_utils"}
    assert changes["maybe_renamed"] == {}


def test_weeks_without_reports_say_which_days_are_compared(db) -> None:
    for when in history():
        add(db, when, 50, {"tests.test_a": 100.0} if when < 6 else None)
    changes = report(db)["changes"]
    assert changes["before"]["first"] >= github.iso(NOW - timedelta(days=6))
    assert changes["before"]["last"] < changes["after"]["first"]


@pytest.mark.parametrize("error", ["Not Found (HTTP 404)", "HTTP 403", "HTTP 422"])
def test_an_unknown_workflow_version_costs_no_other_data(
    db, monkeypatch, error
) -> None:
    run = add(db, 0.1, 50, jobs=[])
    db.execute("DELETE FROM run_workflow")

    def gh(path: str, *_: str) -> bytes:
        if "/contents/" in path:
            raise github.ApiError(f"gh api {path}: {error}")
        job = {"id": 1, "name": "Test (1/1)", "conclusion": "success", "labels": []}
        job |= dict.fromkeys(["created_at", "started_at", "completed_at"])
        return json.dumps([job | {"runner_name": "r", "run_attempt": 1}]).encode()

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(
        github, "junit_artifacts", lambda *_: {"junit-1": {"a::b": 2.0}}
    )
    collect._read_test_times(db, REPO, github.iso(NOW - timedelta(days=1)), most=5)
    assert db.execute("SELECT tests_read FROM runs").fetchone()[0] == 1
    assert db.execute("SELECT run FROM run_reports").fetchone()[0] == run
    collect._read_suite_jobs(db, REPO, NOW, most=5)
    assert db.execute("SELECT run FROM run_jobs").fetchone()[0] == run
    assert db.execute("SELECT count(*) FROM run_workflow").fetchone()[0] == 0


def test_a_blob_call_the_quota_stopped_is_not_an_unknown_version(
    db, monkeypatch
) -> None:
    """An unasked call is not an answer: the whole read waits for the next pass."""
    run = add(db, 0.1, 50, jobs=[])
    db.execute("DELETE FROM run_workflow")

    def gh(path: str, *_: str) -> bytes:
        if "/contents/" in path:
            raise github.QuotaError(f"gh api {path}: this pass has made its calls")
        job = {"id": 1, "name": "Test (1/1)", "conclusion": "success", "labels": []}
        job |= dict.fromkeys(["created_at", "started_at", "completed_at"])
        return json.dumps([job | {"runner_name": "r", "run_attempt": 1}]).encode()

    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(
        github, "junit_artifacts", lambda *_: {"junit-1": {"a::b": 2.0}}
    )
    collect._read_test_times(db, REPO, github.iso(NOW - timedelta(days=1)), most=5)
    collect._read_suite_jobs(db, REPO, NOW, most=5)
    # Nothing of either read was stored, so both are retried once there are calls.
    assert db.execute("SELECT tests_read FROM runs").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM run_reports").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM run_jobs").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM run_workflow").fetchone()[0] == 0
    # The run itself is still there, unread, so the next pass can read it.
    assert (
        db.execute("SELECT count(*) FROM runs WHERE id = ?", (run,)).fetchone()[0] == 1
    )


def test_the_last_calls_of_a_pass_are_not_spent_on_reports_it_drops(
    db, monkeypatch
) -> None:
    """Reports can expire before the next pass, so none is downloaded in vain."""
    add(db, 0.1, 50, jobs=[])
    downloaded: list[int] = []

    def refused(*_: str) -> str:
        raise github.QuotaError("this pass has made its calls")

    def download(_repo: str, run_id: int, _names: object) -> dict[str, None]:
        downloaded.append(run_id)
        return {}

    monkeypatch.setattr(github, "workflow_blob", refused)
    monkeypatch.setattr(github, "junit_artifacts", download)
    collect._read_test_times(db, REPO, github.iso(NOW - timedelta(days=1)), most=5)
    assert downloaded == []


def test_a_workflow_without_test_reports_is_no_suite(db) -> None:
    """With no workflow named, the lint runs of the queue must not be compared."""
    for when in history():
        add(db, when, 50, {"tests.test_a": 9.0})
        lint = add(db, when, 90 if when < 4 else 5)
        db.execute("UPDATE runs SET workflow = 'lint.yml' WHERE id = ?", (lint,))
    repo = Repo("o/r", junit_artifacts=("junit-*",), junit_jobs=("Test (*",))
    found = suite.suite_growth(db, repo, NOW)
    assert found is not None
    assert list(found) == ["test.yml"]


def test_without_the_jobs_that_write_the_reports_there_is_no_suite(db) -> None:
    for when in history():
        add(db, when, 90 if when < 4 else 50, {"tests.test_a": 9.0})
    repo = Repo("o/r", partial_on_pr=("test.yml",), junit_artifacts=("junit-*",))
    data = measure.report(db, Config((repo,), DEFAULT_LIMITS), NOW)["repos"]["o/r"]
    assert data["suite"] is None
    assert "suite_growth" not in data["guards"]


@pytest.mark.parametrize("edge", ["first", "last"])
def test_one_lost_report_at_an_edge_does_not_rename_half_the_suite(db, edge) -> None:
    times = history(days=10)
    bad = times[0] if edge == "first" else times[-1]
    for when in times:
        modules = {"tests.test_a": 100.0} | (
            {} if when == bad else {"tests.test_b": 100.0}
        )
        add(db, when, 50, modules, reports=0)  # nobody can tell that one was lost
    assert set(report(db)["changes"]["by_change"]) <= {"slower", "faster", "general"}


class FakeGh:
    """GitHub behind ``gh api``, counting every call on one hourly quota.

    Each run has a matrix of 250 jobs, so each jobs listing takes three pages.
    """

    JOBS = 250

    def __init__(self, quota: int, others: int = 0) -> None:
        self.quota = quota
        #: Calls someone else on the account makes while the reports are downloaded.
        self.others = others
        self.made = 0
        self.asked: list[str] = []
        self.lock = threading.Lock()
        self.runs: list[dict[str, Any]] = []

    @property
    def left(self) -> int:
        return self.quota - self.made

    def api_run(self, run_id: int, created: datetime, conclusion: str) -> dict:
        return {
            "id": run_id,
            "path": ".github/workflows/test.yml",
            "event": "merge_group",
            "head_branch": f"gh-readonly-queue/master/pr-{run_id}-abc",
            "head_sha": "sha",
            "status": "completed",
            "conclusion": conclusion,
            "run_attempt": 1,
            "created_at": github.iso(created),
            "updated_at": github.iso(created + timedelta(minutes=10)),
            "tree": "tree",
            "head_repo": "o/r",
        }

    def jobs(self, run_id: int, page: int) -> list[dict[str, Any]]:
        failed = any(
            r["id"] == run_id and r["conclusion"] != "success" for r in self.runs
        )
        when = github.iso(NOW - timedelta(hours=1))
        return [
            {
                "id": run_id * 1000 + n,
                "name": f"Test ({n + 1}/{self.JOBS})",
                "conclusion": "failure" if failed and n < 3 else "success",
                "created_at": when,
                "started_at": when,
                "completed_at": github.iso(NOW - timedelta(minutes=50)),
                "runner_name": "r",
                "run_attempt": 1,
                "labels": ["ubuntu"],
            }
            for n in range((page - 1) * 100, min(page * 100, self.JOBS))
        ]

    def answer(self, path: str, args: list[str]) -> bytes:
        query = dict(
            part.split("=", 1) for part in path.partition("?")[2].split("&") if part
        )
        if path == "repos/o/r" and "-i" in args:
            return f"HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: {self.left}\r\n\r\n{{}}".encode()
        if path == "repos/o/r":
            return b"master\n"
        if path == "graphql":
            page = {"pageInfo": {"hasNextPage": False}, "nodes": []}
            return json.dumps({"data": {"repository": {"pullRequests": page}}}).encode()
        if path.startswith("repos/o/r/actions/runs?"):
            start, end = query["created"].split("..")
            found = [r for r in self.runs if start <= r["created_at"] < end]
            return json.dumps({"total": len(found), "runs": found}).encode()
        if match := re.fullmatch(r"repos/o/r/actions/runs/(\d+)/jobs\?.*", path):
            return json.dumps(self.jobs(int(match[1]), int(query["page"]))).encode()
        if re.fullmatch(r"repos/o/r/actions/jobs/\d+/logs", path):
            return b"2026-03-20T10:00:00Z FAILED tests/test_a.py::test_x - assert 0\n"
        if match := re.fullmatch(r"repos/o/r/actions/runs/(\d+)/artifacts\?.*", path):
            run = int(match[1])
            names = [
                {"id": run * 10 + n, "name": f"junit-{n}", "expired": False}
                for n in (1, 2)
            ]
            return json.dumps(names).encode()
        if re.fullmatch(r"repos/o/r/actions/artifacts/\d+/zip", path):
            self.made += self.others  # someone else uses the account meanwhile
            self.others = 0
            blob = io.BytesIO()
            with zipfile.ZipFile(blob, "w") as archive:
                archive.writestr(
                    "junit.xml",
                    '<testsuite><testcase classname="tests.test_a" name="test_y" '
                    'time="3"/></testsuite>',
                )
            return blob.getvalue()
        if "/contents/.github/workflows/" in path:
            return b"blob\n"
        raise AssertionError(f"unexpected call {path} {args}")

    def __call__(self, command: list[str], **_: Any) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        path, *args = command[2:]
        with self.lock:
            self.made += 1
            self.asked.append(path)
            if path.endswith("/contents/.github/ci-budget.json"):
                return subprocess.CompletedProcess(
                    command, 1, b"", b"HTTP 404: Not Found"
                )
            return subprocess.CompletedProcess(command, 0, self.answer(path, args), b"")


@pytest.mark.parametrize("others", [0, 20])
def test_a_whole_pass_leaves_the_reserve_and_reads_what_would_be_lost_first(
    db, monkeypatch, others
) -> None:
    """A long backfill, large job matrices, failure logs and reports, at a low quota."""
    gh = FakeGh(collect.CALLS_RESERVED + 60, others)
    # In the last hour: a failure the guards need and a run whose reports expire soon.
    gh.runs = [
        gh.api_run(1, NOW - timedelta(minutes=30), "failure"),
        gh.api_run(2, NOW - timedelta(minutes=20), "success"),
    ]
    # Four weeks of full runs whose jobs were never read.
    old = [
        gh.api_run(100 + n, NOW - timedelta(days=2 + n / 3), "success")
        for n in range(78)
    ]
    collect.store_runs(db, "o/r", old)
    monkeypatch.setattr(github.subprocess, "run", gh)
    collect.collect(db, REPO, NOW, timedelta(hours=1), 40)

    assert gh.left >= collect.CALLS_RESERVED
    # The failure was read with its logs, and the reports of the fresh run are kept.
    assert (
        db.execute(
            "SELECT count(DISTINCT test) FROM failures WHERE run = 1"
        ).fetchone()[0]
        == 1
    )
    assert db.execute("SELECT tests_read FROM runs WHERE id = 2").fetchone()[0] == 1
    assert db.execute(
        "SELECT seconds FROM test_times WHERE run = 2 AND name = 'tests.test_a'"
    ).fetchone()[0] == pytest.approx(6)
    # The backfill got what was left, and the rest waits for the next pass.
    backfilled = db.execute(
        "SELECT count(DISTINCT run) FROM run_jobs WHERE run >= 100"
    ).fetchone()[0]
    assert 0 < backfilled < len(old)
    # Reads cut off by the bound leave nothing half stored.
    assert (
        db.execute(
            "SELECT count(*) FROM runs WHERE minutes IS NOT NULL AND id NOT IN "
            "(SELECT run FROM run_jobs)"
        ).fetchone()[0]
        == 0
    )


def test_a_broken_budget_file_fails_the_pass_only_after_the_reads(
    db, monkeypatch
) -> None:
    gh = FakeGh(collect.CALLS_RESERVED + 5000)
    gh.runs = [gh.api_run(1, NOW - timedelta(minutes=30), "failure")]
    monkeypatch.setattr(github.subprocess, "run", gh)

    def broken(repo: str) -> None:
        raise github.ApiError(f"{repo}: .github/ci-budget.json is not valid")

    monkeypatch.setattr(github, "budget", broken)
    with pytest.raises(github.ApiError, match="ci-budget.json"):
        collect.collect(db, REPO, NOW, timedelta(hours=1), 40)
    assert db.execute("SELECT count(*) FROM failures WHERE run = 1").fetchone()[0] == 1


def test_a_pass_with_no_calls_left_stops_at_the_budget_read(db, monkeypatch) -> None:
    """It says it has no calls left, and the reads that would only warn never start."""
    gh = FakeGh(collect.CALLS_RESERVED + 5000)
    gh.runs = [gh.api_run(1, NOW - timedelta(minutes=30), "failure")]
    monkeypatch.setattr(github.subprocess, "run", gh)

    def refused(repo: str) -> None:
        raise github.QuotaError(f"{repo}: only 2 API calls left this hour")

    monkeypatch.setattr(github, "budget", refused)
    with pytest.raises(github.QuotaError, match="only 2 API calls left"):
        collect.collect(db, REPO, NOW, timedelta(hours=1), 40)
    # It stops there: the reads that would only warn and store nothing don't start.
    assert not [path for path in gh.asked if "/jobs?" in path]


def test_a_quota_error_at_the_budget_read_is_not_a_missing_budget_file(
    db, monkeypatch
) -> None:
    """``gh`` words a missing file "HTTP 404"; the quota error names 404 calls made."""
    db.execute("INSERT INTO budgets VALUES (?, ?)", (REPO.name, 12.5))

    def gh(command: list[str], **_: Any) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        if command[2].endswith("/contents/.github/ci-budget.json"):
            return subprocess.CompletedProcess(command, 1, b"", b"HTTP 404: Not Found")
        return subprocess.CompletedProcess(command, 0, b"{}", b"")

    def spent(*_: Any):
        # The reads before the budget file use the whole allowance, so the budget read
        # is the call the pass may no longer make, and its 404th call is what it says.
        for call in range(404):
            github._gh(f"repos/{REPO.name}/rate_limit?n={call}")
        return iter(())

    monkeypatch.setattr(github.subprocess, "run", gh)
    monkeypatch.setattr(github, "calls_left", lambda *_: collect.CALLS_RESERVED + 404)
    monkeypatch.setattr(github, "default_branch", lambda *_: "master")
    monkeypatch.setattr(github, "pull_requests", spent)
    monkeypatch.setattr(github, "runs", lambda *_: [])

    with pytest.raises(github.QuotaError, match="404 calls"):
        collect.collect(db, REPO, NOW, timedelta(hours=1), 40)
    # The repository's own budget is still there: an unasked call is not a gone file.
    assert (
        db.execute(
            "SELECT minutes FROM budgets WHERE repo = ?", (REPO.name,)
        ).fetchone()[0]
        == 12.5
    )


def test_with_enough_quota_the_sample_and_the_backfill_are_read(
    db, monkeypatch
) -> None:
    gh = FakeGh(collect.CALLS_RESERVED + 5000)
    gh.runs = [gh.api_run(2, NOW - timedelta(minutes=20), "success")]
    old = [
        gh.api_run(100 + n, NOW - timedelta(days=2 + n), "success") for n in range(5)
    ]
    collect.store_runs(db, "o/r", old)
    monkeypatch.setattr(github.subprocess, "run", gh)
    collect.collect(db, REPO, NOW, timedelta(hours=1), 40)
    assert db.execute("SELECT count(DISTINCT run) FROM run_jobs").fetchone()[0] == 6
    # Each listing of 250 jobs took its three pages.
    assert sum("/jobs?" in path for path in gh.asked) == 18


def test_a_run_the_pass_already_tried_costs_the_sample_no_slot(db, monkeypatch) -> None:
    """A read cut off by quota must not spend a job-read slot it never used."""
    for n in range(5):  # one day, the biggest group, all of it tried before
        add(db, 0.2 + n / 100, 50, jobs=[])
    other = add(db, 2.5, 50, jobs=[])  # its own, older day
    db.execute("UPDATE runs SET minutes = NULL")  # none of them is read yet
    asked: list[int] = []

    def jobs(repo: str, run_id: int, latest: bool = False) -> list[dict[str, Any]]:
        asked.append(run_id)
        when = "2026-03-01T10:00:00Z"
        return [
            {
                "id": 1,
                "name": "Test (1/1)",
                "labels": ["ubuntu"],
                "conclusion": "success",
                "run_attempt": 1,
                "runner_name": "r",
                "created_at": when,
                "started_at": when,
                "completed_at": "2026-03-01T10:07:00Z",
            }
        ]

    monkeypatch.setattr(github, "jobs", jobs)
    monkeypatch.setattr(github, "workflow_blob", lambda *_: "abc")
    collect._read_jobs(
        db, REPO, github.iso(NOW - timedelta(days=4)), 1, tried={1, 2, 3, 4, 5}
    )
    assert asked == [other]


def test_a_run_read_earlier_is_evidence_even_when_it_is_not_picked_again(db) -> None:
    """A run of this pass's first read counts for its day, as any other reading."""
    alone = add(db, 0.2, 50, jobs=[])  # a day of its own, one run
    pair = [add(db, 1.2, 50, jobs=[]) for _ in range(2)]  # another day, two runs
    read = add(db, 1.2, 50, jobs=[])  # this pass read it, so it is not picked again
    db.execute("UPDATE runs SET minutes = NULL WHERE id IN (?, ?, ?)", (alone, *pair))
    picked = collect.pick_sample(
        db, "o/r", github.iso(NOW - timedelta(days=4)), 1, random.Random(1), {read}
    )
    # The day of two still has one reading next to its unread pair, so the lone day
    # comes first. Were the read run struck out entirely, the pair would win.
    assert picked == [alone]
    # The read run is a reading, never an unread candidate taking a slot from the pair.
    again = collect.pick_sample(
        db, "o/r", github.iso(NOW - timedelta(days=4)), 5, random.Random(1), set()
    )
    assert read not in again
    assert set(pair) <= set(again)


def test_a_day_with_few_read_runs_is_filled_first(db, monkeypatch) -> None:
    for day in (1.5, 20.5):
        for n in range(4):
            add(db, day + n / 100, 50, jobs=SHARDS if day < 2 else [])
    asked: list[int] = []

    def jobs(repo: str, run_id: int) -> list[dict[str, Any]]:
        asked.append(run_id)
        when = "2026-03-01T10:00:00Z"
        return [
            {
                "id": 1,
                "name": "Test (1/1)",
                "labels": ["ubuntu"],
                "conclusion": "success",
                "run_attempt": 1,
                "runner_name": "r",
                "created_at": when,
                "started_at": when,
                "completed_at": "2026-03-01T10:07:00Z",
            }
        ]

    monkeypatch.setattr(github, "jobs", jobs)
    monkeypatch.setattr(github, "workflow_blob", lambda *_: "abc")
    collect._read_suite_jobs(db, REPO, NOW, most=3)
    assert len(asked) == 3 and min(asked) > 4  # the day of weeks ago had none
    collect._read_suite_jobs(db, REPO, NOW, most=3)
    assert len(set(asked)) == len(asked) == 4
    minutes = db.execute("SELECT minutes FROM runs WHERE id > 4").fetchall()
    assert [row[0] for row in minutes] == [7] * 4

"""How long a push waits for CI, with made-up pull requests."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from gptme_ci_ledger import collect, github
from gptme_ci_ledger.config import Repo
from gptme_ci_ledger.latency import latency
from gptme_ci_ledger.store import connect

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
T0 = NOW - timedelta(days=1)
REPO = Repo("o/r", required=("lint.yml", "test.yml"))


def at(minutes: float) -> str:
    return github.iso(T0 + timedelta(minutes=minutes))


class Repository:
    """Stores what GitHub would list, through the real collection code."""

    def __init__(self) -> None:
        self.db: sqlite3.Connection = connect(":memory:")
        self.runs = 0

    def pr(
        self,
        merged: float | None = None,
        queue: list[tuple[float, str | None]] | None = None,
        approved: list[tuple[float, str]] | None = None,
        ready: float | None = None,
        forced: list[tuple[float, str | None]] | None = None,
    ) -> None:
        """Pull request 1. A queue entry with a reason is one that left the queue."""
        drafts = [{"__typename": "ReadyForReviewEvent", "createdAt": at(ready or 0)}]
        node: dict[str, Any] = {
            "number": 1,
            "isDraft": False,
            "createdAt": at(-1),
            "mergedAt": None if merged is None else at(merged),
            "headRefName": "b",
            "headRepository": {"nameWithOwner": "o/r"},
            "timelineItems": {"nodes": drafts if ready else []},
            "queue": {
                "nodes": [
                    {
                        "__typename": f"{'Removed' if why else 'Added'}"
                        f"{'From' if why else 'To'}MergeQueueEvent",
                        "createdAt": at(when),
                        "reason": why,
                    }
                    for when, why in queue or []
                ]
            },
            "forces": {
                "nodes": [
                    {
                        "createdAt": at(when),
                        "afterCommit": {"oid": sha} if sha else None,
                    }
                    for when, sha in forced or []
                ]
            },
            "reviews": {
                "nodes": [
                    {"submittedAt": at(when), "commit": {"oid": sha}}
                    for when, sha in approved or []
                ]
            },
        }
        collect.store_prs(self.db, "o/r", [node])

    def run(
        self,
        sha: str,
        start: float,
        end: float | None,
        conclusion: str = "success",
        workflow: str = "test.yml",
        attempt: int = 1,
        id: int | None = None,
        status: str = "in_progress",
    ) -> int:
        if id is None:
            self.runs += 1
            id = self.runs
        run = {
            "id": id,
            "path": f".github/workflows/{workflow}",
            "event": "pull_request",
            "head_branch": "b",
            "head_sha": sha,
            "head_repo": "o/r",
            "tree": sha,
            "status": status if end is None else "completed",
            "conclusion": None if end is None else conclusion,
            "run_attempt": attempt,
            "created_at": at(start),
            "updated_at": at(start if end is None else end),
        }
        collect.store_runs(self.db, "o/r", [run])
        return id

    def green(self, sha: str, start: float, end: float) -> None:
        self.run(sha, start, start + 1, workflow="lint.yml")
        self.run(sha, start, end)

    def report(self) -> dict[str, Any]:
        found = latency(self.db, REPO, NOW)
        assert found is not None
        return found


@pytest.fixture
def repo() -> Repository:
    return Repository()


def ends(report: dict[str, Any]) -> dict[str, int]:
    return {name: count for name, count in report["ends"].items() if count}


def test_green_is_when_the_last_required_workflow_passed(repo) -> None:
    repo.pr()
    repo.run("a", 0, 3, workflow="lint.yml")
    repo.run("a", 0, 20)
    repo.run("a", 0, 90, workflow="docs.yml")  # not required
    report = repo.report()
    assert ends(report) == {"green": 1}
    assert report["push_to_green"]["p50"] == 20


def test_one_missing_required_workflow_is_not_green(repo) -> None:
    repo.pr()
    repo.run("a", 0, 20)
    assert ends(repo.report()) == {"incomplete": 1}


def test_a_skipped_workflow_is_not_a_pass(repo) -> None:
    repo.pr(ready=60)
    repo.run("a", 0, 2, workflow="lint.yml")
    repo.run("a", 0, 0, conclusion="skipped")
    # The observed ready event makes this incomplete even without a new run yet.
    assert ends(repo.report()) == {"incomplete": 1}
    repo.run("a", 60, 75)  # marked ready: the long checks run
    report = repo.report()
    assert ends(report) == {"green": 1}
    assert report["push_to_green"]["p50"] == 75
    assert report["ready_to_green"]["p50"] == 15


def test_a_new_push_ends_the_wait_and_the_old_green_and_approval(repo) -> None:
    repo.pr(merged=60, queue=[(50, None)], approved=[(5, "a")])
    repo.green("a", 0, 30)
    repo.green("b", 10, 40)  # pushed before "a" was green
    report = repo.report()
    assert ends(report) == {"green": 1, "superseded": 1}
    assert report["push_to_green"]["p50"] == 30
    merge = report["merge"]
    assert merge["approval_to_merge"]["count"] == 0
    assert merge["missing"] == {"stale_approval": 1}
    assert merge["green_to_queue"]["p50"] == 10
    assert merge["queue_to_merge"]["p50"] == 10


@pytest.mark.parametrize("returns", [1, 2])
def test_force_push_back_to_an_earlier_commit_is_a_separate_wait(repo, returns):
    forced = [(20, "a")] if returns == 1 else [(20, "a"), (40, "a")]
    repo.pr(forced=[(-5, None), *forced])  # a deleted target is unavailable
    # A later page no longer lists these events; ones already read are retained.
    repo.pr(merged=80, queue=[(70, None)], approved=[(65, "a")])
    repo.green("a", 0, 25)  # superseded before it passed
    repo.green("b", 10, 35)
    repo.green("a", 20, 45)
    if returns == 2:
        repo.green("c", 30, 55)
        repo.green("a", 40, 60)
    report = repo.report()
    assert report["pushes"] == 2 * returns + 1
    assert ends(report) == {"green": 1, "superseded": 2 * returns}
    assert report["push_to_green"]["p50"] == (25 if returns == 1 else 20)
    assert report["merge"]["approval_to_merge"]["p50"] == 15
    assert report["merge"]["green_to_queue"]["p50"] == (25 if returns == 1 else 10)
    assert report["merge"]["missing"] == {}


def test_a_late_workflow_on_an_old_commit_is_not_a_force_push(repo):
    repo.pr(merged=60, queue=[(50, None)], approved=[(45, "b")])
    repo.green("a", 0, 25)
    repo.green("b", 10, 40)
    repo.run("a", 20, 30)  # delayed workflow: no head change in the timeline
    report = repo.report()
    assert report["pushes"] == 2
    assert ends(report) == {"green": 1, "superseded": 1}
    assert report["merge"]["approval_to_merge"]["p50"] == 15
    assert report["merge"]["green_to_queue"]["p50"] == 10


def test_the_last_approval_of_the_merged_commit_starts_the_clock(repo) -> None:
    repo.pr(merged=60, queue=[(50, None)], approved=[(20, "a"), (45, "a"), (70, "a")])
    repo.green("a", 0, 30)
    assert repo.report()["merge"]["approval_to_merge"]["p50"] == 15


def test_time_in_the_queue_counts_from_the_first_entry(repo) -> None:
    repo.pr(merged=90, queue=[(40, None), (55, "failed_checks"), (70, None)])
    repo.green("a", 0, 30)
    merge = repo.report()["merge"]
    assert merge["queue_to_merge"]["p50"] == 50
    assert merge["queued_again"] == 1
    assert merge["missing"] == {"never_approved": 1}


def test_a_retry_keeps_the_first_failure(repo) -> None:
    repo.pr()
    repo.run("a", 0, 1, workflow="lint.yml")
    run = repo.run("a", 0, 12, conclusion="failure")
    repo.run("a", 0, 40, attempt=2, id=run)
    report = repo.report()
    assert ends(report) == {"green": 1}
    assert report["push_to_green"]["p50"] == 40
    assert report["push_to_failure"]["passed_unchanged"]["p50"] == 12
    assert report["lost_attempts"] == 0


def test_an_attempt_nobody_saw_is_counted_as_lost(repo) -> None:
    repo.pr()
    repo.run("a", 0, 1, workflow="lint.yml")
    repo.run("a", 0, 40, attempt=2)
    report = repo.report()
    assert report["lost_attempts"] == 1
    assert all(kind["count"] == 0 for kind in report["push_to_failure"].values())


@pytest.mark.parametrize("status", ["queued", "in_progress"])
@pytest.mark.parametrize(
    ("attempt", "recorded", "lost"),
    [(1, (), 0), (2, (1,), 0), (3, (1, 2), 0), (2, (), 1), (3, (1,), 1)],
)
def test_only_missing_finished_attempts_are_lost(repo, status, attempt, recorded, lost):
    repo.pr()
    run = repo.run("a", 0, None, status=status)
    for number in recorded:
        repo.run("a", 0, number * 5, conclusion="failure", attempt=number, id=run)
    repo.run("a", 0, None, attempt=attempt, id=run, status=status)
    report = repo.report()
    # A recorded failure remains an observed outcome while its retry is pending.
    assert ends(report) == {"failed" if recorded else "running": 1}
    assert report["lost_attempts"] == lost


def test_a_failure_says_what_came_of_it(repo) -> None:
    repo.pr()
    repo.run("a", 0, 12, conclusion="failure")
    assert repo.report()["push_to_failure"]["unknown"]["p50"] == 12
    repo.green("b", 30, 50)
    report = repo.report()
    assert ends(report) == {"failed": 1, "green": 1}
    assert report["push_to_failure"]["fixed_by_push"]["p50"] == 12
    assert report["push_to_failure"]["unknown"]["count"] == 0


def test_the_failed_job_ends_before_its_run(repo) -> None:
    repo.pr()
    run = repo.run("a", 0, 12, conclusion="failure")
    job = {
        "id": 1,
        "name": "Test",
        "labels": ["ubuntu-latest"],
        "conclusion": "failure",
        "run_attempt": 1,
        "created_at": at(1),
        "started_at": at(3),
        "runner_name": "r",
        "completed_at": at(7),
    }
    collect.store_jobs(repo.db, "o/r", run, [job])
    report = repo.report()
    assert report["push_to_failure"]["unknown"]["p50"] == 7
    assert report["runner_wait"]["p50"] == 2


def test_a_failure_after_the_next_push_is_nobodys_wait(repo) -> None:
    repo.pr()
    repo.run("a", 0, 12, conclusion="failure")
    repo.green("b", 10, 30)
    report = repo.report()
    assert ends(report) == {"green": 1, "superseded": 1}
    assert all(kind["count"] == 0 for kind in report["push_to_failure"].values())


def test_ready_is_when_it_was_marked_not_when_a_run_started(repo) -> None:
    repo.pr(ready=60)
    repo.run("a", 0, 2, workflow="lint.yml")
    repo.run("a", 65, 80)  # five minutes late
    assert repo.report()["ready_to_green"]["p50"] == 20


@pytest.mark.parametrize("green_at", [20, 60, 80])
@pytest.mark.parametrize("ready_workflow", ["docs.yml", "test.yml"])
def test_draft_success_has_no_negative_ready_wait(repo, green_at, ready_workflow):
    repo.pr(ready=60)
    repo.green("a", 0, green_at)
    # A ready_for_review run can be unrelated to the required checks, or rerun one.
    repo.run("a", 60, 90, workflow=ready_workflow)
    report = repo.report()
    assert report["push_to_green"]["p50"] == green_at
    assert report["ready_to_green"]["count"] == 1
    assert report["ready_to_green"]["p50"] == max(0, green_at - 60)


@pytest.mark.parametrize("late_workflow", ["docs.yml", "test.yml"])
def test_a_late_run_on_a_replaced_draft_keeps_no_readiness(repo, late_workflow):
    repo.pr(ready=60)
    repo.green("a", 0, 20)  # a draft
    repo.run("b", 30, 31, workflow="lint.yml")  # replaced while still a draft
    repo.run("b", 60, 75)  # marked ready: the long checks run
    repo.run("a", 65, 70, workflow=late_workflow)  # delayed, on the old commit
    report = repo.report()
    assert ends(report) == {"green": 2}
    assert report["push_to_green"]["count"] == 2
    # Only "b" was ever ready, and it waited 15 minutes after that.
    assert report["ready_to_green"]["count"] == 1
    assert report["ready_to_green"]["p50"] == 15


@pytest.mark.parametrize("replaced", [False, True])
def test_readiness_without_another_run_still_counts(repo, replaced) -> None:
    repo.pr(ready=40)
    repo.green("a", 0, 20)
    if replaced:
        repo.green("b", 50, 70)
    report = repo.report()
    assert report["ready_to_green"]["count"] == 1 + replaced
    assert report["ready_to_green"]["p50"] == (10 if replaced else 0)


def failed_job(id: int, end: float, attempt: int = 1) -> dict[str, Any]:
    return {
        "id": id,
        "name": "Test",
        "labels": ["ubuntu-latest"],
        "conclusion": "failure",
        "run_attempt": attempt,
        "created_at": at(end - 2),
        "started_at": at(end - 1),
        "runner_name": "r",
        "completed_at": at(end),
    }


@pytest.mark.parametrize("conclusion", ["success", "cancelled", None])
def test_failed_job_does_not_make_its_workflow_fail(repo, conclusion):
    repo.pr()
    run = repo.run("a", 0, None if conclusion is None else 30, conclusion)
    collect.store_jobs(repo.db, "o/r", run, [failed_job(1, 8)])
    repo.run("a", 0, 5, workflow="lint.yml")
    failures = repo.report()["push_to_failure"]
    assert all(result["count"] == 0 for result in failures.values())


def test_failed_job_from_successful_attempt_does_not_time_a_later_failure(repo):
    repo.pr()
    run = repo.run("a", 0, 10)
    allowed = failed_job(1, 8)
    collect.store_jobs(repo.db, "o/r", run, [allowed])
    # The rerun's actual failure is later than attempt one's continue-on-error job.
    repo.run("a", 0, 30, "failure", id=run, attempt=2)
    collect.store_jobs(repo.db, "o/r", run, [allowed, failed_job(2, 28, attempt=2)])
    assert repo.report()["push_to_failure"]["unknown"]["p50"] == 28


@pytest.mark.parametrize("read_jobs", [False, True])
def test_failed_attempt_still_counts_after_a_successful_rerun(repo, read_jobs):
    repo.pr()
    run = repo.run("a", 0, 15, "failure")
    if read_jobs:
        collect.store_jobs(repo.db, "o/r", run, [failed_job(1, 8)])
    repo.run("a", 0, 30, id=run, attempt=2)
    failure = repo.report()["push_to_failure"]["passed_unchanged"]
    assert failure["count"] == 1
    assert failure["p50"] == (8 if read_jobs else 15)


@pytest.mark.parametrize("rerun_end", [None, 30])
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped"])
def test_first_green_survives_a_running_or_failed_rerun(repo, rerun_end, conclusion):
    repo.pr()
    repo.run("a", 0, 1, workflow="lint.yml")
    run = repo.run("a", 0, 10)
    repo.run("a", 0, rerun_end, conclusion, id=run, attempt=2)
    report = repo.report()
    assert ends(report) == {"green": 1}
    assert report["push_to_green"]["p50"] == 10


def test_a_workflow_failing_on_rerun_is_not_green_until_it_passes_again(repo):
    repo.pr()
    lint = repo.run("a", 0, 1, workflow="lint.yml")
    repo.run("a", 2, 5, "failure", workflow="lint.yml", id=lint, attempt=2)
    repo.run("a", 0, 10)  # the other required workflow passes while lint fails
    report = repo.report()
    assert report["push_to_green"]["count"] == 0
    assert ends(report) == {"failed": 1}
    repo.run("a", 12, 20, workflow="lint.yml", id=lint, attempt=3)
    report = repo.report()
    assert ends(report) == {"green": 1}
    assert report["push_to_green"]["p50"] == 20


def test_a_rerun_failing_after_both_passed_keeps_the_first_green(repo):
    repo.pr()
    lint = repo.run("a", 0, 1, workflow="lint.yml")
    repo.run("a", 0, 10)
    repo.run("a", 12, 15, "failure", workflow="lint.yml", id=lint, attempt=2)
    assert repo.report()["push_to_green"]["p50"] == 10


@pytest.mark.parametrize("same_run", [False, True])
def test_success_before_failure_is_not_recovery(repo, same_run):
    repo.pr()
    run = repo.run("a", 0, 10)
    repo.run(
        "a",
        0 if same_run else 20,
        30,
        "failure",
        id=run if same_run else None,
        attempt=2 if same_run else 1,
    )
    report = repo.report()["push_to_failure"]
    assert report["unknown"]["count"] == 1
    assert report["passed_unchanged"]["count"] == 0
    repo.run(
        "a",
        0 if same_run else 40,
        50,
        id=run if same_run else None,
        attempt=3 if same_run else 1,
    )
    report = repo.report()["push_to_failure"]
    assert report["unknown"]["count"] == 0
    assert report["passed_unchanged"]["count"] == 1


def test_ready_event_without_a_new_run_counts_the_zero_wait(repo):
    repo.pr(ready=60)
    repo.green("a", 0, 20)
    report = repo.report()
    assert report["ready_to_green"]["count"] == 1
    assert report["ready_to_green"]["p50"] == 0


def test_readiness_does_not_apply_to_a_superseded_draft(repo):
    repo.pr(ready=60)
    repo.green("a", 0, 20)
    repo.green("b", 30, 50)
    report = repo.report()
    assert report["ready_to_green"]["count"] == 1
    assert report["ready_to_green"]["p50"] == 0


def test_a_skipped_retry_keeps_the_recorded_failure(repo):
    repo.pr()
    run = repo.run("a", 0, 12, "failure")
    repo.run("a", 0, 30, "skipped", id=run, attempt=2)
    report = repo.report()
    assert ends(report) == {"failed": 1}
    assert report["push_to_failure"]["unknown"]["p50"] == 12
    assert report["lost_attempts"] == 0


def test_a_failed_job_before_replacement_ends_the_wait(repo):
    repo.pr()
    run = repo.run("a", 0, 12, "failure")
    collect.store_jobs(repo.db, "o/r", run, [failed_job(1, 7)])
    repo.green("b", 10, 30)
    report = repo.report()
    assert ends(report) == {"failed": 1, "green": 1}
    assert report["push_to_failure"]["fixed_by_push"]["p50"] == 7


@pytest.mark.parametrize(
    ("retry_at", "expected"), [(25, "passed_unchanged"), (50, "fixed_by_push")]
)
def test_the_first_recovery_decides_how_a_failure_was_fixed(repo, retry_at, expected):
    repo.pr()
    run = repo.run("a", 0, 12, "failure")
    repo.green("b", 20, 30)
    repo.run("a", 0, retry_at, id=run, attempt=2)
    failure = repo.report()["push_to_failure"]
    assert failure[expected]["count"] == 1
    assert sum(result["count"] for result in failure.values()) == 1


def test_a_job_listed_again_by_a_partial_rerun_waited_once(repo) -> None:
    repo.pr()
    run = repo.run("a", 0, 12)
    job = {
        "name": "Test",
        "labels": ["ubuntu-latest"],
        "conclusion": "success",
        "created_at": at(1),
        "started_at": at(3),
        "runner_name": "r",
        "completed_at": at(7),
    }
    # GitHub lists the copy with the time of the rerun as its creation time.
    copy = {"run_attempt": 2, "created_at": at(30)}
    collect.store_jobs(
        repo.db,
        "o/r",
        run,
        [
            job | {"id": 1, "run_attempt": 1},
            job | {"id": 2, "run_attempt": 2},
            job | {"id": 3} | copy,
        ],
    )
    assert repo.report()["runner_wait"]["count"] == 1


def test_same_named_jobs_of_one_attempt_each_waited(repo) -> None:
    repo.pr()
    run = repo.run("a", 0, 20)
    job = {
        "name": "Test",
        "labels": ["ubuntu-latest"],
        "conclusion": "success",
        "run_attempt": 1,
        "created_at": at(1),
        "started_at": at(3),
        "runner_name": "r",
        "completed_at": at(7),
    }
    first = [job | {"id": 1}, job | {"id": 2}, job | {"id": 3, "started_at": at(11)}]
    collect.store_jobs(repo.db, "o/r", run, first)
    wait = repo.report()["runner_wait"]
    assert wait["count"] == 3
    assert wait["mean"] == pytest.approx(14 / 3)
    # Listed again under a later attempt with the same times, they waited once each.
    # (GitHub's copies have a later creation time; `started >= created` drops those.)
    again = [
        execution | {"id": 10 + i, "run_attempt": 2}
        for i, execution in enumerate(first)
    ]
    collect.store_jobs(repo.db, "o/r", run, first + again)
    wait = repo.report()["runner_wait"]
    assert wait["count"] == 3
    assert wait["mean"] == pytest.approx(14 / 3)


def test_a_dismissed_approval_no_longer_counts(repo) -> None:
    repo.pr(approved=[(20, "a")])
    repo.green("a", 0, 30)
    repo.pr(merged=60, queue=[(50, None)])
    assert repo.report()["merge"]["missing"] == {"never_approved": 1}


def test_open_pull_requests_and_unfinished_runs_stay_visible(repo) -> None:
    repo.pr(approved=[(5, "a")])
    repo.run("a", 0, 1, workflow="lint.yml")
    repo.run("a", 0, None)
    report = repo.report()
    assert ends(report) == {"running": 1}
    assert report["push_to_green"]["count"] == 0
    assert report["push_to_green"]["p50"] is None
    assert report["merge"]["merged"] == 0


def test_a_push_replaced_while_a_draft_never_asked_for_the_long_checks(repo) -> None:
    repo.pr(ready=500)
    repo.run("a", 0, 2, workflow="lint.yml")
    repo.run("b", 10, 12, workflow="lint.yml")
    assert ends(repo.report()) == {"incomplete": 1, "superseded_draft": 1}


def test_a_timeline_nobody_read_is_not_a_missing_approval(repo) -> None:
    repo.pr(merged=60)
    repo.green("a", 0, 30)
    repo.db.execute("DELETE FROM pr_events")
    assert repo.report()["merge"]["missing"] == {"timeline_not_read": 1}


def test_weeks_are_kept_apart(repo) -> None:
    repo.pr()
    repo.green("a", 0, 30)
    repo.green("old", -8 * 1440, -8 * 1440 + 10)
    repo.db.execute("UPDATE prs SET created = ?", (at(-9 * 1440),))
    repo.db.execute("UPDATE runs SET pr = 1, stage = 'pr'")
    report = repo.report()
    assert report["push_to_green"]["p50"] == 30
    assert report["previous_week"]["push_to_green"]["p50"] == 10


def test_not_measured_without_required_workflows(repo) -> None:
    assert latency(repo.db, Repo("o/r"), NOW) is None

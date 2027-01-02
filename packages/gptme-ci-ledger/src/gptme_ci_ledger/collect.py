"""Fill the ledger from GitHub.

Listing runs is cheap (100 per call), reading a run's jobs is one call each. So
every run is listed, and only a sample is read, spread over the kinds of runs
that cost most. Failures that a guard needs are always read.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, TypeVar

from . import github
from .config import Repo

THREADS = 6
#: The API quota is shared with everything else on the account: leave this much.
CALLS_RESERVED = 1500
#: Runs are listed again this long, so that late ones get their result.
LOOKBACK = timedelta(hours=12)
#: After this, a run without a result is lost.
GIVE_UP = timedelta(days=2)
SAMPLE_WINDOW = timedelta(days=7)
#: Full test runs whose jobs are read for each day, back to the start of the window.
SUITE_READS = 20
SUITE_WINDOW = timedelta(days=28)
#: Assumed until a kind of run has a sample.
UNKNOWN_MINUTES = 20.0

_DEPLOY = re.compile(r"deploy|release|publish|docker|image|pages", re.IGNORECASE)
_QUEUE_BRANCH = re.compile(r"^gh-readonly-queue/.+/pr-(\d+)-[0-9a-f]+$")

T = TypeVar("T")
R = TypeVar("R")

#: A kind of run: runs of one kind are assumed to cost about the same.
KIND = """workflow, stage, CASE
    WHEN attempt > 1 THEN 'rerun'
    WHEN conclusion = 'cancelled' THEN 'cancelled'
    WHEN conclusion = 'success' THEN 'ok'
    ELSE 'failed' END"""
#: Runs that can have used a runner.
COSTS = "status = 'completed' AND conclusion NOT IN ('skipped', 'action_required')"


def _each(items: Iterable[T], read: Callable[[T], R]) -> list[tuple[T, R]]:
    """Read in parallel. One that fails is reported and left for the next pass."""
    stop = threading.Event()

    def attempt(item: T) -> tuple[T, R] | None:
        if stop.is_set():
            return None
        try:
            return item, read(item)
        except github.QuotaError as exc:
            if not stop.is_set():  # once, not from every thread
                print(f"WARN: {exc}", file=sys.stderr)
            stop.set()  # the rest would only fail too
            return None
        except (github.ApiError, ValueError, SyntaxError, OSError) as exc:
            print(f"WARN: {exc}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(THREADS) as pool:
        return [row for row in pool.map(attempt, items) if row is not None]


def was_draft(drafts: list[list[Any]], when: str) -> bool:
    state = False
    for time, is_draft in drafts:
        if time > when:
            break
        state = is_draft
    return state


def draft_history(node: dict[str, Any]) -> list[list[Any]]:
    events = [
        [event["createdAt"], event["__typename"] == "ConvertToDraftEvent"]
        for event in node["timelineItems"]["nodes"]
    ]
    # Before the first change it was the opposite of what that change made it.
    first = not events[0][1] if events else bool(node["isDraft"])
    return [[node["createdAt"], first], *sorted(events)]


def store_prs(db: sqlite3.Connection, repo: str, nodes: Iterable[dict]) -> None:
    nodes = list(nodes)
    db.executemany(
        "INSERT OR REPLACE INTO prs VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                repo,
                node["number"],
                (node["headRepository"] or {}).get("nameWithOwner"),
                node["headRefName"],
                node["createdAt"],
                node["mergedAt"],
                json.dumps(draft_history(node)),
            )
            for node in nodes
        ],
    )
    # An approval that was dismissed is no longer listed.
    db.executemany(
        "DELETE FROM pr_events WHERE repo = ? AND pr = ? AND kind = 'approved'",
        [(repo, node["number"]) for node in nodes if "reviews" in node],
    )
    db.executemany(
        "INSERT OR IGNORE INTO pr_events VALUES (?, ?, ?, ?, ?)",
        [(repo, node["number"], *event) for node in nodes for event in pr_events(node)],
    )


def pr_events(node: dict[str, Any]) -> Iterator[tuple[str, str, str]]:
    """Queue, approval and force-push times from the pull request timeline."""
    for event in node.get("forces", {}).get("nodes", []):
        if event["afterCommit"]:
            yield event["createdAt"], "forced", event["afterCommit"]["oid"]
    if "queue" not in node:
        return
    yield node["createdAt"], "read", ""
    for event in node["queue"]["nodes"]:
        if event["__typename"] == "AddedToMergeQueueEvent":
            yield event["createdAt"], "queued", ""
        else:
            yield event["createdAt"], "dequeued", event["reason"] or ""
    for review in node["reviews"]["nodes"]:
        yield review["submittedAt"], "approved", (review["commit"] or {}).get("oid", "")


def _place(
    db: sqlite3.Connection, repo: str, run: dict, default_branch: str
) -> tuple[str, int | None]:
    """The stage a run belongs to, and its pull request."""
    event, branch = run["event"], run["head_branch"] or ""
    if event == "merge_group":
        match = _QUEUE_BRANCH.match(branch)
        return "queue", int(match[1]) if match else None
    if event in ("pull_request", "pull_request_target"):
        row = db.execute(
            "SELECT number, drafts FROM prs WHERE repo = ? AND branch = ? "
            "AND created <= ? AND (head_repo IS NULL OR ? IS NULL OR head_repo = ?) "
            "ORDER BY created DESC LIMIT 1",
            (repo, branch, run["created_at"], run["head_repo"], run["head_repo"]),
        ).fetchone()
        if row is None:
            return "pr", None
        draft = was_draft(json.loads(row["drafts"]), run["created_at"])
        return ("draft" if draft else "pr"), row["number"]
    if event == "schedule":
        return "nightly", None
    if event in ("push", "release", "deployment"):
        deploy = event != "push" or _DEPLOY.search(run["path"].rsplit("/", 1)[-1])
        return (
            "deploy" if deploy else "master" if branch == default_branch else "other"
        ), None
    return "other", None


def store_runs(
    db: sqlite3.Connection,
    repo: str,
    runs: Iterable[dict],
    default_branch: str = "master",
) -> int:
    count = 0
    for run in runs:
        stage, pr = _place(db, repo, run, default_branch)
        db.execute(
            "INSERT INTO runs (repo, id, workflow, stage, event, pr, head_sha, tree, "
            "status, conclusion, attempt, created, completed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (repo, id) DO UPDATE SET stage = excluded.stage, "
            "pr = excluded.pr, status = excluded.status, "
            "conclusion = excluded.conclusion, completed = excluded.completed, "
            # A new attempt cost more minutes and may have other failures.
            "minutes = CASE WHEN attempt = excluded.attempt THEN minutes END, "
            "tests_read = CASE WHEN attempt = excluded.attempt THEN tests_read ELSE 0 END, "
            "attempt = excluded.attempt",
            (
                repo,
                run["id"],
                run["path"].split("@")[0].rsplit("/", 1)[-1],
                stage,
                run["event"],
                pr,
                run["head_sha"],
                run["tree"],
                run["status"],
                run["conclusion"] or "",
                run["run_attempt"] or 1,
                run["created_at"],
                run["updated_at"],
            ),
        )
        if run["status"] == "completed":
            db.execute(
                "INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?)",
                (
                    repo,
                    run["id"],
                    run["run_attempt"] or 1,
                    run["conclusion"] or "",
                    run["updated_at"],
                ),
            )
        count += 1
    return count


def runner_minutes(jobs: Iterable[dict[str, Any]]) -> float:
    """Minutes on a runner, over every attempt. A job that never got one only waited.

    When only some jobs of a run are started again, GitHub lists the others under the
    new attempt too, with a new id but their old runner and times. Those ran once.
    """
    ran: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for job in jobs:
        if job["runner_name"] and job["started_at"] and job["completed_at"]:
            key = (
                job["name"],
                job["runner_name"],
                job["started_at"],
                job["completed_at"],
            )
            ran[key].append(job["run_attempt"])
    seconds = 0.0
    for (_, _, started, completed), attempts in ran.items():
        took = github.parse_time(completed) - github.parse_time(started)
        seconds += max(0.0, took.total_seconds()) * attempts.count(min(attempts))
    return seconds / 60


#: How a finished run or job ended. "failed" also holds timed out and broken ones.
OUTCOMES = ("ok", "failed", "cancelled", "skipped")
_ENDS = {
    "success": "ok",
    "neutral": "ok",
    "cancelled": "cancelled",
    "stale": "cancelled",  # GitHub gave up on it: it never came to a verdict
    "skipped": "skipped",
}


def ended(conclusion: str) -> str:
    return _ENDS.get(conclusion, "failed")


def job_ends(jobs: Iterable[dict[str, Any]]) -> dict[str, int]:
    """How GitHub's latest jobs ended. Names need not identify distinct jobs."""
    count = dict.fromkeys(OUTCOMES, 0)
    for job in jobs:
        if job["conclusion"]:
            count[ended(job["conclusion"])] += 1
    return count


def store_jobs(
    db: sqlite3.Connection, repo: str, run_id: int, jobs: Iterable[dict[str, Any]]
) -> None:
    db.executemany(
        "INSERT OR REPLACE INTO run_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                repo,
                run_id,
                job["id"],
                job["name"],
                ",".join(sorted(job["labels"])),
                job["conclusion"] or "",
                job["run_attempt"],
                job["created_at"],
                job["started_at"] if job["runner_name"] else None,
                job["completed_at"],
            )
            for job in jobs
        ],
    )


def _store_workflow(
    db: sqlite3.Connection, repo: str, run_id: int, blob: str | None
) -> None:
    if blob is not None:
        db.execute(
            "INSERT OR REPLACE INTO run_workflow VALUES (?, ?, ?)", (repo, run_id, blob)
        )


def pick_sample(
    db: sqlite3.Connection,
    repo: str,
    since: str,
    budget: int,
    rng: random.Random,
    exclude: Collection[int] = (),
) -> list[int]:
    """Unread runs to read next, first where a reading says most about the total.

    Each day of a kind counts by itself. Otherwise a kind with many readings from last
    week gets no new ones, and a change in what it costs stays unseen. Runs ``exclude``
    are left out before the budget is spent: one this pass already tried can't be read
    now, so counting it would cost the sample a slot it could have used.
    """
    unread: dict[tuple, list[int]] = defaultdict(list)
    seen: dict[tuple, list[float]] = defaultdict(list)
    taken: dict[tuple, int] = defaultdict(int)
    for row in db.execute(
        f"SELECT id, created, minutes, {KIND} AS outcome FROM runs "
        f"WHERE repo = ? AND created >= ? AND {COSTS}",
        (repo, since),
    ):
        kind = (row["workflow"], row["stage"], row["outcome"])
        group = (*kind, row["created"][:10])
        if row["minutes"] is None:
            # One this pass tried and could not read is not a candidate again, but it
            # is no reading either.
            if row["id"] not in exclude:
                unread[group].append(row["id"])
        else:
            # Read, perhaps by this pass: a reading, and ground the group covers.
            seen[kind].append(row["minutes"])
            taken[group] += 1
    for ids in unread.values():
        rng.shuffle(ids)
    picked: list[int] = []
    size = {group: len(ids) for group, ids in unread.items()}
    usual = {kind: sum(minutes) / len(minutes) for kind, minutes in seen.items()}
    while unread and len(picked) < budget:

        def worth(group: tuple) -> float:
            mean = usual.get(group[:3], UNKNOWN_MINUTES)
            return size[group] * mean / (taken[group] + 1) ** 2

        group = max(unread, key=worth)
        picked.append(unread[group].pop())
        taken[group] += 1
        if not unread[group]:
            del unread[group]
    return picked


def _read_jobs(
    db: sqlite3.Connection,
    repo: Repo,
    since: str,
    budget: int,
    *,
    sample: bool = True,
    tried: Collection[int] = (),
) -> list[int]:
    """Read the runs the guards need, then a sample. Returns the runs it tried.

    Without ``sample`` only the needed ones are read, so that other reads can come
    between them and the sample. Runs ``tried`` already in this pass are not tried again.
    """
    # Failures in the queue, on master or at night, and runs that were started again:
    # the guards need every one of them, with the names of the failed tests.
    needed = [
        row["id"]
        for row in db.execute(
            f"SELECT id FROM runs WHERE repo = ? AND created >= ? AND minutes IS NULL "
            f"AND {COSTS} AND conclusion != 'cancelled' "
            "AND ((stage IN ('queue', 'master', 'nightly') AND conclusion = 'failure') OR attempt > 1) "
            "ORDER BY created DESC LIMIT ?",
            (repo.name, since, budget + len(tried)),
        )
        if row["id"] not in tried
    ][:budget]
    # Spend the job-read budget on required logs first. In particular, never
    # sample an overflow required run without its logs and mark its minutes read.
    # Runs ``tried`` are left out inside pick_sample, so one whose read failed in this
    # pass doesn't use up a slot the sample could have read.
    picked = (
        pick_sample(db, repo.name, since, budget - len(needed), random.Random(), tried)
        if sample
        else []
    )

    def read(run_id: int) -> tuple[list[dict], dict[str, int], list[tuple[int, str]]]:
        jobs = github.jobs(repo.name, run_id)
        failures = []
        if run_id in needed_ids:
            for job in jobs:
                if job["conclusion"] == "failure" and job["runner_name"]:
                    # Keep required evidence retryable when a log download fails.
                    tests = github.job_failures(repo.name, job["id"])
                    failures += [(job["run_attempt"], test) for test in tests]
        # Only GitHub can match distinct, same-named jobs across partial reruns.
        # Minutes and failure evidence still need every execution above.
        latest = (
            github.jobs(repo.name, run_id, latest=True)
            if any(job["run_attempt"] > 1 for job in jobs)
            else jobs
        )
        return jobs, job_ends(latest), failures

    needed_ids = set(needed)
    runs = dict.fromkeys([*needed, *picked])
    for run_id, (jobs, ends, failures) in _each(runs, read):
        db.execute(
            "UPDATE runs SET minutes = ? WHERE repo = ? AND id = ?",
            (runner_minutes(jobs), repo.name, run_id),
        )
        store_jobs(db, repo.name, run_id, jobs)
        db.execute(
            "INSERT OR REPLACE INTO job_ends VALUES (?, ?, ?, ?, ?, ?)",
            (repo.name, run_id, *(ends[end] for end in OUTCOMES)),
        )
        db.executemany(
            "INSERT OR IGNORE INTO failures VALUES (?, ?, ?, ?, NULL)",
            [(repo.name, run_id, attempt, test) for attempt, test in failures],
        )
    return list(runs)


def has_suite(repo: Repo) -> bool:
    return bool(repo.junit_artifacts and repo.junit_jobs)


def suite_workflows(db: sqlite3.Connection, repo: Repo) -> tuple[str, ...]:
    """The workflows that run the tests: those named, or all that had a junit report."""
    return repo.partial_on_pr or tuple(
        row["workflow"]
        for row in db.execute(
            "SELECT DISTINCT workflow FROM runs JOIN run_reports "
            "ON run_reports.repo = runs.repo AND run = runs.id WHERE runs.repo = ?",
            (repo.name,),
        )
    )


def _read_suite_jobs(
    db: sqlite3.Connection, repo: Repo, now: datetime, most: int
) -> None:
    """Read the jobs of enough full test runs of each day, also of days long past.

    The sample of ``_read_jobs`` follows the cost, so a day can have few full runs in
    it. GitHub keeps the jobs of a run for months, so a gap can still be filled.
    """
    if not has_suite(repo):
        return
    workflows = suite_workflows(db, repo)
    marks = ", ".join("?" * len(workflows))
    unread: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    taken: dict[tuple[str, str], int] = defaultdict(int)
    for row in db.execute(
        "SELECT id, workflow, head_sha, substr(created, 1, 10) AS day, EXISTS (SELECT 1 "
        "FROM run_jobs WHERE run_jobs.repo = runs.repo AND run = runs.id) AS known "
        "FROM runs WHERE repo = ? AND created >= ? AND stage = 'queue' "
        f"AND conclusion = 'success' AND attempt = 1 AND workflow IN ({marks}) "
        "ORDER BY RANDOM()",
        (repo.name, github.iso(now - SUITE_WINDOW), *workflows),
    ):
        if row["known"]:
            taken[row["workflow"], row["day"]] += 1
        else:
            unread[row["workflow"], row["day"]].append(row)
    picked: list[sqlite3.Row] = []
    while len(picked) < most:
        short = [day for day in unread if unread[day] and taken[day] < SUITE_READS]
        if not short:
            break
        day = min(short, key=lambda day: taken[day])
        picked.append(unread[day].pop())
        taken[day] += 1
    for row, (jobs, blob) in _each(
        picked,
        lambda row: (
            github.jobs(repo.name, row["id"]),
            github.workflow_blob(repo.name, row["workflow"], row["head_sha"]),
        ),
    ):
        db.execute(
            "UPDATE runs SET minutes = ? WHERE repo = ? AND id = ?",
            (runner_minutes(jobs), repo.name, row["id"]),
        )
        ends = job_ends(jobs)
        db.execute(
            "INSERT OR REPLACE INTO job_ends VALUES (?, ?, ?, ?, ?, ?)",
            (repo.name, row["id"], *(ends[end] for end in OUTCOMES)),
        )
        store_jobs(db, repo.name, row["id"], jobs)
        _store_workflow(db, repo.name, row["id"], blob)


def module_of(test: str) -> str:
    """``tests/a/test_b.py::T::x`` and ``tests.a.test_b::T::x`` are both in tests.a.test_b."""
    return test.split("::")[0].removesuffix(".py").replace("/", ".")


def test_key(test: str) -> str:
    """One name for a test in a log and in a junit file; its parameters stay."""
    return "::".join([module_of(test), *test.split("::")[1:]])


#: A test file path from a log, which the pull request's code wrote.
_TEST_PATH = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[\w./-]+\.py$")
#: ``left_out`` of a test that wasn't in the code the PR's run tested: it reached master,
#: or a pull request ahead in the queue, later. The selection had no part in that.
NOT_THERE_YET = -1


def _defines(text: str, test: str) -> bool:
    """Whether the file has the test's function. Inherited or generated tests don't
    show, so they count as not there."""
    name = test.split("::")[-1].split("[")[0]
    return bool(
        re.search(rf"^\s*(?:async\s+)?def\s+{re.escape(name)}\s*\(", text, re.M)
    )


def _read_left_out(db: sqlite3.Connection, repo: Repo, since: str) -> None:
    """For each test that failed in the queue: had the pull request run it?

    Only pytest names in a log can be matched with those in a junit file. Failures of
    other test runners stay unknown.
    """
    if not (repo.partial_on_pr and repo.junit_artifacts):
        return
    marks = ", ".join("?" * len(repo.partial_on_pr))
    failed = db.execute(
        "SELECT DISTINCT runs.id, runs.pr, runs.workflow, runs.created FROM failures "
        "JOIN runs ON runs.repo = failures.repo AND runs.id = failures.run "
        "WHERE failures.repo = ? AND left_out IS NULL AND stage = 'queue' "
        "AND test LIKE '%.py::%' "
        f"AND pr IS NOT NULL AND runs.created >= ? AND workflow IN ({marks})",
        (repo.name, since, *repo.partial_on_pr),
    ).fetchall()

    files: dict[tuple[str, str], str | None] = {}
    files_lock = threading.Lock()

    def text(path: str, commit: str) -> str | None:
        # Runs are read in parallel and often fail in the same file: read it once.
        with files_lock:
            if (path, commit) not in files:
                files[path, commit] = github.file_text(repo.name, path, commit)
            return files[path, commit]

    def left_out(test: str, executed: set[str], commits: list[str]) -> int | None:
        if test_key(test) in executed:
            return 0
        path = test.split("::")[0]
        if not _TEST_PATH.match(path):
            return None
        for commit in commits:
            found = text(path, commit)
            if found is not None and _defines(found, test):
                return 1
        return NOT_THERE_YET

    def read(queue_run: sqlite3.Row) -> dict[str, int | None] | None:
        green = green_runs.get(queue_run["id"])
        if green is None:
            return None
        run_id, commits = green
        times = github.run_test_times(repo.name, run_id, repo.junit_artifacts)
        executed = {test_key(name) for name in times}
        if not executed:
            return None
        return {
            test: left_out(test, executed, commits) for test in tests[queue_run["id"]]
        }

    green_runs: dict[int, tuple[int, list[str]]] = {}
    tests = {}
    for row in failed:
        green = db.execute(
            "SELECT id, head_sha, event, created FROM runs "
            "WHERE repo = ? AND pr = ? AND workflow = ? "
            "AND stage = 'pr' AND conclusion = 'success' AND created < ? "
            "ORDER BY created DESC LIMIT 1",
            (repo.name, row["pr"], row["workflow"], row["created"]),
        ).fetchone()
        if green:
            commits = [green["head_sha"]]
            if green["event"] == "pull_request":
                # GitHub tested the branch merged into master as master was then. A
                # commit's date can't tell: the merge queue dates a commit when the PR
                # enters it, not when master gets it. Each push to master starts a run
                # 2 to 5 seconds later (all 480 of gptme/gptme, 26-31 December 2026);
                # one without a run would only turn a miss into unknown.
                master = db.execute(
                    "SELECT head_sha FROM runs WHERE repo = ? AND stage = 'master' "
                    "AND created <= ? ORDER BY created DESC LIMIT 1",
                    (repo.name, green["created"]),
                ).fetchone()
                if master:
                    commits.append(master["head_sha"])
            green_runs[row["id"]] = (green["id"], commits)
        tests[row["id"]] = [
            failure["test"]
            for failure in db.execute(
                "SELECT DISTINCT test FROM failures WHERE repo = ? AND run = ? "
                "AND test LIKE '%.py::%'",
                (repo.name, row["id"]),
            )
        ]
    for row, found in _each(failed, read):
        if found is None:
            continue
        for test, value in found.items():
            db.execute(
                "UPDATE failures SET left_out = ? WHERE repo = ? AND run = ? AND test = ?",
                (value, repo.name, row["id"], test),
            )


def store_test_times(
    db: sqlite3.Connection, repo: str, run_id: int, times: dict[str, float]
) -> None:
    rows = {name: seconds for name, seconds in times.items() if seconds >= 1}
    for name, seconds in times.items():
        module = module_of(name)
        rows[module] = rows.get(module, 0.0) + seconds
    db.executemany(
        "INSERT OR REPLACE INTO test_times VALUES (?, ?, ?, ?)",
        [(repo, run_id, name, round(seconds, 2)) for name, seconds in rows.items()],
    )


def _read_test_times(db: sqlite3.Connection, repo: Repo, since: str, most: int) -> None:
    if not repo.junit_artifacts:
        return
    # Where no workflow is named, any queue run may have junit files.
    marks = ", ".join("?" * len(repo.partial_on_pr))
    named = f"AND workflow IN ({marks}) " if marks else ""
    # A run's artifacts list the reports of every attempt, so the times of a run
    # that was started again would add up: only first attempts are measurements.
    full = db.execute(
        "SELECT id, workflow, head_sha FROM runs WHERE repo = ? AND created >= ? "
        "AND tests_read = 0 "
        "AND stage = 'queue' AND conclusion = 'success' AND attempt = 1 "
        f"{named}ORDER BY created DESC LIMIT ?",
        (repo.name, since, *repo.partial_on_pr, most),
    ).fetchall()
    # The one call for the version goes first: where the quota ends there, no reports
    # were downloaded only to be dropped. They can expire before the next pass.
    for row, (blob, reports) in _each(
        full,
        lambda row: (
            github.workflow_blob(repo.name, row["workflow"], row["head_sha"]),
            github.junit_artifacts(repo.name, row["id"], repo.junit_artifacts),
        ),
    ):
        run_id = row["id"]
        store_test_times(db, repo.name, run_id, github.all_times(reports))
        db.executemany(
            "INSERT OR REPLACE INTO run_reports VALUES (?, ?, ?, ?)",
            [
                (repo.name, run_id, name, None if times is None else len(times))
                for name, times in reports.items()
            ],
        )
        _store_workflow(db, repo.name, run_id, blob)
        db.execute(
            "UPDATE runs SET tests_read = 1 WHERE repo = ? AND id = ?",
            (repo.name, run_id),
        )


def collect(
    db: sqlite3.Connection, repo: Repo, now: datetime, lookback: timedelta, budget: int
) -> None:
    """One pass over one repository. ``budget`` bounds the runs whose jobs are read.

    Every call of the pass counts against the quota left above ``CALLS_RESERVED``, so
    the pass stops there however many pages, logs and artifacts its reads turn out to
    need. What is read first is what would be lost or what a guard needs.
    """
    if (left := github.calls_left(repo.name)) < CALLS_RESERVED:
        raise github.QuotaError(f"only {left} API calls left this hour; not started")
    with github.allowance(left - CALLS_RESERVED) as calls:
        _collect(db, repo, now, lookback, budget, calls)


def _collect(
    db: sqlite3.Connection,
    repo: Repo,
    now: datetime,
    lookback: timedelta,
    budget: int,
    calls: github.Allowance,
) -> None:
    since = now - lookback
    default_branch = github.default_branch(repo.name)
    store_prs(db, repo.name, github.pull_requests(repo.name, since))
    db.commit()  # listing the runs can take longer than another pass waits for the lock
    # A day at a time: a long range would only be halved again and again.
    slices = []
    start = since
    while start < now:
        slices.append((start, min(start + timedelta(days=1), now)))
        start += timedelta(days=1)
    listed = _each(slices, lambda s: list(github.runs(repo.name, *s)))
    for _, runs in listed:
        store_runs(db, repo.name, runs, default_branch)
    db.commit()
    if len(listed) < len(slices):
        # A gap would read as cheap CI, so it must not pass for a good run.
        done = [day for day, _ in listed]
        missing = [day for day in slices if day not in done]
        # Keep the gap even if a shorter concurrent pass already recorded success.
        db.execute(
            "INSERT INTO collected VALUES (?, ?) ON CONFLICT (repo) "
            "DO UPDATE SET at = min(at, excluded.at)",
            (repo.name, github.iso(missing[0][0])),
        )
        db.commit()
        raise github.ApiError(f"{len(missing)} of {len(slices)} days not listed")
    # After a gap this pass doesn't reach back to, the time stays where it was: only a
    # pass that closes the gap (``--hours``) moves it on. A long backfill can end after
    # a pass that began later, and must not turn it back.
    db.execute(
        "INSERT INTO collected VALUES (?, ?) ON CONFLICT (repo) "
        "DO UPDATE SET at = max(at, excluded.at) WHERE at >= ?",
        (repo.name, github.iso(now), github.iso(since)),
    )
    db.commit()
    late = [
        row["id"]
        for row in db.execute(
            # A failed run may have been started again after it left the window, and one
            # that waited for a maintainer may have been approved.
            # Random, so that over many failures each one is looked at in turn.
            "SELECT id FROM runs WHERE repo = ? AND (status != 'completed' "
            "OR conclusion IN ('failure', 'timed_out', 'cancelled', 'action_required')) "
            "AND created < ? AND created >= ? ORDER BY RANDOM() LIMIT 50",
            (repo.name, github.iso(since), github.iso(now - GIVE_UP)),
        )
    ]
    for _, run in _each(late, lambda run_id: github.run(repo.name, run_id)):
        store_runs(db, repo.name, [run], default_branch)
    db.commit()

    # Before the reads, which may use up the calls; a broken file still fails the pass
    # only after them, as it must not stop the reading.
    broken = None
    try:
        if (minutes := github.budget(repo.name)) is not None:
            db.execute(
                "INSERT OR REPLACE INTO budgets VALUES (?, ?)", (repo.name, minutes)
            )
        else:
            # The file is gone: the configured budget applies again.
            db.execute("DELETE FROM budgets WHERE repo = ?", (repo.name,))
    except github.QuotaError:
        # Out of calls, not a broken file: naming the file would send someone after
        # the wrong thing.
        raise
    except github.ApiError as exc:
        broken = exc
    db.commit()

    window = github.iso(now - max(lookback, SAMPLE_WINDOW))
    # The failures the guards need, then the test reports: artifacts live a day in
    # some repositories. The sample and the days long past can wait for the next pass.
    tried = _read_jobs(db, repo, window, budget, sample=False)
    db.commit()
    recent = github.iso(now - timedelta(days=1))
    _read_left_out(db, repo, recent)
    db.commit()  # don't hold the write lock while reading the next part
    _read_test_times(db, repo, recent, most=20)
    db.commit()
    if calls.left:
        # Others on the account may have used some of the calls meanwhile.
        try:
            calls.limit(github.calls_left(repo.name) - CALLS_RESERVED)
        except github.ApiError as exc:
            print(f"WARN: {exc}; the rest waits for the next pass", file=sys.stderr)
            calls.limit(0)
    # Only a run whose jobs were read used a slot; one the quota refused did not.
    spent = (
        db.execute(
            "SELECT count(*) FROM runs WHERE repo = ? AND minutes IS NOT NULL "
            f"AND id IN ({', '.join('?' * len(tried))})",
            (repo.name, *tried),
        ).fetchone()[0]
        if tried
        else 0
    )
    _read_jobs(db, repo, window, max(0, budget - spent), tried=set(tried))
    db.commit()
    _read_suite_jobs(db, repo, now, most=budget)
    db.commit()
    if broken is not None:
        raise broken

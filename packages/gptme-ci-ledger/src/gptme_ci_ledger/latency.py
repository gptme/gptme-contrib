"""How long people and agents wait for CI, beside what it costs.

Three waits: from a push to its first failure, from a push to all required checks
green, and from the approval to the merge. A wait that has not ended, or whose start
or end nobody recorded, is counted by reason and never dropped or guessed.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from .config import Repo
from .github import iso, parse_time
from .stats import distribution

WEEK = timedelta(days=7)
FAILED = ("failure", "timed_out", "startup_failure")
#: How a push can end. Only `green` has a push-to-green time.
ENDS = (
    "green",
    "failed",
    "superseded",
    "superseded_draft",
    "running",
    "draft",
    "incomplete",
)


def _minutes(start: str, end: str) -> float:
    return (parse_time(end) - parse_time(start)).total_seconds() / 60


def _pushes(
    db: sqlite3.Connection, repo: Repo, now: datetime
) -> dict[int, list[dict[str, Any]]]:
    """The pushes of each pull request, oldest first, with their required runs.

    GitHub doesn't keep the time of a push. The first run of a commit starts a few
    seconds after it, so that is taken instead.
    """
    forced: dict[tuple[int, str], list[str]] = defaultdict(list)
    for row in db.execute(
        "SELECT pr, at, detail FROM pr_events WHERE repo = ? AND kind = 'forced' "
        "ORDER BY at",
        (repo.name,),
    ):
        forced[row["pr"], row["detail"]].append(row["at"])
    successes: dict[int, list[str]] = defaultdict(list)
    failures: dict[int, list[str]] = defaultdict(list)
    failed_in = ", ".join("?" * len(FAILED))
    for row in db.execute(
        "SELECT run, conclusion, completed FROM attempts WHERE repo = ? "
        f"AND (conclusion = 'success' OR conclusion IN ({failed_in}))",
        (repo.name, *FAILED),
    ):
        own = successes if row["conclusion"] == "success" else failures
        own[row["run"]].append(row["completed"])
    found: dict[tuple[int, str, int], dict[str, Any]] = {}
    for row in db.execute(
        "SELECT id, workflow, stage, pr, head_sha, status, conclusion, attempt, created, "
        "completed FROM runs WHERE repo = ? AND stage IN ('draft', 'pr') "
        "AND pr IS NOT NULL AND created < ? ORDER BY created, id",
        (repo.name, iso(now)),
    ):
        # Returning to a previous SHA is a new push, not more runs of the old one.
        # A late workflow alone is not evidence that the branch moved back.
        epoch = bisect_right(forced[row["pr"], row["head_sha"]], row["created"])
        push = found.setdefault(
            (row["pr"], row["head_sha"], epoch),
            {"sha": row["head_sha"], "at": row["created"], "ready": None, "runs": []},
        )
        if row["stage"] == "pr" and push["ready"] is None:
            push["ready"] = row["created"]
        if row["workflow"] in repo.required:
            run = dict(row)
            run["successes"] = list(successes[row["id"]])
            run["failed_at"] = list(failures[row["id"]])
            # Older ledgers may have a result without an attempts row.
            if row["status"] == "completed" and row["conclusion"] == "success":
                run["successes"].append(row["completed"])
            elif row["status"] == "completed" and row["conclusion"] in FAILED:
                run["failed_at"].append(row["completed"])
            push["runs"].append(run)
    marked = {
        row["number"]: [at for at, draft in json.loads(row["drafts"]) if not draft]
        for row in db.execute(
            "SELECT number, drafts FROM prs WHERE repo = ?", (repo.name,)
        )
    }
    pulls: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for (pr, _, _), push in found.items():
        if push["ready"]:
            # The first run after it was marked ready can be late.
            before = [at for at in marked.get(pr, ()) if at <= push["ready"]]
            push["ready"] = max([push["at"], *before])
        pulls[pr].append(push)
    for pr, pushes in pulls.items():
        for push, later in zip(pushes, [*pushes[1:], None]):
            push["next"] = later["at"] if later else None
            if push["next"] and push["ready"] and push["ready"] >= push["next"]:
                # A late run on a replaced commit: it was ready only after the
                # next push, so the readiness belongs to that push.
                push["ready"] = None
            if push["ready"] is None:
                # Readiness does not necessarily trigger another workflow run.
                marks = [
                    at
                    for at in marked.get(pr, ())
                    if push["at"] <= at < (push["next"] or iso(now))
                ]
                push["ready"] = min(marks) if marks else None
    return pulls


def _green_at(repo: Repo, push: dict[str, Any]) -> str | None:
    """When every required workflow was first passing at the same time.

    A workflow that passed and then failed on a rerun is failing until it passes
    again, so an earlier pass doesn't count. A green reached before a later
    rerun failed still stands.
    """
    results: list[tuple[str, bool, str]] = sorted(
        (at, ok, run["workflow"])
        for run in push["runs"]
        for ok, times in ((False, run["failed_at"]), (True, run["successes"]))
        for at in times
    )
    passing: dict[str, bool] = {}
    for at, ok, workflow in results:
        passing[workflow] = ok
        if ok and all(passing.get(name) for name in repo.required):
            return at
    return None


def _end(push: dict[str, Any]) -> str:
    """How the wait for green ended."""
    green, later = push["green"], push["next"]
    if green and (later is None or green <= later):
        return "green"
    if push["failure"]:
        return "failed"
    last = {run["workflow"]: run for run in push["runs"]}.values()
    if later:
        ready = push["ready"] and push["ready"] <= later
        return "superseded" if ready else "superseded_draft"
    if any(run["status"] != "completed" for run in last):
        return "running"
    # The long checks wait until the pull request is marked ready.
    return "incomplete" if push["ready"] else "draft"


def _failures(
    db: sqlite3.Connection, repo: str, pulls: dict[int, list[dict[str, Any]]]
) -> None:
    """Add the first failure of each push, and what came of it."""
    attempts: dict[int, list[tuple[int, str, str]]] = defaultdict(list)
    for row in db.execute("SELECT * FROM attempts WHERE repo = ?", (repo,)):
        attempts[row["run"]].append(
            (row["attempt"], row["conclusion"], row["completed"])
        )
    # Only use a job's time when that same workflow attempt actually failed.
    # Allowed failures in successful attempts must not start the failure clock.
    marks = ", ".join("?" * len(FAILED))
    jobs = {
        (row["run"], row["attempt"]): row["completed"]
        for row in db.execute(
            "SELECT run, attempt, MIN(completed) AS completed FROM run_jobs "
            f"WHERE repo = ? AND conclusion IN ({marks}) AND completed IS NOT NULL "
            "GROUP BY run, attempt",
            (repo, *FAILED),
        )
    }
    for pushes in pulls.values():
        for i, push in enumerate(pushes):
            first: tuple[str, str] | None = None
            push["lost_attempts"] = 0
            for run in push["runs"]:
                known = {
                    number: (conclusion, completed)
                    for number, conclusion, completed in attempts[run["id"]]
                }
                if run["status"] == "completed":
                    known[run["attempt"]] = (run["conclusion"], run["completed"])
                ends = [
                    min(at, jobs.get((run["id"], number), at))
                    for number, (result, at) in known.items()
                    if result in FAILED
                ]
                if run["attempt"] - (run["status"] != "completed") > len(known):
                    push["lost_attempts"] += 1
                if ends and (first is None or min(ends) < first[0]):
                    first = min(ends), run["workflow"]
            push["failure"] = None
            if first and (push["next"] is None or first[0] <= push["next"]):
                at, workflow = first

                recoveries = [
                    (completed, offset)
                    for offset, later in enumerate(pushes[i:])
                    for run in later["runs"]
                    if run["workflow"] == workflow
                    for completed in run["successes"]
                    if completed >= at
                ]
                recovered = min(recoveries, default=None)
                kind = "unknown"
                if recovered:
                    kind = "passed_unchanged" if recovered[1] == 0 else "fixed_by_push"
                push["failure"] = {"at": at, "kind": kind}


def _merges(
    db: sqlite3.Connection,
    repo: str,
    pulls: dict[int, list[dict[str, Any]]],
    start: str,
    end: str,
) -> dict[str, Any]:
    """The way from a green pull request to its merge."""
    events: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in db.execute(
        "SELECT * FROM pr_events WHERE repo = ? ORDER BY at", (repo,)
    ):
        events[row["pr"]].append(row)
    times: dict[str, list[float]] = {
        name: [] for name in ("approval_to_merge", "green_to_queue", "queue_to_merge")
    }
    missing: Counter[str] = Counter()
    count = removed = 0
    for row in db.execute(
        "SELECT number, merged FROM prs WHERE repo = ? AND merged >= ? AND merged < ?",
        (repo, start, end),
    ):
        count += 1
        pr, merged = row["number"], row["merged"]
        head = next((p for p in reversed(pulls[pr]) if p["at"] <= merged), None)
        if not any(event["kind"] == "read" for event in events[pr]):
            missing["timeline_not_read"] += 1
            continue
        if head is None:
            missing["no_runs"] += 1
            continue
        approved = [e for e in events[pr] if e["kind"] == "approved"]
        current = [
            e["at"]
            for e in approved
            if e["detail"] == head["sha"] and e["at"] <= merged
        ]
        if current:
            times["approval_to_merge"].append(_minutes(max(current), merged))
        else:
            missing["stale_approval" if approved else "never_approved"] += 1
        queued = [
            e["at"]
            for e in events[pr]
            if e["kind"] == "queued" and head["at"] <= e["at"] <= merged
        ]
        if not queued:
            missing["not_queued"] += 1
            continue
        times["queue_to_merge"].append(_minutes(min(queued), merged))
        if head["green"] and head["green"] <= min(queued):
            times["green_to_queue"].append(_minutes(head["green"], min(queued)))
        else:
            missing["queued_before_green"] += 1
        removed += len(queued) > 1
    return {
        "merged": count,
        **{name: distribution(found) for name, found in times.items()},
        "missing": dict(missing),
        "queued_again": removed,
    }


def _period(
    db: sqlite3.Connection,
    repo: Repo,
    pulls: dict[int, list[dict[str, Any]]],
    start: str,
    end: str,
) -> dict[str, Any]:
    pushes = [p for found in pulls.values() for p in found if start <= p["at"] < end]
    failed = [p for p in pushes if p["failure"]]
    green = [p for p in pushes if p["end"] == "green"]
    ends = Counter(p["end"] for p in pushes)
    waits = [
        _minutes(row["created"], row["started"])
        for row in db.execute(
            # A partial rerun lists the jobs it did not repeat again, under a new id
            # and attempt, with the same runner times. Only the first attempt that
            # ran one counts. `runner` holds labels, so jobs of one attempt with
            # the same name and times are still different executions.
            "SELECT j.created, j.started FROM run_jobs j JOIN runs r "
            "ON r.repo = j.repo AND r.id = j.run WHERE j.repo = ? "
            "AND r.stage IN ('draft', 'pr') AND j.started >= j.created "
            "AND j.created >= ? AND j.created < ? AND j.attempt = ("
            "SELECT MIN(c.attempt) FROM run_jobs c WHERE c.repo = j.repo "
            "AND c.run = j.run AND c.name = j.name AND c.runner = j.runner "
            "AND c.started = j.started AND c.completed IS j.completed)",
            (repo.name, start, end),
        )
    ]
    return {
        "pushes": len(pushes),
        "ends": {name: ends[name] for name in ENDS},
        "push_to_green": distribution([_minutes(p["at"], p["green"]) for p in green]),
        # Checks that already passed while a draft leave no wait after readiness.
        "ready_to_green": distribution(
            [max(0.0, _minutes(p["ready"], p["green"])) for p in green if p["ready"]]
        ),
        "push_to_failure": {
            kind: distribution(
                [
                    _minutes(p["at"], p["failure"]["at"])
                    for p in failed
                    if p["failure"]["kind"] == kind
                ]
            )
            for kind in ("fixed_by_push", "passed_unchanged", "unknown")
        },
        # Started again before the ledger kept every attempt: an earlier failure is unknown.
        "lost_attempts": sum(p["lost_attempts"] for p in pushes),
        "runner_wait": distribution(waits),
        "merge": _merges(db, repo.name, pulls, start, end),
    }


def latency(db: sqlite3.Connection, repo: Repo, now: datetime) -> dict[str, Any] | None:
    """The waits of the last seven days and of the seven days before."""
    if not repo.required:
        return None
    pulls = _pushes(db, repo, now)
    _failures(db, repo.name, pulls)
    for pushes in pulls.values():
        for push in pushes:
            push["green"] = _green_at(repo, push)
            push["end"] = _end(push)
    return {
        **_period(db, repo, pulls, iso(now - WEEK), iso(now)),
        "previous_week": _period(db, repo, pulls, iso(now - 2 * WEEK), iso(now - WEEK)),
    }

"""Is the full test suite growing? Comparable merge queue runs by day and week.

``slower_tests`` looks at one pull request at a time, so a hundred small additions pass
below its limit. Here the whole run is compared with the same run a week before.

Only runs that are known to be alike are compared: the first attempt succeeded, every
shard was there, and the same jobs asked for the same runners. Whatever the ledger
can't show is counted as unknown, and never read as a test that was removed.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any

from .collect import SUITE_WINDOW, has_suite, module_of, suite_workflows
from .config import Repo
from .github import iso, parse_time

#: The growth is that of these last days over the same days one week before.
RECENT_DAYS = 3
BACK = timedelta(days=7)
#: Growth near the limit goes over and under it within hours, so an alert looks at all
#: of these hours before now.
HOLD_HOURS = range(0, 49, 6)
#: Comparable runs a day or period needs before its median says anything.
MIN_RUNS = 5
#: Runs at the start and the end that say which files there were.
EDGE_RUNS = 3
#: Modules listed as the largest contributors.
TOP = 15
_SHARD = re.compile(r"^(.*)\((\d+)/(\d+)\)$")


def missing_shards(names: Iterable[str]) -> bool:
    """Whether a job named "x (1/4)" ran without all of its siblings."""
    seen: dict[tuple[str, int], set[int]] = defaultdict(set)
    for name in names:
        if match := _SHARD.match(name):
            seen[match[1], int(match[3])].add(int(match[2]))
    return any(found != set(range(1, of + 1)) for (_, of), found in seen.items())


def _load(
    db: sqlite3.Connection, repo: Repo, since: str, until: str
) -> dict[str, list[dict[str, Any]]]:
    """Successful queue runs by workflow, each with what is known about its parts."""
    workflows = suite_workflows(db, repo)
    marks = ", ".join("?" * len(workflows))
    where = (
        "runs.repo = ? AND runs.created >= ? AND runs.created < ? AND runs.stage = "
        f"'queue' AND runs.conclusion = 'success' AND workflow IN ({marks})"
    )
    values = (repo.name, since, until, *workflows)
    jobs: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in db.execute(
        "SELECT run_jobs.* FROM runs JOIN run_jobs ON run_jobs.repo = runs.repo "
        f"AND run = runs.id WHERE {where}",
        values,
    ):
        jobs[row["run"]].append(row)
    reports: dict[int, list[int | None]] = defaultdict(list)
    for row in db.execute(
        "SELECT run, tests FROM runs JOIN run_reports ON run_reports.repo = runs.repo "
        f"AND run = runs.id WHERE {where}",
        values,
    ):
        reports[row["run"]].append(row["tests"])
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in db.execute(
        "SELECT runs.*, blob FROM runs LEFT JOIN run_workflow "
        "ON run_workflow.repo = runs.repo AND run = runs.id "
        f"WHERE {where} ORDER BY runs.created",
        values,
    ):
        run = dict(row)
        ran = [job for job in jobs[run["id"]] if job["conclusion"] != "skipped"]
        names = [job["name"] for job in ran]
        run["matrix"] = None
        run["elapsed"] = None
        if run["attempt"] > 1:
            run["state"] = "started again"
        elif not ran or run["minutes"] is None:
            run["state"] = "unknown"
        elif missing_shards(names) or any(
            job["conclusion"] != "success" for job in ran
        ):
            run["state"] = "incomplete"
        else:
            run["state"] = "complete"
            run["matrix"] = tuple(sorted((job["name"], job["runner"]) for job in ran))
            last = max(job["completed"] for job in ran)
            took = parse_time(last) - parse_time(run["created"])
            run["elapsed"] = took.total_seconds() / 60
        # One report for each job that writes one, and a test in each of them.
        writers = [n for n in names if any(fnmatchcase(n, p) for p in repo.junit_jobs)]
        got = reports[run["id"]]
        if not run["tests_read"] or run["attempt"] > 1:
            run["reports"] = None
        elif run["state"] == "incomplete":
            run["reports"] = "incomplete"
        elif not got or not writers:
            # Read before the ledger kept the names of the reports, or of the jobs.
            run["reports"] = "unknown"
        else:
            whole = len(got) == len(writers) and all(got)
            run["reports"] = "complete" if whole else "incomplete"
        found[run["workflow"]].append(run)
    return found


def _module_times(
    db: sqlite3.Connection, repo: str, runs: list[dict[str, Any]]
) -> dict[int, dict[str, float]]:
    times: dict[int, dict[str, float]] = {}
    for run in runs:
        times[run["id"]] = {
            row["name"]: row["seconds"]
            for row in db.execute(
                "SELECT name, seconds FROM test_times "
                "WHERE repo = ? AND run = ? AND instr(name, '::') = 0",
                (repo, run["id"]),
            )
        }
    return times


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _period(runs: list[dict[str, Any]], matrix: tuple | None) -> dict[str, Any]:
    """One day or week. Minutes and times are of runs read one by one, no estimates."""
    alike = [
        run for run in runs if run["state"] == "complete" and run["matrix"] == matrix
    ]
    states = Counter(run["state"] for run in runs)
    reports = Counter(run["reports"] for run in runs if run["reports"])
    tests = [run["test_seconds"] for run in alike if run["test_seconds"] is not None]
    return {
        "runs": len(runs),
        "compared": len(alike),
        "left_out": {
            "other_jobs": states["complete"] - len(alike),
            "incomplete": states["incomplete"],
            "started_again": states["started again"],
            "unknown": states["unknown"],
        },
        "minutes": _median([run["minutes"] for run in alike]),
        "elapsed_minutes": _median([run["elapsed"] for run in alike]),
        "test_seconds": _median(tests),
        "test_runs": {
            "complete": reports["complete"],
            "incomplete": reports["incomplete"],
            "unknown": reports["unknown"],
        },
    }


def _growth(
    runs: list[dict[str, Any]], matrix: tuple | None, now: datetime
) -> dict[str, Any]:
    """How many runner minutes every one of the last days is above the week before.

    The smallest of the daily differences counts. So one slow day is not growth, and
    neither is a step that has been undone.
    """
    alike = [
        run for run in runs if run["state"] == "complete" and run["matrix"] == matrix
    ]

    def minutes(start: datetime, end: datetime) -> list[float]:
        return [
            run["minutes"] for run in alike if iso(start) <= run["created"] < iso(end)
        ]

    before = [
        minutes(now - BACK - timedelta(days=n), now - BACK - timedelta(days=n - 1))
        for n in range(RECENT_DAYS, 0, -1)
    ]
    days = [
        minutes(now - timedelta(days=n), now - timedelta(days=n - 1))
        for n in range(RECENT_DAYS, 0, -1)
    ]
    known = min(map(len, [*before, *days])) >= MIN_RUNS
    return {
        # Too few comparable runs on either side of any day: unknown, not zero.
        "minutes": (
            min(
                statistics.median(day) - statistics.median(previous)
                for day, previous in zip(days, before)
            )
            if known
            else None
        ),
        "before": _median([value for day in before for value in day]),
        "before_runs": sum(map(len, before)),
        "days": [
            {
                "minutes": _median(day),
                "runs": len(day),
                "before": _median(previous),
                "before_runs": len(previous),
            }
            for day, previous in zip(days, before)
        ],
    }


def _peak(
    runs: list[dict[str, Any]], matrix: tuple | None, now: datetime
) -> float | None:
    """The largest growth seen in the last two days, so an alert ends only once."""
    seen = [
        _growth(runs, matrix, now - timedelta(hours=hours))["minutes"]
        for hours in HOLD_HOURS
    ]
    # A quiet weekend day has too few runs to compare, which doesn't end the growth.
    return max((minutes for minutes in seen if minutes is not None), default=None)


def _example(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": run["id"],
        "pr": run["pr"],
        "url": f"https://github.com/{run['repo']}/actions/runs/{run['id']}",
    }


def _renames(
    db: sqlite3.Connection,
    repo: str,
    gone: dict[str, dict[str, Any]],
    new: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Modules that moved, and those that may have: new name -> old name, for each.

    The slow tests decide, because only those are kept by name. Where one of the two
    files has none, only the same file name in another folder is left, and
    ``tests.api.test_utils`` and ``tests.cli.test_utils`` can be unrelated. So such a
    pair is only a maybe, and only when no other file has that name.
    """

    def tests(name: str, run: dict[str, Any]) -> set[str]:
        return {
            row["name"].split("::", 1)[1]
            for row in db.execute(
                "SELECT name FROM test_times WHERE repo = ? AND run = ? "
                "AND instr(name, '::') > 0 AND substr(name, 1, ?) = ?",
                (repo, run["id"], len(name) + 2, name + "::"),
            )
            if module_of(row["name"]) == name
        }

    def base(name: str) -> str:
        return name.rsplit(".", 1)[-1]

    old = {name: tests(name, run) for name, run in gone.items()}
    mine = {name: tests(name, run) for name, run in new.items()}
    free = dict(old)
    moved = {}
    for name, found in mine.items():
        for other, theirs in free.items():
            if (
                found
                and theirs
                and 2 * len(found & theirs) > max(len(found), len(theirs))
            ):
                moved[name] = other
                del free[other]
                break
    # Left over: those that share no slow tests with any file.
    left = [name for name in mine if name not in moved]
    maybe = {}
    for name in left:
        # Every file of either side counts, also one already paired as a move: a name
        # two files had stays ambiguous however one of them was matched. And a file that
        # surely moved elsewhere is not the source of this one too.
        same = [other for other in old if base(other) == base(name)]
        alike = [other for other in mine if base(other) == base(name)]
        if (
            len(same) == 1 == len(alike)
            and same[0] in free
            and not (mine[name] and old[same[0]])
        ):
            maybe[name] = same[0]
    return moved, maybe


def _changes(
    db: sqlite3.Connection, repo: Repo, runs: list[dict[str, Any]], now: datetime
) -> dict[str, Any] | None:
    """Which files the change in test time comes from, in seconds for one run.

    A file's share is the difference of its means, and a run without the file counts
    as 0 there. Where the week before has no reports, the earliest later days with some
    stand in for it; ``before`` and ``after`` say which days those are. So added, removed, slower, faster and ``general`` (every file slower
    or faster alike, as on another machine) together are the whole change. Files only:
    their single tests are in their sums already.
    """
    usable = [run for run in runs if run["reports"] in ("complete", "unknown")]
    recent = timedelta(days=RECENT_DAYS)
    after = [run for run in usable if run["created"] >= iso(now - recent)]
    usable = [run for run in usable if run["created"] >= iso(now - BACK - recent)]
    if not usable:
        return None
    start = max(now - BACK - recent, parse_time(usable[0]["created"]))
    end = min(start + recent, now - recent)
    before = [run for run in usable if run["created"] < iso(end)]
    if min(len(before), len(after)) < MIN_RUNS:
        return None
    times = {run["id"]: run["modules"] for run in before + after}

    def means(period: list[dict[str, Any]]) -> dict[str, float]:
        total: dict[str, float] = defaultdict(float)
        for run in period:
            for name, seconds in times[run["id"]].items():
                total[name] += seconds
        return {name: seconds / len(period) for name, seconds in total.items()}

    old, new = means(before), means(after)
    # A file can come or go in the middle of a period, so the two ends decide. Several
    # runs at each, because a single one may have lost a report.
    at_first = {name for run in before[:EDGE_RUNS] for name in times[run["id"]]}
    at_last = {name for run in after[-EDGE_RUNS:] for name in times[run["id"]]}
    added = {n for n in new if n not in at_first and n in at_last}
    removed = {n for n in old if n in at_first and n not in at_last}
    added |= new.keys() - old.keys()
    removed |= old.keys() - new.keys()
    both = (old.keys() & new.keys()) - added - removed
    ratios = [new[n] / old[n] for n in both if old[n] >= 1]
    speed = statistics.median(ratios) if ratios else 1.0
    first = {name: run for run in reversed(before + after) for name in times[run["id"]]}
    last = {name: run for run in before + after for name in times[run["id"]]}
    renamed, maybe_renamed = _renames(
        db,
        repo.name,
        {name: last[name] for name in removed},
        {name: first[name] for name in added},
    )
    # A file that no run has is gone only if all of its reports were there.
    sure_before = all(run["reports"] == "complete" for run in before)
    sure_after = all(run["reports"] == "complete" for run in after)
    sums: dict[str, float] = defaultdict(float)
    files = []
    for name in old.keys() | new.keys():
        row: dict[str, Any] = {"file": name}
        seconds = new.get(name, 0.0) - old.get(name, 0.0)
        if name in added:
            kind = "added" if sure_before else "maybe_added"
            row["example"] = _example(first[name])
            if name in renamed:
                row["renamed_from"] = renamed[name]
            elif name in maybe_renamed:
                row["maybe_renamed_from"] = maybe_renamed[name]
        elif name in removed:
            kind = "removed" if sure_after else "maybe_removed"
            row["example"] = _example(last[name])
            if name in renamed.values():
                row["renamed"] = True
            elif name in maybe_renamed.values():
                row["maybe_renamed"] = True
        else:
            seconds -= old[name] * (speed - 1)
            kind = "slower" if seconds > 0 else "faster"
            middle = sorted(
                (run for run in after if name in times[run["id"]]),
                key=lambda run: times[run["id"]][name],
            )
            row["example"] = _example(middle[len(middle) // 2])
            sums["general"] += old[name] * (speed - 1)
        sums[kind] += seconds
        files.append(row | {"change": kind, "seconds": seconds})
    files.sort(key=lambda row: (-abs(row["seconds"]), row["file"]))
    return {
        "seconds": sum(new.values()) - sum(old.values()),
        "by_change": dict(sums),
        "speed": speed,
        "files": files[:TOP],
        **{
            when: {
                "first": period[0]["created"],
                "last": period[-1]["created"],
                "runs": len(period),
                "complete": sum(run["reports"] == "complete" for run in period),
            }
            for when, period in (("before", before), ("after", after))
        },
        "renamed": renamed,
        "maybe_renamed": maybe_renamed,
    }


def _doubts(
    runs: list[dict[str, Any]], matrix: tuple | None, now: datetime
) -> dict[str, Any]:
    """What else changed between the two periods, apart from the tests."""
    since = iso(now - BACK - timedelta(days=RECENT_DAYS))
    seen = [run for run in runs if run["created"] >= since]
    versions = {run["blob"] for run in seen if run["blob"]}
    others = {run["matrix"] for run in seen if run["matrix"]} - {matrix}
    return {
        "workflow_versions": len(versions),
        "workflow_unknown": sum(
            not run["blob"] for run in seen if run["state"] == "complete"
        ),
        # The jobs or runners that differ from the compared ones.
        "other_jobs": sorted(
            {
                f"{name} on {on}"
                for other in others
                for name, on in set(other) ^ set(matrix or ())
            }
        ),
        "started_again": sum(run["state"] == "started again" for run in seen),
        "incomplete": sum(
            "incomplete" in (run["state"], run["reports"]) for run in seen
        ),
    }


def suite_growth(
    db: sqlite3.Connection, repo: Repo, now: datetime
) -> dict[str, Any] | None:
    """For each workflow with junit files: its full runs by day and week, and the growth."""
    if not has_suite(repo):
        return None
    found = {}
    for workflow, runs in _load(db, repo, iso(now - SUITE_WINDOW), iso(now)).items():
        with_times = [run for run in runs if run["reports"] in ("complete", "unknown")]
        times = _module_times(db, repo.name, with_times)
        for run in runs:
            run["modules"] = times.get(run["id"]) or None
            if run["modules"] is None and run["reports"]:
                run["reports"] = "incomplete"  # marked as read, but there is no test
            run["test_seconds"] = (
                sum(run["modules"].values()) if run["modules"] else None
            )
        recent = iso(now - timedelta(days=RECENT_DAYS))
        usual = Counter(
            run["matrix"] for run in runs if run["matrix"] and run["created"] >= recent
        ).most_common(1)
        matrix = usual[0][0] if usual else None

        def by(key: Callable[[str], str]) -> dict[str, dict[str, Any]]:
            groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for run in runs:
                groups[key(run["created"])].append(run)
            return {name: _period(group, matrix) for name, group in groups.items()}

        found[workflow] = {
            "jobs": hashlib.sha256(repr(matrix).encode()).hexdigest()[:12]
            if matrix
            else None,
            "days": by(lambda created: created[:10]),
            # Monday's date.
            "weeks": by(
                lambda created: (
                    (day := parse_time(created)) - timedelta(days=day.weekday())
                )
                .date()
                .isoformat()
            ),
            "growth": _growth(runs, matrix, now) | {"peak": _peak(runs, matrix, now)},
            "changes": _changes(db, repo, runs, now),
            "doubts": _doubts(runs, matrix, now),
        }
    return found

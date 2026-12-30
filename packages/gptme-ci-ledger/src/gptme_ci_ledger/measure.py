"""Turn the ledger into the numbers and the guards."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from bisect import bisect_left, insort
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from .collect import COSTS, KIND, UNKNOWN_MINUTES, module_of
from .config import GUARDS, Config, Repo
from .github import iso, parse_time

STAGES = ("draft", "pr", "queue", "master", "nightly", "deploy", "other")
WEEK = timedelta(days=7)
FORTNIGHT = timedelta(days=14)
#: Full runs needed before a test has a usual time.
MIN_HISTORY = 5


def run_minutes(
    db: sqlite3.Connection, repo: str, start: str, end: str
) -> list[dict[str, Any]]:
    """Every run that can have cost something, with its minutes read or estimated.

    An unread run gets the mean of the read runs of its kind.
    """
    rows = [
        dict(row)
        for row in db.execute(
            f"SELECT *, {KIND} AS outcome FROM runs "
            f"WHERE repo = ? AND created >= ? AND created < ? AND {COSTS} ORDER BY created",
            (repo, start, end),
        )
    ]
    read: dict[tuple, list[float]] = defaultdict(list)
    for row in rows:
        if row["minutes"] is not None:
            read[row["workflow"], row["stage"], row["outcome"]].append(row["minutes"])
    for row in rows:
        row["estimated"] = row["minutes"] is None
        if row["estimated"]:
            same = read.get((row["workflow"], row["stage"], row["outcome"]))
            row["minutes"] = statistics.fmean(same) if same else UNKNOWN_MINUTES
    return rows


def _merged(db: sqlite3.Connection, repo: str, start: str, end: str) -> list[str]:
    return [
        row["merged"]
        for row in db.execute(
            "SELECT merged FROM prs WHERE repo = ? AND merged >= ? AND merged < ?",
            (repo, start, end),
        )
    ]


def cost(
    db: sqlite3.Connection, repo: Repo, runs: list[dict[str, Any]], now: datetime
) -> dict[str, Any]:
    """Runner minutes per merged PR over the last seven days, by stage and by day."""
    start, end = iso(now - WEEK), iso(now)
    week = [run for run in runs if run["created"] >= start]
    merged = len(_merged(db, repo.name, start, end))
    by_stage = {
        stage: sum(run["minutes"] for run in week if run["stage"] == stage)
        for stage in STAGES
    }
    days: dict[str, dict[str, float]] = {}
    for run in runs:
        day = days.setdefault(run["created"][:10], {"minutes": 0.0, "merged": 0})
        day["minutes"] += run["minutes"]
    for when in _merged(db, repo.name, iso(now - FORTNIGHT), end):
        days.setdefault(when[:10], {"minutes": 0.0, "merged": 0})["merged"] += 1
    row = db.execute(
        "SELECT minutes FROM budgets WHERE repo = ?", (repo.name,)
    ).fetchone()
    return {
        "value": sum(by_stage.values()) / merged if merged else None,
        "budget": row["minutes"] if row else repo.budget,
        "minutes": sum(by_stage.values()),
        "merged": merged,
        "stages": by_stage,
        "days": days,
        "read_share": (
            sum(not run["estimated"] for run in week) / len(week) if week else None
        ),
    }


def repeats(repo: Repo, week: list[dict[str, Any]]) -> dict[str, Any]:
    """Runs of a workflow on a tree it had already passed.

    A pull request's run tests the merge with its base, which GitHub does not name.
    So two runs on one pull request count when the branch's own tree is the same.
    A green draft proves nothing later: many workflows skip their long jobs there.
    A workflow that publishes something has to run on master, whatever passed before.
    """
    order = {"draft": 0, "pr": 1, "queue": 2, "master": 2}
    green: dict[tuple[str, str], list[tuple[int, str, int]]] = defaultdict(list)
    for run in week:
        if run["conclusion"] == "success" and run["tree"] and run["stage"] in order:
            green[run["workflow"], run["tree"]].append(
                (run["id"], run["completed"], order[run["stage"]])
            )
    repeated: dict[str, float] = defaultdict(float)
    for run in week:
        if not run["tree"] or run["stage"] not in order:
            continue
        if run["stage"] == "master" and run["workflow"] in repo.publish_on_master:
            continue
        partial = run["workflow"] in repo.partial_on_pr
        for other, completed, stage in green[run["workflow"], run["tree"]]:
            # A pull request's partial run doesn't make the queue's full run a repeat.
            if (
                other != run["id"]
                and completed <= run["created"]
                and (stage >= order[run["stage"]] or (stage and not partial))
            ):
                repeated[run["workflow"]] += run["minutes"]
                break
    total = sum(run["minutes"] for run in week)
    return {
        "value": sum(repeated.values()) / total if total else None,
        "workflows": dict(sorted(repeated.items(), key=lambda kv: -kv[1])[:5]),
    }


def false_alarms(
    db: sqlite3.Connection, repo: Repo, runs: list[dict[str, Any]]
) -> dict[str, Any]:
    """Tests that failed and then passed with nothing changed, and how often."""
    failed: dict[tuple[int, int], set[str]] = defaultdict(set)
    for row in db.execute(
        "SELECT run, attempt, test FROM failures WHERE repo = ?", (repo.name,)
    ):
        failed[row["run"], row["attempt"]].add(row["test"])
    # Outside pull requests the tree says exactly what was tested.
    exact = ("queue", "master", "nightly")
    green: dict[tuple[str, str], str] = {}
    for success in runs:
        if (
            success["stage"] in exact
            and success["conclusion"] == "success"
            and success["tree"]
        ):
            key = (success["workflow"], success["tree"])
            green[key] = max(green.get(key, ""), success["created"])
    by_id = {run["id"]: run for run in runs}
    count: dict[str, int] = defaultdict(int)
    alarms: set[tuple[int, str]] = set()
    for (run_id, attempt), tests in failed.items():
        run = by_id.get(run_id)
        if run is None:
            continue
        retried = attempt < run["attempt"] and run["conclusion"] == "success"
        passed = (
            run["stage"] in exact
            and green.get((run["workflow"], run["tree"]), "") > run["completed"]
        )
        # A later attempt that failed elsewhere says nothing: the job of this test
        # may not have run again.
        if retried or passed:
            alarms.update((run_id, test) for test in tests)
    # Per test function: the parameters of an unstable test fail in turn.
    for _, test in {
        (run, re.sub(r"(\.py::[^\[]+)\[.*", r"\1", t)) for run, t in alarms
    }:
        count[test] += 1
    worst = dict(sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))[:10])
    return {
        "value": max(count.values(), default=0),
        "tests": worst,
        "alarms": alarms,
    }


def missed_faults(
    db: sqlite3.Connection,
    repo: Repo,
    alarms: set[tuple[int, str]],
    merged: int,
    since: str,
) -> dict[str, Any] | None:
    """Pull requests stopped by a test that their own run had left out.

    A test that stops several pull requests is counted for the first one only: the
    others met a fault that was already in the queue.
    """
    if not (repo.partial_on_pr and repo.junit_artifacts):
        return None
    missed: dict[int, list[str]] = defaultdict(list)
    unknown = set()
    first: dict[str, int] = {}
    for row in db.execute(
        "SELECT run, test, left_out, pr FROM failures "
        "JOIN runs ON runs.repo = failures.repo AND runs.id = failures.run "
        "WHERE failures.repo = ? AND stage = 'queue' AND created >= ? AND pr IS NOT NULL "
        "ORDER BY created",
        (repo.name, since),
    ):
        if (row["run"], row["test"]) in alarms:
            continue
        if row["left_out"] is None:
            unknown.add(row["pr"])
        elif row["left_out"] and first.setdefault(row["test"], row["pr"]) == row["pr"]:
            missed[row["pr"]].append(row["test"])
    return {
        # Under 100 merges one miss would already be over the limit.
        "value": len(missed) / max(merged, 100),
        "prs": {pr: sorted(set(tests))[:5] for pr, tests in missed.items()},
        "unknown": len(unknown - set(missed)),
    }


def _sorted_median(values: list[float]) -> float:
    n = len(values)
    mid = n // 2
    if n & 1:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def slower_tests(
    db: sqlite3.Connection, repo: Repo, now: datetime
) -> dict[str, Any] | None:
    """Seconds each recent pull request added to the full run.

    A module counts as slower when all of the next three full runs, the PR's own
    included, are above its median of the 14 days before, and the run just before
    was not. A generally slow machine is taken out first.
    """
    if not repo.junit_artifacts:
        return None
    since_full = iso(now - FORTNIGHT - timedelta(days=3))
    recent_cutoff = iso(now - timedelta(days=3))
    full = db.execute(
        "SELECT id, pr, created, workflow FROM runs WHERE repo = ? AND tests_read = 1 "
        "AND created >= ? ORDER BY created",
        (repo.name, since_full),
    ).fetchall()
    if not full:
        return {"value": 0.0, "prs": {}, "runs": 0}
    modules: dict[int, dict[str, float]] = defaultdict(dict)
    for row in db.execute(
        "SELECT t.run, t.name, t.seconds "
        "FROM runs r "
        "JOIN test_times t ON t.repo = r.repo AND t.run = r.id "
        "WHERE r.repo = ? AND r.tests_read = 1 AND r.created >= ? "
        "AND instr(t.name, '::') = 0",
        (repo.name, since_full),
    ):
        modules[row["run"]][row["name"]] = row["seconds"]
    full = [run for run in full if modules[run["id"]]]
    by_workflow: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for run in full:
        by_workflow[run["workflow"]].append(run)
    wf_idx: dict[str, int] = defaultdict(int)
    wf_left: dict[str, int] = defaultdict(int)
    wf_window: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    added: dict[int, dict[str, Any]] = {}
    for run in full:
        wf = run["workflow"]
        same = by_workflow[wf]
        i = wf_idx[wf]
        wf_idx[wf] = i + 1
        window = wf_window[wf]
        if i > 0:
            for name, seconds in modules[same[i - 1]["id"]].items():
                insort(window[name], seconds)
        if i < MIN_HISTORY or i + 2 >= len(same):
            continue
        if run["pr"] is None or run["created"] < recent_cutoff:
            continue
        oldest = iso(parse_time(run["created"]) - FORTNIGHT)
        left = wf_left[wf]
        while left < i and same[left]["created"] < oldest:
            for name, seconds in modules[same[left]["id"]].items():
                vals = window[name]
                del vals[bisect_left(vals, seconds)]
                if not vals:
                    del window[name]
            left += 1
        wf_left[wf] = left
        if i - left < MIN_HISTORY:
            continue
        a0 = modules[same[i]["id"]]
        a1 = modules[same[i + 1]["id"]]
        a2 = modules[same[i + 2]["id"]]
        before = modules[same[i - 1]["id"]]
        common = a0.keys() & a1.keys() & a2.keys()
        ratios = []
        candidates = []
        for name in common:
            min_after = min(a0[name], a1[name], a2[name])
            hist_vals = window.get(name)
            base = _sorted_median(hist_vals) if hist_vals else 0.0
            if base >= 1:
                ratios.append(min_after / base)
            candidates.append((name, min_after, base))
        speed = max(1.0, statistics.median(ratios)) if ratios else 1.0
        growth = {}
        for name, min_after, base in candidates:
            level = min_after / speed
            if level - base >= 1 and before.get(name, 0.0) < (level + base) / 2:
                growth[name] = level - base
        if total := sum(growth.values()):
            worst = sorted(growth, key=lambda name: -growth[name])[:5]
            row = added.setdefault(
                run["pr"], {"seconds": 0.0, "modules": {}, "tests": []}
            )
            row["seconds"] += total
            for name in worst:
                row["modules"][name] = row["modules"].get(name, 0.0) + growth[name]
            slow_tests = {
                r["name"]: r["seconds"]
                for r in db.execute(
                    "SELECT name, seconds FROM test_times "
                    "WHERE repo = ? AND run = ? AND instr(name, '::') > 0",
                    (repo.name, run["id"]),
                )
            }
            for test in sorted(
                (t for t in slow_tests if module_of(t) in worst),
                key=lambda t: -slow_tests[t],
            )[:5]:
                if test not in row["tests"]:
                    row["tests"].append(test)
    return {
        "value": max((pr["seconds"] for pr in added.values()), default=0.0),
        "prs": added,
        "runs": len(full),
    }


def _breaches(repo: Repo, numbers: dict[str, Any], limits: dict[str, float]) -> dict:
    """How far each guard is towards its limit: above 1 it is broken."""
    found = {}
    c = numbers["cost"]
    if c["value"] is not None and c["budget"]:
        limit = c["budget"] * (1 + limits["cost_over_budget"])
        found["cost"] = (
            c["value"] / limit,
            f"{c['value']:.0f} runner minutes per merged PR in 7 days; "
            f"the budget is {c['budget']:.0f}",
        )
    r = numbers["repeats"]
    if r["value"] is not None:
        found["repeats"] = (
            r["value"] / limits["repeat_share"],
            f"{r['value']:.1%} of runner time tested a tree that had already passed; "
            f"most in {', '.join(r['workflows']) or 'none'}",
        )
    f = numbers["false_alarms"]
    # The limit itself already counts: "three times in 14 days".
    often = [t for t, n in f["tests"].items() if n >= limits["false_alarms"]]
    found["false_alarms"] = (
        (f["value"] + 0.5) / limits["false_alarms"],
        f"failed and then passed unchanged in 14 days: {', '.join(often) or 'none'}",
    )
    if m := numbers["missed_faults"]:
        found["missed_faults"] = (
            m["value"] / limits["missed_per_merge"],
            "the full run failed on a test the PR's own run had left out: "
            + (", ".join(f"#{pr}" for pr in m["prs"]) or "none"),
        )
    if s := numbers["slower_tests"]:
        found["slower_tests"] = (
            s["value"] / limits["slower_seconds"],
            "seconds added to the full test run: "
            + (
                ", ".join(
                    f"#{pr} {row['seconds']:.0f}"
                    for pr, row in s["prs"].items()
                    if row["seconds"] > limits["slower_seconds"]
                )
                or "none over the limit"
            ),
        )
    return {
        name: {
            "ratio": round(found[name][0], 3),
            "broken": found[name][0] > 1,
            "enabled": name in repo.guards,
            "summary": found[name][1],
        }
        for name in GUARDS
        if name in found
    }


def report(db: sqlite3.Connection, config: Config, now: datetime) -> dict[str, Any]:
    repos = {}
    for repo in config.repos:
        fortnight = iso(now - FORTNIGHT)
        runs = run_minutes(db, repo.name, fortnight, iso(now))
        if not runs:
            continue
        week = [run for run in runs if run["created"] >= iso(now - WEEK)]
        alarms = false_alarms(db, repo, runs)
        merged = len(_merged(db, repo.name, fortnight, iso(now)))
        numbers: dict[str, Any] = {
            "cost": cost(db, repo, runs, now),
            "repeats": repeats(repo, week),
            "false_alarms": alarms,
            "missed_faults": missed_faults(
                db, repo, alarms.pop("alarms"), merged, fortnight
            ),
            "slower_tests": slower_tests(db, repo, now),
        }
        numbers["guards"] = _breaches(repo, numbers, config.limits)
        repos[repo.name] = numbers
    return {"generated_at": now.isoformat(), "repos": repos}


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=1, sort_keys=True) + "\n"

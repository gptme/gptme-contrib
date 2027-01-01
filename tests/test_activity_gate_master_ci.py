"""Regression tests for master-CI event filtering in activity-gate.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "activity-gate.sh"

FAKE_GH = r"""#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from urllib.parse import parse_qsl, urlsplit

argv = sys.argv[1:]
if argv[:1] == ["api"] and "/actions/runs?" in argv[1]:
    if os.environ.get("TEST_REFUSED", "no-such") in argv[1]:
        print('{"message": "API rate limit exceeded", "status": "403"}')
        raise SystemExit(1)
    query = dict(parse_qsl(urlsplit(argv[1]).query, strict_parsing=True))
    runs = json.loads(os.environ.get("TEST_MASTER_RUNS", "[]"))
    assert query["branch"] in ("master", "main")
    if "event" in query:
        runs = [run for run in runs if run.get("event") == query["event"]]
    if "status" in query:
        runs = [run for run in runs if run.get("conclusion") == query["status"]]
    # Fail loudly on a malformed window, so a regression there is not ignored.
    since = re.fullmatch(r">=(\d{4}-\d\d-\d\d)", query["created"])[1]
    runs = [run for run in runs if run.get("createdAt", "") >= since]
    answer = {
        "workflow_runs": [
            {
                "id": run["databaseId"],
                "name": run["name"],
                "conclusion": run["conclusion"],
                "created_at": run["createdAt"],
                "event": run["event"],
            }
            for run in runs[: int(query["per_page"])]
        ]
    }
    jq = ["jq", "-c", argv[argv.index("--jq") + 1]]
    raise SystemExit(subprocess.run(jq, input=json.dumps(answer), text=True).returncode)
if argv[:2] in (["pr", "list"], ["issue", "list"]):
    print("[]")
    raise SystemExit(0)
if argv and argv[0] == "api":
    path = argv[1] if len(argv) > 1 else ""
    jobs_by_run = json.loads(os.environ.get("TEST_MASTER_JOBS", "{}"))
    marker = "/actions/runs/"
    if marker in path and path.rstrip("/").endswith("/jobs"):
        run_id = path.split(marker, 1)[1].split("/", 1)[0]
        payload = jobs_by_run.get(run_id)
        if payload is not None:
            print(json.dumps(payload))
    raise SystemExit(0)
raise SystemExit(0)
"""


def _run_gate(
    tmp_path: Path,
    runs: list[dict],
    jobs: dict[int | str, dict] | None = None,
) -> subprocess.CompletedProcess[str]:
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}:{env['PATH']}"
    env["TEST_MASTER_RUNS"] = json.dumps(runs)
    env["GH_CACHE_TTL_RUN"] = "0"
    if jobs is not None:
        env["TEST_MASTER_JOBS"] = json.dumps({str(k): v for k, v in jobs.items()})
    return subprocess.run(
        [
            str(SCRIPT),
            "--author",
            "test-author",
            "--repo",
            "owner/repo",
            "--state-dir",
            str(tmp_path / "state"),
            "--format",
            "jsonl",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _run(
    run_id: int,
    event: str,
    *,
    conclusion: str = "failure",
    name: str | None = None,
    # Default to inside the gate's 3-day --created window so the fake gh's
    # (real-contract) window filter does not drop fixtures as they age.
    created_at: str | None = None,
) -> dict:
    if created_at is None:
        created_at = (datetime.now(timezone.utc) - timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    return {
        "databaseId": run_id,
        "name": name or f"workflow-{event}",
        "conclusion": conclusion,
        "createdAt": created_at,
        "event": event,
    }


def _ts(seconds_ago: int, *, fractional: bool = False) -> str:
    """Fixture timestamp relative to now, so tests stay inside the gate's
    3-day --created window regardless of when they run (hermetic suite)."""
    t = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).replace(
        microsecond=0
    )
    base = t.strftime("%Y-%m-%dT%H:%M:%S")
    return base + (".000Z" if fractional else "Z")


def _failed_run(run_id: int, event: str) -> dict:
    return _run(run_id, event)


def test_detached_events_are_not_reported_as_master_ci(tmp_path: Path) -> None:
    """Detached/manual events associated with master are not regressions."""
    runs = [
        _failed_run(101, "dynamic"),
        _failed_run(102, "workflow_dispatch"),
        _failed_run(103, "repository_dispatch"),
        _failed_run(111, "issues"),
        _failed_run(112, "issue_comment"),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 1, result.stderr
    assert result.stdout == ""


def test_branch_health_events_are_reported_as_master_ci(tmp_path: Path) -> None:
    runs = [
        _failed_run(104, "push"),
        _failed_run(105, "schedule"),
        _failed_run(106, "workflow_call"),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(item["type"], item["number"]) for item in items] == [
        ("master_ci_failure", 104),
        ("master_ci_failure", 105),
        ("master_ci_failure", 106),
    ]


def test_nonpush_window_does_not_hide_older_push_failure(tmp_path: Path) -> None:
    """The API event filter runs before the result limit."""
    runs = [
        _failed_run(107, "schedule"),
        _failed_run(108, "workflow_dispatch"),
        _failed_run(109, "dynamic"),
        _failed_run(110, "push"),
    ]

    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert ("master_ci_failure", 110) in [
        (item["type"], item["number"]) for item in items
    ]


def test_newer_success_of_same_workflow_suppresses_stale_failure(
    tmp_path: Path,
) -> None:
    """A recovered Tests run must not re-dispatch 11-day-old failures."""
    runs = [
        _run(
            201,
            "schedule",
            conclusion="failure",
            name="Tests",
            created_at=_ts(2 * 86400),
        ),
        _run(
            202,
            "schedule",
            conclusion="success",
            name="Tests",
            created_at=_ts(3600),
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 1, result.stderr
    assert result.stdout == ""


def test_manual_success_does_not_suppress_push_failure(tmp_path: Path) -> None:
    """Suppression is event-consistent.

    Manual/dispatch runs are excluded as failures because they are unrelated
    to default-branch health; the same reasoning must apply to successes, or
    a workflow_dispatch success would silently clear a real push failure.
    """
    runs = [
        _run(
            601,
            "push",
            conclusion="failure",
            name="Tests",
            created_at=_ts(7200),
        ),
        _run(
            602,
            "workflow_dispatch",
            conclusion="success",
            name="Tests",
            created_at=_ts(3600),
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert ("master_ci_failure", 601) in [
        (item["type"], item["number"]) for item in items
    ]


def test_nightly_failure_is_not_push_ci_master_failure(tmp_path: Path) -> None:
    """Nightly full-suite red must not occupy the push-CI master_ci slot."""
    runs = [
        _run(
            301,
            "schedule",
            conclusion="failure",
            name="Tests (Full — Nightly)",
            created_at=_ts(2 * 86400 + 2406),
        ),
        _run(
            302,
            "schedule",
            conclusion="success",
            name="Tests",
            created_at=_ts(2 * 86400),
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 1, result.stderr
    assert result.stdout == ""


def test_earlier_success_in_same_second_does_not_suppress(tmp_path: Path) -> None:
    """Timestamps must be compared chronologically, not lexicographically.

    The success here is *earlier* (``:29Z`` = 29.000) than the failure
    (``:29.500Z``), but raw string comparison puts it *after* the failure
    because ``Z`` (0x5A) > ``.`` (0x2E). Without normalization this failure
    would be wrongly suppressed; with it, the success is not newer and the
    failure is emitted.
    """
    instant = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
    runs = [
        _run(
            501,
            "schedule",
            conclusion="failure",
            name="Tests",
            created_at=instant.strftime("%Y-%m-%dT%H:%M:%S") + ".500Z",
        ),
        _run(
            502,
            "schedule",
            conclusion="success",
            name="Tests",
            created_at=instant.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert ("master_ci_failure", 501) in [
        (item["type"], item["number"]) for item in items
    ]


def test_same_second_success_is_not_strictly_newer(tmp_path: Path) -> None:
    """Normalization collapses fractional seconds, so equal is not "newer".

    A same-second success must not clear a failure: the sub-second order is
    unrecoverable after normalization and the gate fails closed.
    """
    instant = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
    runs = [
        _run(
            503,
            "schedule",
            conclusion="failure",
            name="Tests",
            created_at=instant.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        _run(
            504,
            "schedule",
            conclusion="success",
            name="Tests",
            created_at=instant.strftime("%Y-%m-%dT%H:%M:%S") + ".000Z",
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert ("master_ci_failure", 503) in [
        (item["type"], item["number"]) for item in items
    ]


def test_unrecovered_tests_failure_is_still_emitted(tmp_path: Path) -> None:
    runs = [
        _run(
            401,
            "schedule",
            conclusion="failure",
            name="Tests",
            created_at=_ts(2 * 86400),
        ),
        _run(
            402,
            "schedule",
            conclusion="success",
            name="Pre-commit",
            created_at=_ts(3600),
        ),
    ]
    result = _run_gate(tmp_path, runs)

    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(item["type"], item["number"]) for item in items] == [
        ("master_ci_failure", 401),
    ]


def _emitted(result: subprocess.CompletedProcess[str]) -> list[int]:
    return [json.loads(line)["number"] for line in result.stdout.splitlines()]


def test_window_edge_dropping_an_old_run_does_not_reemit(tmp_path: Path) -> None:
    """At 00:00 UTC the whole-date window drops the oldest run. The failure is
    the same workflow, so the second gate pass must stay silent."""
    older = _run(501, "push", name="Tests", created_at=_ts(2 * 86400))
    newer = _run(502, "push", name="Tests", created_at=_ts(3600))

    first = _run_gate(tmp_path, [older, newer])
    assert _emitted(first) == [502]  # newest run of the workflow only

    second = _run_gate(tmp_path, [newer])  # older run aged out of the window
    assert second.returncode == 1, second.stdout
    assert second.stdout == ""


def test_still_red_on_a_newer_commit_is_the_same_signal(tmp_path: Path) -> None:
    first = _run_gate(tmp_path, [_run(511, "push", name="Tests", created_at=_ts(7200))])
    assert _emitted(first) == [511]

    second = _run_gate(tmp_path, [_run(512, "push", name="Tests", created_at=_ts(60))])
    assert second.stdout == ""


def test_new_failing_workflow_is_emitted_alone(tmp_path: Path) -> None:
    tests = _run(521, "push", name="Tests", created_at=_ts(7200))
    _run_gate(tmp_path, [tests])

    lint = _run(522, "push", name="Lint", created_at=_ts(60))
    second = _run_gate(tmp_path, [tests, lint])
    assert _emitted(second) == [522]


def test_regression_after_recovery_is_emitted_again(tmp_path: Path) -> None:
    first = _run_gate(
        tmp_path, [_run(531, "push", name="Tests", created_at=_ts(5 * 3600))]
    )
    assert _emitted(first) == [531]

    recovered = _run_gate(
        tmp_path,
        [
            _run(531, "push", name="Tests", created_at=_ts(5 * 3600)),
            _run(
                532,
                "push",
                name="Tests",
                conclusion="success",
                created_at=_ts(3 * 3600),
            ),
        ],
    )
    assert recovered.stdout == ""

    regressed = _run_gate(
        tmp_path,
        [
            _run(
                532,
                "push",
                name="Tests",
                conclusion="success",
                created_at=_ts(3 * 3600),
            ),
            _run(533, "push", name="Tests", created_at=_ts(60)),
        ],
    )
    assert _emitted(regressed) == [533]


def test_fail_pass_fail_between_two_gate_runs_is_emitted_again(tmp_path: Path) -> None:
    """The reviewer's P1: the whole recovery and the next regression happen
    between two gate runs, so the failure set is never empty on the gate's
    side. The success newer than the stored failure still marks a recovery."""
    first = _run_gate(
        tmp_path, [_run(541, "push", name="Tests", created_at=_ts(5 * 3600))]
    )
    assert _emitted(first) == [541]

    second = _run_gate(
        tmp_path,
        [
            _run(541, "push", name="Tests", created_at=_ts(5 * 3600)),
            _run(
                542,
                "push",
                name="Tests",
                conclusion="success",
                created_at=_ts(3 * 3600),
            ),
            _run(543, "push", name="Tests", created_at=_ts(60)),
        ],
    )
    assert _emitted(second) == [543]

    third = _run_gate(
        tmp_path,
        [_run(544, "push", name="Tests", created_at=_ts(30))],
    )
    assert third.stdout == ""  # same signal again: no further re-emit


def test_new_event_failure_is_not_hidden_by_other_event_state(tmp_path: Path) -> None:
    push_failure = _run(551, "push", name="Tests", created_at=_ts(7200))
    assert _emitted(_run_gate(tmp_path, [push_failure])) == [551]
    schedule_failure = _run(553, "schedule", name="Tests", created_at=_ts(60))
    runs = [
        push_failure,
        _run(552, "push", name="Tests", conclusion="success", created_at=_ts(3600)),
        schedule_failure,
    ]
    assert _emitted(_run_gate(tmp_path, runs)) == [553]
    assert _run_gate(tmp_path, runs).stdout == ""


def test_empty_failure_observation_does_not_clear_open_signal(tmp_path: Path) -> None:
    failure = _run(561, "schedule", name="Tests", created_at=_ts(7200))
    assert _emitted(_run_gate(tmp_path, [failure])) == [561]

    # Failure lane is temporarily empty, but a different workflow still returns.
    unrelated = _run(
        562, "push", name="Lint", conclusion="success", created_at=_ts(3600)
    )
    assert _run_gate(tmp_path, [unrelated]).stdout == ""
    assert _run_gate(tmp_path, [failure, unrelated]).stdout == ""


def test_partial_failure_set_preserves_missing_workflow(tmp_path: Path) -> None:
    tests = _run(571, "schedule", name="Tests", created_at=_ts(7200))
    lint = _run(572, "push", name="Lint", created_at=_ts(3600))
    assert _emitted(_run_gate(tmp_path, [tests, lint])) == [572, 571]

    assert _run_gate(tmp_path, [lint]).stdout == ""
    assert _run_gate(tmp_path, [tests, lint]).stdout == ""


def test_success_without_failure_in_window_clears_only_matching_signal(
    tmp_path: Path,
) -> None:
    tests = _run(581, "push", name="Tests", created_at=_ts(7200))
    lint = _run(582, "push", name="Lint", created_at=_ts(7200))
    _run_gate(tmp_path, [tests, lint])
    success = _run(
        583, "push", name="Tests", conclusion="success", created_at=_ts(3600)
    )
    assert _run_gate(tmp_path, [success]).stdout == ""
    state = json.loads((tmp_path / "state" / "owner-repo-master-ci.state").read_text())
    assert json.dumps(["Tests", "push"], separators=(",", ":")) not in state
    assert json.dumps(["Lint", "push"], separators=(",", ":")) in state

    regression = _run(584, "push", name="Tests", created_at=_ts(60))
    assert _emitted(_run_gate(tmp_path, [regression, lint])) == [584]


def test_wrong_event_or_older_success_does_not_clear_signal(tmp_path: Path) -> None:
    failure = _run(591, "schedule", name="Tests", created_at=_ts(7200))
    _run_gate(tmp_path, [failure])
    wrong_event = _run(
        592, "push", name="Tests", conclusion="success", created_at=_ts(3600)
    )
    older = _run(
        593, "schedule", name="Tests", conclusion="success", created_at=_ts(10800)
    )
    assert _run_gate(tmp_path, [wrong_event, older]).stdout == ""
    assert _run_gate(tmp_path, [failure]).stdout == ""


def test_stale_observation_does_not_rewind_failure_timestamp(tmp_path: Path) -> None:
    newest = _run(611, "push", name="Tests", created_at=_ts(3600))
    assert _emitted(_run_gate(tmp_path, [newest])) == [611]
    stale = _run(610, "push", name="Tests", created_at=_ts(10800))
    assert _run_gate(tmp_path, [stale]).stdout == ""

    # A cached failure must not make an earlier success look like recovery.
    earlier_success = _run(
        612, "push", name="Tests", conclusion="success", created_at=_ts(7200)
    )
    assert _run_gate(tmp_path, [newest, earlier_success]).stdout == ""


def _jobs(*entries: tuple[str, list[str]]) -> dict:
    """Build a ``gh api .../jobs`` payload from (conclusion, step_conclusions)."""
    jobs = []
    for i, (conclusion, step_conclusions) in enumerate(entries):
        jobs.append(
            {
                "name": f"job-{i}",
                "status": "completed",
                "conclusion": conclusion,
                "steps": [
                    {"name": f"step-{j}", "conclusion": c}
                    for j, c in enumerate(step_conclusions)
                ],
            }
        )
    return {"jobs": jobs}


# Shape of gptme/gptme Build run 46727157158 (2026-12-01): macOS PyInstaller
# cancelled in queue (no steps), Ubuntu+Docker succeeded, change-detect skipped.
_CANCELLED_ONLY = _jobs(
    ("cancelled", []),
    ("success", ["success"]),
    ("skipped", []),
)
_REAL_FAILURE = _jobs(
    ("failure", ["success", "failure"]),
    ("skipped", []),
)


def test_cancelled_only_never_started_is_not_master_ci(tmp_path: Path) -> None:
    """A superseded queued leg is infra, not a master regression."""
    runs = [_run(701, "push", name="Build")]
    result = _run_gate(tmp_path, runs, jobs={701: _CANCELLED_ONLY})
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""


def test_cancelled_only_does_not_occupy_workflow_state(tmp_path: Path) -> None:
    """Filtering must happen before state write, or a later real failure is silent."""
    cancelled = _run(801, "push", name="Build", created_at=_ts(7200))
    first = _run_gate(tmp_path, [cancelled], jobs={801: _CANCELLED_ONLY})
    assert first.stdout == ""

    real = _run(802, "push", name="Build", created_at=_ts(60))
    second = _run_gate(
        tmp_path,
        [cancelled, real],
        jobs={801: _CANCELLED_ONLY, 802: _REAL_FAILURE},
    )
    assert _emitted(second) == [802]


def test_genuine_failure_job_still_emits(tmp_path: Path) -> None:
    """Docs run 46650450571 shape: a job concluded failure keeps the emit."""
    runs = [_run(901, "push", name="Docs")]
    result = _run_gate(tmp_path, runs, jobs={901: _REAL_FAILURE})
    assert _emitted(result) == [901]


def test_cancelled_job_that_ran_a_step_still_emits(tmp_path: Path) -> None:
    """A mid-run cancel (step conclusions present) is not the queued-leg case."""
    mid_run = _jobs(
        ("cancelled", ["success", "cancelled"]),
        ("success", ["success"]),
    )
    result = _run_gate(tmp_path, [_run(911, "push", name="Build")], jobs={911: mid_run})
    assert _emitted(result) == [911]


def test_cancelled_without_a_success_still_emits(tmp_path: Path) -> None:
    """No successful job means the run verified nothing — keep the signal."""
    all_cancelled = _jobs(("cancelled", []), ("cancelled", []))
    result = _run_gate(
        tmp_path,
        [_run(921, "push", name="Build")],
        jobs={921: all_cancelled},
    )
    assert _emitted(result) == [921]


def test_failure_sibling_of_a_cancelled_job_still_emits(tmp_path: Path) -> None:
    mixed = _jobs(
        ("failure", ["failure"]),
        ("cancelled", []),
        ("success", ["success"]),
    )
    result = _run_gate(tmp_path, [_run(931, "push", name="Build")], jobs={931: mixed})
    assert _emitted(result) == [931]


def test_empty_jobs_payload_fails_closed(tmp_path: Path) -> None:
    """Jobs API miss must not hide a conclusion=failure run (existing tests rely on this)."""
    result = _run_gate(tmp_path, [_run(941, "push", name="Build")])
    assert _emitted(result) == [941]


def test_a_refused_listing_does_not_hide_a_failure(tmp_path: Path, monkeypatch) -> None:
    """`gh api` prints the body of an HTTP error; it must not spoil the other lists."""
    monkeypatch.setenv("TEST_REFUSED", "status=success")
    result = _run_gate(tmp_path, [_run(1, "push")])
    assert "master_ci_failure" in result.stdout

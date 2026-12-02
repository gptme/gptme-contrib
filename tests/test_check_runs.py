"""Tests for gptme_review.check_runs.latest_checks."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "packages"
    / "gptme-review"
    / "src"
    / "gptme_review"
    / "check_runs.py"
)
spec = importlib.util.spec_from_file_location("gptme_review_check_runs", MODULE_PATH)
assert spec is not None and spec.loader is not None
check_runs = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = check_runs
spec.loader.exec_module(check_runs)

latest_checks = check_runs.latest_checks


def _check(
    name: str,
    conclusion: str,
    started_at: str,
    workflow: str = "Tests",
) -> dict[str, Any]:
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED",
        "conclusion": conclusion,
        "startedAt": started_at,
        "completedAt": started_at,
    }


def test_latest_checks_ignores_superseded_cancelled_run() -> None:
    # A second pull_request run at the same head cancels the first; branch
    # protection only evaluates the newest run per context.
    kept = latest_checks(
        [
            _check("Detect changes", "CANCELLED", "2026-12-01T22:36:53Z"),
            _check("Detect changes", "SUCCESS", "2026-12-02T00:41:17Z"),
        ]
    )
    assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def test_latest_checks_keeps_unsuperseded_cancelled_run() -> None:
    kept = latest_checks(
        [_check("test-workspace", "CANCELLED", "2026-12-01T22:37:25Z")]
    )
    assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def test_latest_checks_keeps_newest_failure() -> None:
    # Latest run wins: an older success does not mask a newer failure.
    kept = latest_checks(
        [
            _check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z"),
            _check("test-workspace", "FAILURE", "2026-12-02T00:41:17Z"),
        ]
    )
    assert [c["conclusion"] for c in kept] == ["FAILURE"]


def test_latest_checks_keeps_a_queued_rerun_with_unset_start_time() -> None:
    # A queued CheckRun serialises its unset start as Go's zero time. It must
    # not be outranked by the older completed run in the same context: the
    # caller has to see the pending run and fail closed, not report green on
    # the superseded result.
    queued = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "QUEUED",
        "conclusion": "",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "0001-01-01T00:00:00Z",
    }
    kept = latest_checks(
        [_check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z"), queued]
    )
    assert queued in kept
    assert any(c.get("status") != "COMPLETED" for c in kept)


def test_latest_checks_treats_unix_epoch_start_as_unset() -> None:
    queued = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "QUEUED",
        "conclusion": "",
        "startedAt": "1970-01-01T00:00:00Z",
    }
    kept = latest_checks(
        [_check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z"), queued]
    )
    assert queued in kept


def test_latest_checks_does_not_collapse_same_job_in_different_workflows() -> None:
    # Two workflows can both have a "Detect changes" job; a cancelled one is
    # not superseded by a success in a different workflow.
    kept = latest_checks(
        [
            _check("Detect changes", "CANCELLED", "2026-12-01T22:36:53Z", "Pre-commit"),
            _check("Detect changes", "SUCCESS", "2026-12-01T22:36:54Z", "Tests"),
        ]
    )
    assert len(kept) == 2

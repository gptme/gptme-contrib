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
    assert kept == [queued]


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


def test_latest_checks_queued_rerun_wins_regardless_of_input_order() -> None:
    # The rollup's order is not a contract; a pending run must win the context
    # in either order so the caller cannot be handed the superseded success.
    queued = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "QUEUED",
        "conclusion": "",
        "startedAt": "0001-01-01T00:00:00Z",
    }
    older = _check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z")
    for order in ([older, queued], [queued, older]):
        kept = latest_checks(order)
        assert kept == [queued]


def test_latest_checks_drops_a_run_cancelled_before_it_started() -> None:
    # A re-triggered workflow cancels jobs that were still queued; those carry
    # conclusion CANCELLED, an unset startedAt and a real completedAt. They are
    # the *older* run and must not keep CI red after the rerun succeeds.
    cancelled_before_start = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-01T22:36:53Z",
    }
    kept = latest_checks(
        [
            cancelled_before_start,
            _check("Detect changes", "SUCCESS", "2026-12-02T00:41:17Z"),
        ]
    )
    assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def test_latest_checks_orders_by_run_id_when_lifecycles_overlap() -> None:
    # A re-trigger can start the new job before GitHub cancels the old queued
    # one, so the new run's startedAt precedes the old run's completedAt. The
    # creation-ordered job id decides; comparing mixed timestamps would keep
    # the superseded CANCELLED run and re-deadlock CI.
    cancelled_before_start = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-01T22:36:55Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/1/job/100",
    }
    rerun = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        "startedAt": "2026-12-01T22:36:51Z",
        "completedAt": "2026-12-01T22:38:00Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/2/job/200",
    }
    for order in ([cancelled_before_start, rerun], [rerun, cancelled_before_start]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def test_latest_checks_fails_closed_on_overlap_without_run_ids() -> None:
    # Same overlapping lifecycles as the run-id test, but the rollup exposes no
    # databaseId/detailsUrl. The cancellation landed after the sibling started,
    # which a superseded queued job and a hand-cancelled queued rerun both
    # produce. Nothing in the rollup tells them apart, so the cancel is kept and
    # the gate fails closed (branch protection evaluates it either way).
    cancelled_before_start = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-01T22:36:55Z",
    }
    rerun = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "SUCCESS",
        "startedAt": "2026-12-01T22:36:51Z",
        "completedAt": "2026-12-01T22:38:00Z",
    }
    for order in ([cancelled_before_start, rerun], [rerun, cancelled_before_start]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def test_latest_checks_never_mixes_start_and_completion_instants() -> None:
    # Two runs that both started: creation order is preserved by startedAt, so
    # a later start wins even when the older run completed later.
    older = _check("test-workspace", "SUCCESS", "2026-12-01T22:36:51Z")
    older["completedAt"] = "2026-12-01T22:40:00Z"
    newer = _check("test-workspace", "FAILURE", "2026-12-01T22:39:00Z")
    newer["completedAt"] = "2026-12-01T22:39:30Z"
    for order in ([older, newer], [newer, older]):
        assert [c["conclusion"] for c in latest_checks(order)] == ["FAILURE"]


def test_latest_checks_run_id_keeps_a_pending_rerun() -> None:
    older = dict(
        _check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z"),
        detailsUrl="https://github.com/o/r/actions/runs/1/job/100",
    )
    queued = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "QUEUED",
        "conclusion": "",
        "startedAt": "0001-01-01T00:00:00Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/2/job/200",
    }
    for order in ([older, queued], [queued, older]):
        assert latest_checks(order) == [queued]


def test_latest_checks_keeps_a_lone_run_cancelled_before_it_started() -> None:
    cancelled_before_start = {
        "__typename": "CheckRun",
        "name": "Detect changes",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-01T22:36:53Z",
    }
    kept = latest_checks([cancelled_before_start])
    assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def test_latest_checks_never_collapses_a_statuscontext_into_a_check_run() -> None:
    # A legacy StatusContext carries `context`, not `name`. It must pass through
    # untouched so a green status cannot shadow a failing check run that happens
    # to share its label (and whose check suite has no workflowName).
    status = {
        "__typename": "StatusContext",
        "context": "test-workspace",
        "state": "SUCCESS",
    }
    failing = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "",
        "status": "COMPLETED",
        "conclusion": "FAILURE",
        "startedAt": "2026-12-01T22:37:25Z",
        "completedAt": "2026-12-01T22:39:00Z",
    }
    for order in ([status, failing], [failing, status]):
        kept = latest_checks(order)
        assert status in kept
        assert failing in kept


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


def test_latest_checks_keeps_a_rerun_cancelled_by_hand() -> None:
    # A queued rerun can be cancelled manually, with no newer sibling behind it.
    # Branch protection then evaluates the CANCELLED run, so the gate must keep
    # it and fail closed instead of reporting the older success as current.
    older = _check("test-workspace", "SUCCESS", "2026-12-01T22:37:25Z")
    older["completedAt"] = "2026-12-01T22:40:00Z"
    cancelled_rerun = {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-01T22:41:00Z",
    }
    for order in ([older, cancelled_rerun], [cancelled_rerun, older]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def _ids(name: str, conclusion: str, started_at: str, url: str) -> dict[str, Any]:
    return {**_check(name, conclusion, started_at), "detailsUrl": url}


def test_latest_checks_newer_skipped_does_not_launder_older_failure() -> None:
    for order in (1, -1):
        kept = latest_checks(
            [
                _check("test", "FAILURE", "2026-12-01T22:37:25Z"),
                _check("test", "SKIPPED", "2026-12-02T00:41:17Z"),
            ][::order]
        )
        assert [c["conclusion"] for c in kept] == ["FAILURE"]


def test_latest_checks_newer_neutral_does_not_launder_older_failure() -> None:
    for order in (1, -1):
        kept = latest_checks(
            [
                _check("test", "FAILURE", "2026-12-01T22:37:25Z"),
                _check("test", "NEUTRAL", "2026-12-02T00:41:17Z"),
            ][::order]
        )
        assert [c["conclusion"] for c in kept] == ["FAILURE"]


def test_latest_checks_newer_success_replaces_older_failure() -> None:
    kept = latest_checks(
        [
            _check("test", "FAILURE", "2026-12-01T22:37:25Z"),
            _check("test", "SUCCESS", "2026-12-02T00:41:17Z"),
        ]
    )
    assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def test_latest_checks_newer_skipped_replaces_older_cancelled() -> None:
    kept = latest_checks(
        [
            _check("test", "CANCELLED", "2026-12-01T22:37:25Z"),
            _check("test", "SKIPPED", "2026-12-02T00:41:17Z"),
        ]
    )
    assert [c["conclusion"] for c in kept] == ["SKIPPED"]


def test_latest_checks_never_compares_a_job_id_with_a_run_id() -> None:
    # Job ids and run ids are different sequences: a large run id must not
    # outrank a small-but-newer job id. Fall back to timestamps instead.
    older = _ids(
        "test",
        "SUCCESS",
        "2026-12-01T22:37:25Z",
        "https://github.com/o/r/actions/runs/900000000",
    )
    newer = _ids(
        "test",
        "FAILURE",
        "2026-12-02T00:41:17Z",
        "https://github.com/o/r/actions/runs/1/job/5",
    )
    kept = latest_checks([older, newer])
    assert [c["conclusion"] for c in kept] == ["FAILURE"]


def test_latest_checks_keeps_the_newest_failure_in_every_order() -> None:
    # Regression: a pairwise fold kept an older failure when the newest run was
    # also a failure (a failure-to-failure swap was refused), so that older run
    # became the comparison point and an intermediate SUCCESS won in some
    # rollup orders. The newest run is the failure, so every order must report
    # FAILURE.
    from itertools import permutations

    runs = [
        _check("test", "FAILURE", "2026-12-01T22:37:25Z"),
        _check("test", "SUCCESS", "2026-12-01T23:10:00Z"),
        _check("test", "FAILURE", "2026-12-02T00:41:17Z"),
    ]
    for order in permutations(runs):
        kept = latest_checks(list(order))
        assert [c["conclusion"] for c in kept] == ["FAILURE"]


def test_latest_checks_newer_skipped_keeps_an_intervening_success() -> None:
    # A skip must not launder an older failure, but a SUCCESS between them is a
    # real pass: the newest skip inherits the newest verdict-bearing run.
    runs = [
        _check("test", "FAILURE", "2026-12-01T22:37:25Z"),
        _check("test", "SUCCESS", "2026-12-01T23:10:00Z"),
        _check("test", "SKIPPED", "2026-12-02T00:41:17Z"),
    ]
    for order in (runs, runs[::-1]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def test_latest_checks_is_order_independent_with_a_superseded_cancel() -> None:
    # A cancellation instant and a start instant are different keys, so a
    # pairwise comparator can cycle: superseded-cancel A (cancelled 05:00),
    # FAILURE B (started 12-01, completed 18:00) and SUCCESS C (started 06:00)
    # made every input order pick a different run. The context is decided per
    # set: A was cancelled before C started, so C superseded it, and C started
    # after B.
    from itertools import permutations

    cancelled = {
        "__typename": "CheckRun",
        "name": "test",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": "2026-12-02T05:00:00Z",
    }
    failure = _check("test", "FAILURE", "2026-12-01T00:00:00Z")
    failure["completedAt"] = "2026-12-02T18:00:00Z"
    success = _check("test", "SUCCESS", "2026-12-02T06:00:00Z")
    success["completedAt"] = "2026-12-02T06:30:00Z"
    for order in permutations([cancelled, failure, success]):
        kept = latest_checks(list(order))
        assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def _cancelled_unstarted(completed_at: str, **extra: Any) -> dict[str, Any]:
    return {
        "__typename": "CheckRun",
        "name": "test-workspace",
        "workflowName": "Tests",
        "status": "COMPLETED",
        "conclusion": "CANCELLED",
        "startedAt": "0001-01-01T00:00:00Z",
        "completedAt": completed_at,
        **extra,
    }


def test_latest_checks_keeps_a_cancel_landing_while_the_success_ran() -> None:
    # SUCCESS ran 10:00-10:10; a queued rerun was cancelled at 10:05, after the
    # success had started. Without ids that cannot be told from a hand cancel,
    # so it is kept (in either order) instead of being laundered by the SUCCESS.
    success = {
        **_check("test-workspace", "SUCCESS", "2026-12-02T10:00:00Z"),
        "completedAt": "2026-12-02T10:10:00Z",
    }
    cancelled = _cancelled_unstarted("2026-12-02T10:05:00Z")
    for order in ([success, cancelled], [cancelled, success]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def test_latest_checks_run_ids_decide_a_cancel_landing_mid_run() -> None:
    # Same timestamps as above, but with ids the creation order is known: a
    # higher-id cancel is the newest run and is kept; a lower-id one was the
    # superseded run and is dropped.
    success = {
        **_check("test-workspace", "SUCCESS", "2026-12-02T10:00:00Z"),
        "completedAt": "2026-12-02T10:10:00Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/1/job/100",
    }
    newer_cancel = _cancelled_unstarted(
        "2026-12-02T10:05:00Z",
        detailsUrl="https://github.com/o/r/actions/runs/2/job/200",
    )
    older_cancel = _cancelled_unstarted(
        "2026-12-02T10:05:00Z",
        detailsUrl="https://github.com/o/r/actions/runs/0/job/50",
    )
    for order in ([success, newer_cancel], [newer_cancel, success]):
        assert [c["conclusion"] for c in latest_checks(order)] == ["CANCELLED"]
    for order in ([success, older_cancel], [older_cancel, success]):
        assert [c["conclusion"] for c in latest_checks(order)] == ["SUCCESS"]


def test_latest_checks_run_id_keeps_a_hand_cancel_that_finished_early() -> None:
    # The cancel is the newest run but its instant precedes the older success's
    # completion; the old completion comparison dropped it.
    success = {
        **_check("test-workspace", "SUCCESS", "2026-12-02T11:00:00Z"),
        "completedAt": "2026-12-02T12:30:00Z",
        "detailsUrl": "https://github.com/o/r/actions/runs/1/job/100",
    }
    cancelled = _cancelled_unstarted(
        "2026-12-02T12:10:00Z",
        detailsUrl="https://github.com/o/r/actions/runs/2/job/200",
    )
    for order in ([success, cancelled], [cancelled, success]):
        assert [c["conclusion"] for c in latest_checks(order)] == ["CANCELLED"]


def test_latest_checks_newer_skipped_does_not_launder_a_newer_cancel() -> None:
    # SUCCESS (id1), then CANCELLED (id2), then SKIPPED (id3): the skip carries
    # no verdict, and the cancel is newer than the only real verdict, so the
    # context fails closed rather than reporting the older SUCCESS.
    from itertools import permutations

    runs = [
        _ids("test", "SUCCESS", "2026-12-02T10:00:00Z", "https://x/runs/1/job/1"),
        _ids("test", "CANCELLED", "2026-12-02T10:05:00Z", "https://x/runs/2/job/2"),
        _ids("test", "SKIPPED", "2026-12-02T10:10:00Z", "https://x/runs/3/job/3"),
    ]
    for order in permutations(runs):
        kept = latest_checks(list(order))
        assert [c["conclusion"] for c in kept] == ["CANCELLED"]


def test_latest_checks_skip_still_replaces_a_cancel_older_than_the_verdict() -> None:
    runs = [
        _ids("test", "CANCELLED", "2026-12-02T10:00:00Z", "https://x/runs/1/job/1"),
        _ids("test", "SUCCESS", "2026-12-02T10:05:00Z", "https://x/runs/2/job/2"),
        _ids("test", "SKIPPED", "2026-12-02T10:10:00Z", "https://x/runs/3/job/3"),
    ]
    for order in (runs, runs[::-1]):
        kept = latest_checks(order)
        assert [c["conclusion"] for c in kept] == ["SUCCESS"]


def _job(
    name: str, conclusion: str, run: int, workflow: str = "Test"
) -> dict[str, Any]:
    url = f"https://github.com/gptme/gptme/actions/runs/{run}/job/{run}0"
    return {
        **_check(name, conclusion, "2026-12-02T10:00:00Z", workflow),
        "detailsUrl": url,
    }


SHELL = "Test without API keys (${{ matrix.shard }}/4)"


def test_latest_checks_drops_a_nameless_matrix_job_of_a_replaced_run() -> None:
    # gptme/gptme#7163: the draft's waiting run was cancelled by `gh pr ready`, and the
    # run that replaced it passed. Its jobs have real names, so nothing can ever
    # replace the raw name.
    runs = [
        _job(SHELL, "CANCELLED", 51690917242),
        _job("Test without API keys", "CANCELLED", 51690917242),
        _job("Test without API keys (1/4)", "SUCCESS", 51691872023),
        _job("Test without API keys", "SUCCESS", 51691872023),
    ]
    for order in (runs, runs[::-1]):
        kept = {c["name"]: c["conclusion"] for c in latest_checks(order)}
        assert kept == {
            "Test without API keys (1/4)": "SUCCESS",
            "Test without API keys": "SUCCESS",
        }


def test_latest_checks_keeps_a_nameless_matrix_job_nothing_replaced() -> None:
    # The only run was cancelled; a newer run of another workflow is not a replacement.
    # A replacement that was cancelled as well leaves its own nameless job behind.
    alone = [_job(SHELL, "CANCELLED", 2), _job("detect changes", "SUCCESS", 2)]
    other = [*alone, _job("build", "SUCCESS", 3, workflow="Build")]
    twice = [*alone, _job(SHELL, "CANCELLED", 4)]
    for runs in (alone, other, twice):
        assert "CANCELLED" in [c["conclusion"] for c in latest_checks(runs)]


def test_latest_checks_keeps_a_nameless_matrix_job_without_a_run_id() -> None:
    shell = _check(SHELL, "CANCELLED", "2026-12-02T10:00:00Z", "Test")
    newer = _job("Test without API keys (1/4)", "SUCCESS", 9)
    assert shell in latest_checks([shell, newer])


def test_latest_checks_keeps_a_failed_matrix_job_whatever_its_name() -> None:
    failed = _job(SHELL, "FAILURE", 1)
    newer = _job("Test without API keys (1/4)", "SUCCESS", 2)
    assert failed in latest_checks([failed, newer])


def test_latest_checks_keeps_a_nameless_matrix_job_until_the_newer_run_has_it() -> None:
    # The matrix waits for "Detect changes" in the newer run, so its jobs don't exist
    # yet. Dropping the old one here would show a green head without a single test.
    shell = _job(SHELL, "CANCELLED", 1)
    waiting = [shell, _job("Detect changes", "SUCCESS", 2)]
    assert shell in latest_checks(waiting)

    # The jobs of the other matrix don't stand in for this one either.
    no_extras = _job("Test without API keys or extras (1/2)", "SUCCESS", 2)
    assert shell in latest_checks([*waiting, no_extras])

    there = [*waiting, _job("Test without API keys (1/4)", "", 2)]
    assert shell not in latest_checks(there)


def test_latest_checks_does_not_take_a_plain_job_for_a_matrix_job() -> None:
    # "Test setup" fits "Test ${{ matrix.python }}", but both runs have it, so it is no
    # part of the matrix that the newer run still has to start.
    shell = _job("Test ${{ matrix.python }}", "CANCELLED", 1)
    waiting = [
        shell,
        _job("Test setup", "CANCELLED", 1),
        _job("Test setup", "SUCCESS", 2),
    ]
    assert shell in latest_checks(waiting)
    assert shell not in latest_checks([*waiting, _job("Test 3.12", "", 2)])


def test_latest_checks_does_not_take_a_sibling_matrix_for_this_one() -> None:
    # "Test (3.12, extras)" fits both raw names; it belongs to the one with more text.
    plain = _job("Test (${{ matrix.py }})", "CANCELLED", 1)
    extras = _job("Test (${{ matrix.py }}, extras)", "CANCELLED", 1)
    runs = [plain, extras, _job("Test (3.12, extras)", "SUCCESS", 2)]
    kept = latest_checks(runs)
    assert plain in kept
    assert extras not in kept
    assert plain not in latest_checks([*runs, _job("Test (3.12)", "", 2)])


def test_latest_checks_keeps_a_matrix_job_whose_raw_name_says_nothing() -> None:
    shell = _job("${{ matrix.name }}", "CANCELLED", 1)
    assert shell in latest_checks([shell, _job("Detect changes", "SUCCESS", 2)])


def test_latest_checks_drops_a_replaced_matrix_job_with_a_default_name() -> None:
    # ErikBjare/bob#2614: the matrix job has no `name:`, so GitHub adds the values, and
    # only once the run gets that far. The green rerun has no plain "package-tests".
    shell = _job("package-tests", "CANCELLED", 52208184744)
    jobs = [
        _job("package-tests (platform, context)", "SUCCESS", 52208207757),
        _job("package-tests (core, metaproductivity)", "FAILURE", 52208207757),
    ]
    for runs in ([shell, *jobs], [*jobs, shell]):
        kept = latest_checks(runs)
        assert shell not in kept
        assert all(job in kept for job in jobs)


def test_latest_checks_keeps_a_default_name_that_nothing_replaced() -> None:
    shell = _job("package-tests", "CANCELLED", 2)
    # An older run, a run without the jobs yet, another workflow, and a job whose
    # name only starts the same way.
    for other in (
        _job("package-tests (core)", "SUCCESS", 1),
        _job("Detect changes", "SUCCESS", 3),
        _job("package-tests (core)", "SUCCESS", 3, workflow="Nightly"),
        _job("package-tests-slow (core)", "SUCCESS", 3),
        _job("package-tests lint", "SUCCESS", 3),
    ):
        assert shell in latest_checks([shell, other])
    failed = _job("package-tests", "FAILURE", 2)
    assert failed in latest_checks([failed, _job("package-tests (core)", "SUCCESS", 3)])


def test_latest_checks_does_not_take_another_job_for_a_default_name() -> None:
    # "lint (docs)" is a job of its own, in both runs: "lint" itself never ran.
    lint = _job("lint", "CANCELLED", 1)
    docs = [_job("lint (docs)", "CANCELLED", 1), _job("lint (docs)", "SUCCESS", 2)]
    assert lint in latest_checks([lint, *docs])

    # And "Test (1/4)" belongs to the matrix that spells out its name, not to "Test".
    test = _job("Test", "CANCELLED", 1)
    shell = _job("Test (${{ matrix.shard }}/4)", "CANCELLED", 1)
    kept = latest_checks([test, shell, _job("Test (1/4)", "SUCCESS", 2)])
    assert test in kept
    assert shell not in kept


def test_latest_checks_tells_a_default_name_from_a_spelled_out_one() -> None:
    # "Test (3.12, linux)" also fits "Test ${{ matrix.python }}", but the parentheses
    # are what GitHub adds to the job called "Test".
    test = _job("Test", "CANCELLED", 1)
    loose = _job("Test ${{ matrix.python }}", "CANCELLED", 1)
    runs = [test, loose, _job("Test (3.12, linux)", "SUCCESS", 2)]
    kept = latest_checks(runs)
    assert test not in kept
    assert loose in kept
    assert loose not in latest_checks([*runs, _job("Test 3.12", "SUCCESS", 2)])

    # Here both fit equally well: the name that has the parentheses itself is meant.
    exact = _job("Test (${{ matrix.python }})", "CANCELLED", 1)
    for order in ([test, exact], [exact, test]):
        kept = latest_checks([*order, _job("Test (3.12)", "SUCCESS", 2)])
        assert test in kept
        assert exact not in kept


def test_latest_checks_keeps_a_plain_job_beside_a_matrix_that_changed() -> None:
    # The matrix is built per run: "test (a)" before, "test (b)" now. The cancelled
    # "test" is the job that sums them up, and the newer run has not started it yet.
    total = _job("test", "CANCELLED", 1)
    runs = [total, _job("test (a)", "SUCCESS", 1), _job("test (b)", "SUCCESS", 2)]
    assert total in latest_checks(runs)
    assert total not in latest_checks([*runs, _job("test", "SUCCESS", 2)])


def test_latest_checks_drops_two_matrix_jobs_with_the_same_start() -> None:
    # Neither had its names yet, so the raw one says nothing about "Test".
    test = _job("Test", "CANCELLED", 1)
    shell = _job("Test (${{ matrix.shard }}/4)", "CANCELLED", 1)
    jobs = [_job("Test (3.12)", "SUCCESS", 2), _job("Test (1/4)", "SUCCESS", 2)]
    assert latest_checks([test, shell, *jobs]) == jobs

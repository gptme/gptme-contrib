"""Regression tests for scripts/github/repo-status.sh.

Dependabot version updates fire as event=dynamic on the default branch and
would otherwise mask passing product CI (gptme-cloud 2026-09-08: Dependabot
red, Pre-commit green on the same SHA).
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "repo-status.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]

def emit_json(payload):
    print(json.dumps(payload))

if argv[:2] == ["api", "user"]:
    print("TimeToBuildBob")
    raise SystemExit(0)

if len(argv) >= 2 and argv[0] == "api" and argv[1].startswith("repos/"):
    if "/actions/runs/" in argv[1] and "/jobs" in argv[1]:
        run_id = argv[1].split("/actions/runs/")[1].split("/")[0]
        run_jobs = json.loads(os.environ.get("FAKE_GH_RUN_JOBS", "{}"))
        if run_id not in run_jobs:
            raise SystemExit(1)
        emit_json(run_jobs[run_id])
    elif argv[1].endswith("/commits"):
        print("abc1234")
    else:
        print("master")
    raise SystemExit(0)

if argv[:2] == ["run", "list"]:
    bad = os.environ.get("FAKE_GH_BAD_REPO")
    if bad and f"--repo {bad}" in " ".join(argv):
        mode = os.environ["FAKE_GH_BAD_MODE"]
        if mode == "partial_failure":
            print("[", end="")
            raise SystemExit(1)
        if mode == "retry_failure":
            # First call fails branch-not-found (triggers the cache-invalidate
            # retry); the retry fails for a different reason. The emitted row
            # must report the retry's error, not the stale first one.
            calls_file = os.environ["FAKE_GH_RETRY_COUNTER"]
            calls = int(open(calls_file).read() or 0)
            open(calls_file, "w").write(str(calls + 1))
            if calls == 0:
                print("fatal: branch 'trunk' not found", file=sys.stderr)
            else:
                print("HTTP 502: bad gateway", file=sys.stderr)
            raise SystemExit(1)
        if mode == "null":
            print("null")
        raise SystemExit(0)
    push_raw = os.environ.get("FAKE_GH_PUSH_RUNS")
    if "--event" in argv and push_raw is not None:
        print(push_raw, end="")
        raise SystemExit(0)
    raw = os.environ.get("FAKE_GH_RUNS")
    if raw:
        runs = json.loads(raw)
        if "--event" in argv:
            event = argv[argv.index("--event") + 1]
            runs = [run for run in runs if run.get("event") == event]
        emit_json(runs)
    else:
        emit_json(
            [
                {
                    "conclusion": "success",
                    "status": "completed",
                    "url": "https://example.test/run/1",
                    "name": "Tests",
                    "headSha": "abc1234",
                    "event": "push",
                }
            ]
        )
    raise SystemExit(0)

if argv[:2] == ["run", "view"]:
    # Emulates `--jq` joining the failed job names.
    jobs = json.loads(os.environ.get("FAKE_GH_JOBS", "[]"))
    print(", ".join(
        j["name"] for j in jobs if j.get("conclusion") in ("failure", "timed_out")
    ))
    raise SystemExit(0)

if argv[:2] == ["workflow", "list"]:
    emit_json(json.loads(os.environ.get("FAKE_GH_DISABLED_WORKFLOWS", "[]")))
    raise SystemExit(0)

raise SystemExit(f"unexpected gh invocation: {argv}")
"""


def _run_script(
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        bin_dir = tmp / "bin"
        bin_dir.mkdir()

        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        env = os.environ.copy()
        env.pop("GH_FORCE_TTY", None)
        env["PATH"] = f"{bin_dir}:{env['PATH']}"
        env["GH_USER"] = "TimeToBuildBob"
        env["NO_COLOR"] = "1"
        cache = tmp / "cache"
        cache.mkdir()
        env["XDG_CACHE_HOME"] = str(cache)
        env["BOB_DEFAULT_BRANCH_CACHE_DIR"] = str(cache / "default-branch")
        env["BOB_DISABLED_WORKFLOW_CACHE_DIR"] = str(cache / "disabled-workflows")
        env["BOB_HEAD_SHA_CACHE_DIR"] = str(cache / "head-sha")
        if extra_env:
            env.update(extra_env)

        return subprocess.run(
            ["bash", str(SCRIPT), *(args or ["gptme/gptme-cloud:gptme-cloud"])],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


def test_passing_product_ci() -> None:
    result = _run_script()
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout


def test_dependabot_failure_does_not_mask_passing_product_ci() -> None:
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/dependabot",
            "name": "Dependabot Updates",
            "headSha": "abc1234",
            "event": "dynamic",
        },
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/precommit",
            "name": "Pre-commit Checks",
            "headSha": "abc1234",
            "event": "push",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout
    assert "dependabot" not in result.stdout.lower()


def test_dependabot_name_match_without_event_still_skipped() -> None:
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/dependabot",
            "name": "Dependabot Alerts",
            "headSha": "abc1234",
            "event": "schedule",
        },
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/tests",
            "name": "Tests",
            "headSha": "abc1234",
            "event": "schedule",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout


def test_dependabot_only_still_reports_failing() -> None:
    """If every remaining run is Dependabot, keep it rather than going silent."""
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/dependabot",
            "name": "Dependabot Updates",
            "headSha": "abc1234",
            "event": "dynamic",
        }
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/dependabot" in result.stdout


def test_dependabot_filled_window_falls_back_to_push_ci() -> None:
    """Dependabot churn filling the window must not hide green push CI.

    aw-server 2026-10-23: the newest 20 master runs were all Dependabot update
    jobs and auto-merge runs, so the Dependabot failure was reported as
    master CI while push CI was green.
    """
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/dependabot",
            "name": "pip in /. for black - Update #1",
            "headSha": "abc1234",
            "event": "dynamic",
        },
        {
            "conclusion": "skipped",
            "status": "completed",
            "url": "https://example.test/run/automerge",
            "name": "Dependabot Auto-merge",
            "headSha": "abc1234",
            "event": "workflow_run",
        },
    ]
    push_runs = [
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/build",
            "name": "Build",
            "headSha": "abc1234",
            "event": "push",
        }
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout
    assert "dependabot" not in result.stdout.lower()


def test_dependabot_filled_window_with_red_push_ci_reports_push_failure() -> None:
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/dependabot",
            "name": "Dependabot Updates",
            "headSha": "abc1234",
            "event": "dynamic",
        }
    ]
    push_runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/build",
            "name": "Build",
            "headSha": "abc1234",
            "event": "push",
        }
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/build" in result.stdout
    assert "run/dependabot" not in result.stdout


@pytest.mark.parametrize(
    ("push_conclusion", "expected"),
    [("failure", "Failing"), ("success", "Passing"), (None, "Skipped")],
)
def test_all_skipped_window_checks_push_ci_before_reporting_skipped(
    push_conclusion: str | None, expected: str
) -> None:
    runs = [
        _run(
            "Dependabot Auto-merge",
            "skipped",
            "abc1234",
            "https://example.test/run/automerge",
            "workflow_run",
        ),
        _run("Build", "skipped", "abc1234", "https://example.test/run/skipped"),
    ]
    push_runs = (
        [_run("Build", push_conclusion, "oldsha00", "https://example.test/run/build")]
        if push_conclusion is not None
        else []
    )
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert f"gptme-cloud: {expected}" in result.stdout
    if push_conclusion == "failure":
        assert "https://example.test/run/build" in result.stdout
    if push_conclusion is not None:
        assert "stale; HEAD=abc1234, run=oldsha0" in result.stdout
        assert "Skipped" not in result.stdout


def test_push_fallback_excludes_disabled_workflow_failure() -> None:
    """Disabled historical failures must stay excluded after the push refetch."""
    runs = [
        _run(
            "Dependabot Updates",
            "failure",
            "abc1234",
            "https://example.test/run/dependabot",
            "dynamic",
        )
    ]
    push_runs = [
        _run("Build", "failure", "oldsha00", "https://example.test/run/disabled-build"),
        _run("Tests", "success", "abc1234", "https://example.test/run/tests"),
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
            "FAKE_GH_DISABLED_WORKFLOWS": json.dumps(["Build"]),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout
    assert "disabled-build" not in result.stdout


def test_ghost_run_does_not_prevent_push_fallback() -> None:
    """A ghost in a Dependabot-filled window is not usable product CI."""
    runs = [
        _run(
            "Dependabot Updates",
            "failure",
            "abc1234",
            "https://example.test/run/dependabot",
            "dynamic",
        ),
        _run("", "startup_failure", "abc1234", "https://example.test/run/ghost"),
    ]
    push_runs = [_run("Build", "success", "abc1234", "https://example.test/run/build")]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "No runs" not in result.stdout
    assert "Failing" not in result.stdout


def test_ghost_only_push_response_keeps_original_failure() -> None:
    """An unusable push response must not discard the original fallback."""
    runs = [
        _run(
            "Dependabot Updates",
            "failure",
            "abc1234",
            "https://example.test/run/dependabot",
            "dynamic",
        ),
        _run("", "startup_failure", "abc1234", "https://example.test/run/ghost"),
    ]
    push_runs = [
        _run("", "startup_failure", "abc1234", "https://example.test/run/ghost")
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/dependabot" in result.stdout
    assert "No runs" not in result.stdout


@pytest.mark.parametrize("push_response", ["", " \n", "null", "{}", "[", "[]"])
def test_unusable_push_response_keeps_original_failure_quietly(
    push_response: str,
) -> None:
    runs = [
        _run(
            "Dependabot Updates",
            "failure",
            "abc1234",
            "https://example.test/run/dependabot",
            "dynamic",
        )
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": push_response,
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/dependabot" in result.stdout
    assert "integer expression" not in result.stdout
    assert result.stderr == ""


def test_workflow_dispatch_nightly_failure_still_visible() -> None:
    """Nightly full-suite failures are product CI; do not drop workflow_dispatch."""
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/nightly",
            "name": "Tests (Full — Nightly)",
            "headSha": "abc1234",
            "event": "workflow_dispatch",
        },
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/hourly",
            "name": "Tests",
            "headSha": "oldsha00",
            "event": "schedule",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/nightly" in result.stdout


def test_ghost_startup_failure_only_reports_no_runs_not_unknown() -> None:
    """An all-ghost window (startup_failure, empty name — deleted workflows) must
    report "No runs", not "Unknown ()". Regression for the post-filter empty-array
    fall-through (AI review P1, gptme-contrib#1710)."""
    runs = [
        {
            "conclusion": "startup_failure",
            "status": "completed",
            "url": "https://example.test/run/ghost1",
            "name": "",
            "headSha": "abc1234",
            "event": "push",
        },
        {
            "conclusion": "startup_failure",
            "status": "completed",
            "url": "https://example.test/run/ghost2",
            "name": "",
            "headSha": "abc1234",
            "event": "schedule",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: No runs" in result.stdout
    assert "Unknown" not in result.stdout


def test_named_startup_failure_still_surfaces_alongside_ghosts() -> None:
    """A real broken workflow (startup_failure WITH a name) must not be masked by
    ghost runs from deleted workflows sharing the same window."""
    runs = [
        {
            "conclusion": "startup_failure",
            "status": "completed",
            "url": "https://example.test/run/real-broken",
            "name": "Broken Workflow",
            "headSha": "abc1234",
            "event": "push",
        },
        {
            "conclusion": "startup_failure",
            "status": "completed",
            "url": "https://example.test/run/ghost",
            "name": "",
            "headSha": "abc1234",
            "event": "push",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: startup_failure" in result.stdout
    assert "No runs" not in result.stdout
    assert "Passing" not in result.stdout


def _assert_bad_response_isolated(mode: str, expected: str) -> None:
    result = _run_script(
        extra_env={"FAKE_GH_BAD_REPO": "gptme/bad", "FAKE_GH_BAD_MODE": mode},
        args=["gptme/bad:bad", "gptme/gptme-cloud:good"],
    )
    out = result.stdout + result.stderr
    assert "integer expression" not in out
    assert "parse error" not in out.lower()
    assert "Cannot iterate" not in out
    assert "Unknown (" not in out
    assert f"bad: {expected}" in out
    assert "good: Passing" in out


def test_empty_success_response_reports_unavailable() -> None:
    _assert_bad_response_isolated("empty", "Unavailable")


def test_null_success_response_reports_unavailable() -> None:
    _assert_bad_response_isolated("null", "Unavailable")


def test_partial_stdout_with_failure_reports_unavailable() -> None:
    # A failed `gh run list` is not a repo with no workflows; report the explicit
    # Unavailable marker so the consumer keeps the counts unknown instead of 0.
    _assert_bad_response_isolated("partial_failure", "Unavailable")


def test_retry_failure_reports_the_retry_error_not_the_stale_first_one(
    tmp_path: Path,
) -> None:
    """The branch-not-found retry discards its stderr unless it is captured, so
    the Unavailable row would quote the first failure while a different one
    (network/rate-limit) actually caused the row (AI review P2, 2026-11-28)."""
    counter = tmp_path / "calls"
    counter.write_text("0")
    result = _run_script(
        extra_env={
            "FAKE_GH_BAD_REPO": "gptme/bad",
            "FAKE_GH_BAD_MODE": "retry_failure",
            "FAKE_GH_RETRY_COUNTER": str(counter),
        },
        args=["gptme/bad:bad"],
    )
    out = result.stdout + result.stderr
    assert "bad: Unavailable" in out
    assert "bad gateway" in out
    assert "not found" not in out


def test_valid_empty_array_still_reports_no_runs() -> None:
    result = _run_script(extra_env={"FAKE_GH_RUNS": "[]"})
    assert "gptme-cloud: No runs" in result.stdout


def _run(name: str, conclusion: str, sha: str, url: str, event: str = "push") -> dict:
    return {
        "conclusion": conclusion,
        "status": "completed",
        "url": url,
        "name": name,
        "headSha": sha,
        "event": event,
    }


def test_newer_green_workflow_does_not_mask_red_workflow() -> None:
    """A green per-push workflow must not hide an older red cron workflow
    (ErikBjare/bob 2026-10-09: Pre-commit red, later hook-sandbox run green)."""
    runs = [
        _run(
            "Isolated hook sandbox",
            "success",
            "abc1234",
            "https://example.test/run/sandbox",
        ),
        _run(
            "Pre-commit",
            "failure",
            "oldsha00",
            "https://example.test/run/precommit",
            "schedule",
        ),
        _run("Tests", "success", "oldsha00", "https://example.test/run/tests"),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/precommit" in result.stdout
    # A schedule run is its workflow's newest result; its SHA only records when
    # the cron fired, so it is not annotated stale.
    assert "stale" not in result.stdout


def test_failing_push_run_on_older_sha_is_annotated_stale() -> None:
    """Path filters can skip a push workflow on newer commits; keep flagging it."""
    runs = [
        _run("Tests", "failure", "oldsha00", "https://example.test/run/tests"),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing (stale; HEAD=abc1234, run=oldsha0)" in result.stdout
    assert "https://example.test/run/tests" in result.stdout


def test_newer_green_run_of_same_workflow_clears_failure() -> None:
    runs = [
        _run(
            "Pre-commit", "success", "abc1234", "https://example.test/run/precommit-2"
        ),
        _run(
            "Pre-commit", "failure", "oldsha00", "https://example.test/run/precommit-1"
        ),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout


def _pending(name: str, sha: str, status: str = "queued") -> dict:
    return {
        "conclusion": "",
        "status": status,
        "url": f"https://example.test/run/{name}-{sha}",
        "name": name,
        "headSha": sha,
        "event": "push",
    }


def test_several_queued_runs_fall_back_to_newest_completed() -> None:
    """A backed-up runner queue leaves more than one run pending; the status
    must come from the newest completed run, not from .[1] (aw-server-rust
    2026-10-10 printed "In progress (no previous run)")."""
    runs = [
        _pending("Lint", "abc1234"),
        _pending("Build", "abc1234"),
        _pending("Build", "oldsha00", status="in_progress"),
        _run("Build", "success", "oldsha00", "https://example.test/run/build-old"),
        _run("Lint", "success", "oldsha00", "https://example.test/run/lint-old"),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing (run in progress)" in result.stdout
    assert "no previous run" not in result.stdout


def test_only_pending_runs_still_report_no_previous_run() -> None:
    runs = [_pending("Lint", "abc1234"), _pending("Build", "abc1234")]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: In progress (no previous run)" in result.stdout


def _fork_master_pr_run(conclusion: str, event: str = "pull_request") -> dict:
    # A fork PR whose head branch is named "master" reports headBranch=master,
    # so `gh run list --branch master` returns it (ActivityWatch/aw-qt 2026-10-19).
    return {
        "conclusion": conclusion,
        "status": "completed",
        "url": "https://example.test/run/fork-pr",
        "name": "Build",
        "headSha": "fork999",
        "event": event,
    }


def _push_run() -> dict:
    return {
        "conclusion": "success",
        "status": "completed",
        "url": "https://example.test/run/push",
        "name": "Build",
        "headSha": "abc1234",
        "event": "push",
    }


def test_fork_master_pr_run_does_not_mask_head_push_run() -> None:
    for pr_run in (
        _fork_master_pr_run("success"),
        _fork_master_pr_run("failure"),
        _fork_master_pr_run("failure", event="pull_request_target"),
    ):
        runs = [pr_run, _push_run()]
        result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
        assert result.returncode == 0, result.stderr
        assert "gptme-cloud: Passing" in result.stdout, pr_run
        assert "stale" not in result.stdout.lower(), pr_run


def test_issue_triggered_run_is_not_default_branch_ci() -> None:
    """GitHub files issue-event runs under the default branch, whatever they did.

    ErikBjare/bob 2027-01-01: a failed issue-resolver run reported the repo as
    Failing while every check of its code was green.
    """
    for event in ("issues", "issue_comment"):
        failed = _run(
            "Issue Resolver", "failure", "old9999", "https://example.test/r", event
        )
        result = _run_script(
            extra_env={"FAKE_GH_RUNS": json.dumps([failed, _push_run()])}
        )
        assert result.returncode == 0, result.stderr
        assert "gptme-cloud: Passing" in result.stdout, event
        assert "Failing" not in result.stdout, event


def test_issue_triggered_success_does_not_hide_failed_push() -> None:
    """A multi-trigger workflow's issue run must not clear its failed push run."""
    runs = [
        _run("Build", "success", "abc1234", "https://example.test/i", "issue_comment"),
        {**_push_run(), "conclusion": "failure"},
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout


def test_fork_failure_does_not_mask_skipped_default_branch_run() -> None:
    runs = [
        _fork_master_pr_run("failure"),
        _run("Build", "skipped", "abc1234", "https://example.test/run/skipped"),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Skipped" in result.stdout
    assert "Failing" not in result.stdout


def test_pr_with_only_ghost_alternative_reports_no_runs() -> None:
    """A deleted workflow is not a usable non-PR fallback."""
    runs = [
        _fork_master_pr_run("success"),
        _run("", "startup_failure", "abc1234", "https://example.test/run/ghost"),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: No runs" in result.stdout
    assert "Passing" not in result.stdout


def test_pr_only_window_reports_no_runs() -> None:
    runs = [_fork_master_pr_run("success")]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: No runs" in result.stdout
    assert "Passing" not in result.stdout


def test_fork_pr_runs_on_master_named_branch_are_not_default_branch_ci() -> None:
    """A fork PR whose head branch is `master` must not stand in for master CI.

    ActivityWatch/aw-qt 2026-10-19: 0xbrayo/aw-qt PR runs matched
    `--branch master` and were reported as stale master CI.
    """
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/fork-pr",
            "name": "Build",
            "headSha": "f0f0f0f",
            "event": "pull_request",
        },
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/push",
            "name": "Build",
            "headSha": "abc1234",
            "event": "push",
        },
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "Failing" not in result.stdout
    assert "stale" not in result.stdout


def test_chained_product_workflow_failure_is_not_masked_by_green_push() -> None:
    """workflow_run is a trigger, not evidence that a workflow is non-product."""
    runs = [
        _run("Build", "success", "abc1234", "https://example.test/run/build"),
        _run(
            "Integration Tests",
            "failure",
            "abc1234",
            "https://example.test/run/integration",
            "workflow_run",
        ),
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/integration" in result.stdout
    assert "Passing" not in result.stdout


def test_workflow_run_window_falls_back_to_push_ci() -> None:
    """Known comment-only follow-ups must not count as default-branch CI.

    ActivityWatch/aw-webui 2026-10-26: a "Comment" workflow_run was reported
    while Build/Lint push runs had fallen out of the window.
    """
    runs = [
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://example.test/run/comment",
            "name": "Comment",
            "headSha": "abc1234",
            "event": "workflow_run",
        }
    ]
    push_runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/build",
            "name": "Build",
            "headSha": "abc1234",
            "event": "push",
        }
    ]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps(push_runs),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Failing" in result.stdout
    assert "https://example.test/run/build" in result.stdout


@pytest.mark.parametrize("window", ["fork", "ghost", "fork_and_ghost"])
def test_filtered_empty_window_still_queries_push_ci(window: str) -> None:
    fork = _fork_master_pr_run("failure")
    ghost = _run("", "startup_failure", "abc1234", "https://example.test/run/ghost")
    runs = {"fork": [fork], "ghost": [ghost], "fork_and_ghost": [fork, ghost]}[window]
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_PUSH_RUNS": json.dumps([_push_run()]),
        }
    )
    assert result.returncode == 0, result.stderr
    assert "gptme-cloud: Passing" in result.stdout
    assert "No runs" not in result.stdout
    assert "stale" not in result.stdout
    assert result.stderr == ""


def test_failing_row_names_workflow_event_and_failed_jobs() -> None:
    """A red cron-only probe must not read like red code CI: name what failed."""
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://github.com/gptme/gptme-cloud/actions/runs/47053523040",
            "name": "Conformance Check",
            "headSha": "oldsha00",
            "event": "schedule",
        },
        {
            "conclusion": "success",
            "status": "completed",
            "url": "https://github.com/gptme/gptme-cloud/actions/runs/1",
            "name": "Test",
            "headSha": "abc1234",
            "event": "push",
        },
    ]
    jobs = [
        {"name": "conformance (staging)", "conclusion": "success"},
        {"name": "conformance (production)", "conclusion": "failure"},
    ]
    result = _run_script(
        extra_env={"FAKE_GH_RUNS": json.dumps(runs), "FAKE_GH_JOBS": json.dumps(jobs)}
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    i = next(n for n, line in enumerate(lines) if "gptme-cloud: Failing" in line)
    # The status line format is unchanged; detail rides on the "  http" line.
    assert lines[i].endswith("gptme-cloud: Failing")
    assert lines[i + 1] == (
        "  https://github.com/gptme/gptme-cloud/actions/runs/47053523040"
        " (Conformance Check · schedule · failed: conformance (production))"
    )


def test_failing_row_detail_without_job_names() -> None:
    """Without failed job names the workflow and event still show."""
    runs = [
        {
            "conclusion": "failure",
            "status": "completed",
            "url": "https://example.test/run/nightly",
            "name": "Tests (Full — Nightly)",
            "headSha": "abc1234",
            "event": "workflow_dispatch",
        }
    ]
    result = _run_script(extra_env={"FAKE_GH_RUNS": json.dumps(runs)})
    assert result.returncode == 0, result.stderr
    assert (
        "  https://example.test/run/nightly (Tests (Full — Nightly) · workflow_dispatch)"
        in result.stdout
    )


def _build_run(run_id: int, conclusion: str, name: str = "Build") -> dict[str, str]:
    return {
        "conclusion": conclusion,
        "status": "completed",
        "url": f"https://github.com/gptme/gptme/actions/runs/{run_id}",
        "name": name,
        "headSha": "abc1234",
        "event": "push",
    }


def _jobs(*jobs: tuple[str, list[str]], total: int | None = None) -> dict[str, object]:
    return {
        "total_count": len(jobs) if total is None else total,
        "jobs": [
            {
                "name": f"job{i}",
                "conclusion": conclusion,
                "steps": [{"conclusion": step} for step in steps],
            }
            for i, (conclusion, steps) in enumerate(jobs)
        ],
    }


# gptme/gptme run 47170665857: the macOS job never acquired a hosted runner.
_NEVER_STARTED = _jobs(("success", ["success"]), ("cancelled", []), ("skipped", []))


def _status(runs: list[dict[str, str]], jobs: dict[str, object]) -> str:
    result = _run_script(
        extra_env={
            "FAKE_GH_RUNS": json.dumps(runs),
            "FAKE_GH_RUN_JOBS": json.dumps(jobs),
        }
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_cancelled_only_failure_defers_to_previous_run() -> None:
    newest = _build_run(2, "failure")
    out = _status([newest, _build_run(1, "success")], {"2": _NEVER_STARTED})
    assert "gptme-cloud: Passing" in out
    # A real failure behind it still reports, and is the linked run.
    out = _status(
        [newest, _build_run(1, "failure")],
        {"2": _NEVER_STARTED, "1": _jobs(("failure", ["failure"]))},
    )
    assert "gptme-cloud: Failing" in out
    assert "/actions/runs/1 " in out


def test_cancelled_only_failure_does_not_mask_another_red_workflow() -> None:
    out = _status(
        [
            _build_run(3, "failure"),
            _build_run(2, "failure", name="Tests"),
            _build_run(1, "success"),
        ],
        {"3": _NEVER_STARTED, "2": _jobs(("failure", ["failure"]))},
    )
    assert "gptme-cloud: Failing" in out
    assert "/actions/runs/2 (Tests" in out


def test_lone_cancelled_only_failure_reports_cancelled() -> None:
    out = _status([_build_run(1, "failure")], {"1": _NEVER_STARTED})
    assert "gptme-cloud: Cancelled" in out
    assert "Passing" not in out


def test_cancelled_only_failure_without_verdict_is_not_hidden_by_another_pass() -> None:
    newest = _build_run(3, "failure")
    tests = _build_run(2, "success", name="Tests")
    jobs: dict[str, object] = {"3": _NEVER_STARTED}
    out = _status([newest, tests], jobs)
    assert "gptme-cloud: Cancelled" in out
    assert "Passing" not in out
    # An earlier cancelled run is not a verdict either.
    out = _status([newest, tests, _build_run(1, "cancelled")], jobs)
    assert "gptme-cloud: Cancelled" in out
    # A queued newer run keeps its suffix, and a real red still wins.
    queued = {**_build_run(4, "", name="Tests"), "status": "queued"}
    out = _status([queued, newest, tests], jobs)
    assert "gptme-cloud: Cancelled (run in progress)" in out
    out = _status(
        [newest, _build_run(2, "failure", name="Tests")],
        {**jobs, "2": _jobs(("failure", ["failure"]))},
    )
    assert "gptme-cloud: Failing" in out


@pytest.mark.parametrize("timeout_is_newer", [True, False])
@pytest.mark.parametrize("pending_replacement", [True, False])
def test_timeout_does_not_hide_another_workflows_real_failure(
    timeout_is_newer: bool, pending_replacement: bool
) -> None:
    runs = [_build_run(3, "timed_out", name="Tests"), _build_run(2, "failure")]
    if not timeout_is_newer:
        runs.reverse()
    if pending_replacement:
        runs.insert(0, _pending("Tests", "abc1234"))
    out = _status(runs, {"2": _jobs(("failure", ["failure"]))})
    suffix = " (run in progress)" if pending_replacement else ""
    assert f"gptme-cloud: Failing{suffix}\n" in out
    assert "  https://github.com/gptme/gptme/actions/runs/2 (Build · push)" in out
    assert "gptme-cloud: timed_out" not in out


@pytest.mark.parametrize("timeout_is_newer", [True, False])
@pytest.mark.parametrize("pending_replacement", [True, False])
def test_timeout_does_not_hide_another_workflows_startup_failure(
    timeout_is_newer: bool, pending_replacement: bool
) -> None:
    runs = [
        _build_run(3, "timed_out", name="Tests"),
        _build_run(2, "startup_failure"),
    ]
    if not timeout_is_newer:
        runs.reverse()
    if pending_replacement:
        runs.insert(0, _pending("Tests", "abc1234"))
    out = _status(runs, {})
    suffix = " (run in progress)" if pending_replacement else ""
    assert f"gptme-cloud: startup_failure{suffix}\n" in out
    assert "gptme-cloud: timed_out" not in out


def test_pending_replacement_keeps_timeout_progress_suffix() -> None:
    out = _status(
        [_pending("Tests", "abc1234"), _build_run(1, "timed_out", name="Tests")],
        {},
    )
    assert "gptme-cloud: timed_out (run in progress)" in out


@pytest.mark.parametrize("timeout_is_newer", [True, False])
def test_unverified_workflow_does_not_hide_another_workflows_timeout(
    timeout_is_newer: bool,
) -> None:
    runs = [_build_run(2, "timed_out", name="Tests"), _build_run(1, "failure")]
    if not timeout_is_newer:
        runs.reverse()
    out = _status(runs, {"1": _NEVER_STARTED})
    assert "gptme-cloud: timed_out" in out
    assert "Cancelled" not in out


@pytest.mark.parametrize(
    "older_verdict", ["success", "failure", "startup_failure", "timed_out"]
)
def test_cancelled_previous_run_blocks_fallback_to_older_verdict(
    older_verdict: str,
) -> None:
    out = _status(
        [
            _build_run(4, "failure"),
            _build_run(3, "success", name="Tests"),
            _build_run(2, "cancelled"),
            _build_run(1, older_verdict),
        ],
        {"4": _NEVER_STARTED, "1": _jobs(("failure", ["failure"]))},
    )
    assert "gptme-cloud: Cancelled" in out
    assert "Passing" not in out


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param({}, id="jobs-api-miss"),
        pytest.param(
            {"2": _jobs(("success", []), ("cancelled", ["success"]))}, id="ran-a-step"
        ),
        pytest.param(
            {"2": _jobs(("success", []), ("cancelled", []), ("failure", []))},
            id="real-failure",
        ),
        pytest.param(
            {"2": _jobs(("success", []), ("cancelled", []), total=101)},
            id="truncated-page",
        ),
    ],
)
def test_unproven_cancelled_only_failure_stays_failing(jobs: dict[str, object]) -> None:
    out = _status([_build_run(2, "failure"), _build_run(1, "success")], jobs)
    assert "gptme-cloud: Failing" in out

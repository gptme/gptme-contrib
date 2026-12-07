"""Assigned-issue acknowledgement lifecycle, using the injected command seam."""

import json
import subprocess
import threading
from pathlib import Path

import pytest
from gptme_runloops.run_item import execute_plan, run_post_session, run_work_file

from .test_run_item import (
    FakeLifecycleIO,
    FakeRunCmd,
    _plan_for,
    _write_work_file,
    make_config,
    make_hooks,
    make_item,
)


@pytest.mark.parametrize("runner_error", [False, True])
def test_ack_waits_concurrently_and_stops_with_runner(tmp_path, runner_error):
    item = make_item(types=["assigned_issue"], detail="pending_reply_followup")
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    waiting = threading.Event()
    stop_paths = []
    fake = FakeRunCmd()

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            assert "--await-response" in argv
            assert argv[argv.index("--backend") + 1] == plan.backend
            assert argv[argv.index("--session-id") + 1] == plan.session_id
            assert argv[argv.index("--detail") + 1] == item.detail
            assert int(argv[argv.index("--max-wait-seconds") + 1]) == plan.timeout
            stop = Path(argv[argv.index("--stop-file") + 1])
            stop_paths.append(stop)
            assert not stop.exists()
            waiting.set()
            # This fake models the hook's waiter: executor must launch the runner
            # concurrently, then signal cancellation even if invocation fails.
            for _ in range(500):
                if stop.exists():
                    break
                threading.Event().wait(0.01)
            assert stop.exists(), "executor did not stop the waiter"
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        if argv[0] == "/fake/run.sh":
            assert waiting.wait(1), "ack waiter was not started inside execute_plan"
            if runner_error:
                raise OSError("runner unavailable")
        return fake(argv, **kwargs)

    outcome = execute_plan(
        plan, item, config, make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"])
    )
    assert outcome.exit_code == int(runner_error)
    assert json.loads(outcome.ack_result_json) == {"acked": True}
    assert stop_paths and all(not p.exists() for p in stop_paths)


def test_claim_denied_never_starts_ack(tmp_path):
    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    fake.on("work-claim", returncode=1)
    hooks = make_hooks(
        run_cmd=fake, claim_tool=["claim-hook"], assigned_issue_ack=["ack-hook"]
    )
    run_work_file(
        _write_work_file(tmp_path, item), config, hooks, backend="claude-code"
    )
    assert not fake.find("ack-hook")
    assert not fake.find("/fake/run.sh")


@pytest.mark.parametrize("check_fails", [False, True])
def test_delivery_check_then_best_effort_ack_cleanup(tmp_path, check_fails):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    outcome = execute_plan(plan, item, config, make_hooks(run_cmd=fake))
    events = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "delivery-hook":
            events.append("delivery")
            if check_fails:
                raise OSError("delivery unavailable")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        if argv[0] == "ack-hook":
            events.append("cleanup")
            assert argv == [
                "ack-hook",
                "--repo-root",
                str(config.workspace),
                "--repo",
                item.repo,
                "--number",
                item.number_str,
                "--author",
                config.author,
                "--cleanup",
            ]
            raise OSError("cleanup unavailable")  # must not break finalization
        return fake(argv, **kwargs)

    run_post_session(
        plan,
        item,
        outcome,
        config,
        make_hooks(
            run_cmd=run_cmd,
            delivery_check=["delivery-hook"],
            assigned_issue_ack=["ack-hook"],
        ),
    )
    assert events == ["delivery", "cleanup"]


@pytest.mark.parametrize("hook_enabled", [False, True])
def test_live_claim_precedes_ack_and_telemetry_reaches_post_session(
    tmp_path, monkeypatch, hook_enabled
):
    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    claimed = threading.Event()
    observed = []

    def run_cmd(argv, **kwargs):
        if "work-claim" in argv:
            claimed.set()
        if argv[0] == "ack-hook":
            assert claimed.is_set(), "waiter must never run before claim acquisition"
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        return fake(argv, **kwargs)

    def post_session(plan, item, outcome, config, hooks):
        observed.append(outcome.ack_result_json)
        return "none"

    monkeypatch.setattr("gptme_runloops.run_item.run_post_session", post_session)
    hooks = make_hooks(
        run_cmd=run_cmd,
        claim_tool=["claim-hook"],
        assigned_issue_ack=["ack-hook"] if hook_enabled else None,
    )
    assert (
        run_work_file(
            _write_work_file(tmp_path, item), config, hooks, backend="claude-code"
        )
        == 0
    )
    assert observed == ['{"acked":true}' if hook_enabled else ""]
    assert len(fake.find("/fake/run.sh")) == 1


def test_waiter_failure_is_best_effort(tmp_path):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    fake = FakeRunCmd()
    stop_paths = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            stop_paths.append(Path(argv[argv.index("--stop-file") + 1]))
            raise subprocess.TimeoutExpired(argv, 1)
        return fake(argv, **kwargs)

    outcome = execute_plan(
        plan,
        item,
        make_config(tmp_path),
        make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"]),
    )
    assert outcome.exit_code == 0
    assert outcome.ack_result_json == ""
    assert stop_paths and not stop_paths[0].parent.exists()


def test_no_cleanup_without_delivery_check(tmp_path):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    outcome = execute_plan(plan, item, config, make_hooks(run_cmd=fake))
    run_post_session(
        plan,
        item,
        outcome,
        config,
        make_hooks(run_cmd=fake, assigned_issue_ack=["ack-hook"]),
    )
    assert not fake.find("ack-hook")


def test_skipped_lifecycle_never_starts_ack(tmp_path, monkeypatch):
    from gptme_runloops.merge_lifecycle import LifecycleResult

    monkeypatch.setattr(
        "gptme_runloops.run_item.run_merge_lifecycle",
        lambda *args, **kwargs: LifecycleResult(skip_item=True),
    )
    item = make_item(types=["assigned_issue"])
    fake = FakeRunCmd()
    hooks = make_hooks(
        run_cmd=fake,
        assigned_issue_ack=["ack-hook"],
        merge_lifecycle_io=FakeLifecycleIO(),
    )
    assert (
        run_work_file(
            _write_work_file(tmp_path, item),
            make_config(tmp_path),
            hooks,
            backend="claude-code",
        )
        == 0
    )
    assert not fake.find("ack-hook")
    assert not fake.find("/fake/run.sh")

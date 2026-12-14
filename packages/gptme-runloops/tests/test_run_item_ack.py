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
    cleanup_argv = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "delivery-hook":
            events.append("delivery")
            if check_fails:
                raise OSError("delivery unavailable")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        if argv[0] == "ack-hook":
            events.append("cleanup")
            cleanup_argv.extend(argv)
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
    assert cleanup_argv == [
        "ack-hook",
        "--repo-root",
        str(config.workspace),
        "--repo",
        item.repo,
        "--number",
        item.number_str,
        "--author",
        config.author,
        "--backend",
        plan.backend,
        "--session-id",
        plan.session_id,
        "--detail",
        item.detail,
        "--since",
        outcome.started_iso,
        "--cleanup",
    ]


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


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired("ack-hook", 1),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        RuntimeError("hook adapter failed"),
    ],
)
def test_waiter_failure_is_best_effort(tmp_path, error):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    fake = FakeRunCmd()
    stop_paths = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            stop_paths.append(Path(argv[argv.index("--stop-file") + 1]))
            raise error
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


def test_cleanup_without_delivery_check(tmp_path):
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
    calls = fake.find("ack-hook")
    assert len(calls) == 1
    assert "--cleanup" in calls[0]["argv"]


@pytest.mark.parametrize("session_timeout", [5, 3600])
def test_cleanup_timeout_is_bounded_not_the_session_budget(tmp_path, session_timeout):
    """gptme/gptme-contrib#2972: ``--cleanup`` is also the SIGTERM path, so it
    must not wait ``plan.timeout + 30`` while the await waiter still may."""
    from dataclasses import replace

    from gptme_runloops.assigned_issue_ack import (
        CLEANUP_TIMEOUT_SECONDS,
        run_assigned_issue_ack,
    )

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    plan = replace(plan, timeout=session_timeout)
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    hooks = make_hooks(run_cmd=fake, assigned_issue_ack=["ack-hook"])

    run_assigned_issue_ack(item, plan, config, hooks)
    run_assigned_issue_ack(item, plan, config, hooks, stop_file=tmp_path / "stop")

    cleanup, await_ = fake.find("ack-hook")
    assert "--cleanup" in cleanup["argv"]
    assert cleanup["timeout"] == min(session_timeout + 30, CLEANUP_TIMEOUT_SECONDS)
    # Leave at least five seconds for finalization within a 30s service stop.
    assert cleanup["timeout"] <= 25
    assert "--await-response" in await_["argv"]
    assert await_["timeout"] == session_timeout + 30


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


@pytest.mark.parametrize("exit_code", [0, 75, 76])
def test_ack_failure_preserves_bookkeeping_and_cleanup(tmp_path, exit_code):
    from .test_run_item import _ledger_rows

    item = make_item(types=["assigned_issue"], detail="pending_reply_followup")
    config = make_config(tmp_path)
    fake = FakeRunCmd().on("/fake/run.sh", returncode=exit_code)
    ack_calls = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            ack_calls.append(argv)
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        return fake(argv, **kwargs)

    result = run_work_file(
        _write_work_file(tmp_path, item),
        config,
        make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"]),
        backend="codex",
    )
    assert result == exit_code
    assert len(ack_calls) == 2
    startup = next(argv for argv in ack_calls if "--await-response" in argv)
    cleanup = next(argv for argv in ack_calls if "--cleanup" in argv)
    for flag in ("--session-id", "--backend", "--detail", "--since"):
        assert cleanup[cleanup.index(flag) + 1] == startup[startup.index(flag) + 1]
    assert cleanup[cleanup.index("--since") + 1]
    completed = [row for row in _ledger_rows(config) if row["phase"] == "completed"]
    assert len(completed) == 1
    assert completed[0]["outcome"] == ("deferred" if exit_code else "succeeded")


def test_termination_joins_waiter_then_cleans_up(tmp_path):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    events = []
    waiting = threading.Event()
    fake = FakeRunCmd()

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            if "--cleanup" in argv:
                events.append("cleanup")
            else:
                stop = Path(argv[argv.index("--stop-file") + 1])
                waiting.set()
                for _ in range(500):
                    if stop.exists():
                        break
                    threading.Event().wait(0.01)
                assert stop.exists(), "waiter timed out without a shutdown signal"
                events.append("waiter_stopped")
            return subprocess.CompletedProcess(argv, 0, stdout="{}")
        if argv[0] == "/fake/run.sh":
            assert waiting.wait(1)
            raise SystemExit(143)
        return fake(argv, **kwargs)

    with pytest.raises(SystemExit) as exc:
        execute_plan(
            plan,
            item,
            make_config(tmp_path),
            make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"]),
        )
    assert exc.value.code == 143
    assert events == ["waiter_stopped", "cleanup"]


def test_stop_signal_failure_does_not_discard_runner_result(tmp_path, monkeypatch):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    original_touch = Path.touch

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    outcome = execute_plan(
        plan,
        item,
        make_config(tmp_path),
        make_hooks(run_cmd=FakeRunCmd(), assigned_issue_ack=["ack-hook"]),
    )
    assert outcome.exit_code == 0


def test_failed_stop_signal_bounds_the_waiter_join(tmp_path, monkeypatch):
    """A waiter that never sees the stop file must not hold the item for its
    whole --max-wait-seconds (gptme/gptme-contrib#2932 review finding)."""
    import time

    from gptme_runloops import run_item

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    original_touch = Path.touch
    release = threading.Event()
    fake = FakeRunCmd()

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    cleanups = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            cleanups.append(argv)
        elif argv[0] == "ack-hook":
            release.wait(10)  # models a waiter blocked until its own max-wait
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        return fake(argv, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(run_item, "ACK_UNSIGNALLED_JOIN_SECONDS", 0.2)
    config = make_config(tmp_path)
    hooks = make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"])
    started = time.monotonic()
    try:
        outcome = execute_plan(plan, item, config, hooks)
        elapsed = time.monotonic() - started
        assert not cleanups  # the waiter is still live, nothing to clean yet
        run_post_session(plan, item, outcome, config, hooks)
        assert len(cleanups) == 1  # post-session cleanup, waiter still blocked
    finally:
        release.set()
    assert outcome.exit_code == 0
    assert outcome.ack_result_json == ""
    assert elapsed < 5
    # An ack the abandoned waiter posts late is still cleaned up.
    deadline = time.monotonic() + 5
    while len(cleanups) < 2 and time.monotonic() < deadline:
        threading.Event().wait(0.05)
    assert len(cleanups) == 2


def test_waiter_finishing_at_timeout_preserves_result_and_cleanup_order(
    tmp_path, monkeypatch
):
    from concurrent.futures import Future
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    original_touch = Path.touch
    original_result = Future.result
    timed_out = []
    events = []

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    def result(self, timeout=None):
        if timeout is not None and not timed_out:
            # Model completion just after result() decides to time out, before
            # its caller can handle the exception. No scheduling sleeps needed.
            original_result(self, timeout=5)
            timed_out.append(True)
            raise FuturesTimeoutError
        return original_result(self, timeout=timeout)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            if "--cleanup" in argv:
                events.append("cleanup")
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        if argv[0] == "delivery-hook":
            events.append("delivery")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        return fake(argv, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(Future, "result", result)
    hooks = make_hooks(
        run_cmd=run_cmd,
        assigned_issue_ack=["ack-hook"],
        delivery_check=["delivery-hook"],
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert timed_out == [True]
    assert json.loads(outcome.ack_result_json) == {"acked": True}
    assert events == [], "cleanup must not precede the delivery check"
    run_post_session(plan, item, outcome, config, hooks)
    assert events == ["delivery", "cleanup"]


def test_abandoned_callback_does_not_cleanup_before_delivery_check(
    tmp_path, monkeypatch
):
    """done() false after a timed join still must not clean up before delivery.

    Completing between done() and add_done_callback runs the callback
    synchronously during registration (advisory P1 3228b270 on #3179).
    """
    from concurrent.futures import Future
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    original_touch = Path.touch
    original_result = Future.result
    original_done = Future.done
    timed_out = []
    events = []

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    def result(self, timeout=None):
        if timeout is not None and not timed_out:
            original_result(self, timeout=5)
            timed_out.append(True)
            raise FuturesTimeoutError
        return original_result(self, timeout=timeout)

    def done(self):
        if timed_out:
            return False
        return original_done(self)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            if "--cleanup" in argv:
                events.append("cleanup")
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        if argv[0] == "delivery-hook":
            events.append("delivery")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        return fake(argv, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(Future, "result", result)
    monkeypatch.setattr(Future, "done", done)
    hooks = make_hooks(
        run_cmd=run_cmd,
        assigned_issue_ack=["ack-hook"],
        delivery_check=["delivery-hook"],
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert timed_out == [True]
    assert outcome.ack_result_json == ""
    assert events == [], "abandon callback must not clean up before delivery"
    run_post_session(plan, item, outcome, config, hooks)
    assert events[0] == "delivery"
    assert "cleanup" in events
    assert events.index("delivery") < events.index("cleanup")


def test_waiter_finishing_during_post_session_cleanup_still_cleans_up(
    tmp_path, monkeypatch
):
    """A waiter that finishes during post-session --cleanup must still be replayed.

    AI-review P1 f9968745a4f1 on gptme/gptme-contrib#3184: release() used to
    only set the Event, so a skip-then-never-replay left a late ack.
    """
    from gptme_runloops import run_item

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    original_touch = Path.touch
    events = []
    release_waiter = threading.Event()
    waiter_returned = threading.Event()
    # Registered after the gate's _on_done, so it fires once _on_done has run.
    callbacks_ran = threading.Event()
    # run_assigned_issue_ack swallows exceptions from run_cmd, so asserts in
    # the fake would only log. Record preconditions and assert them below.
    preconditions: list[bool] = []

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            events.append("cleanup")
            if not release_waiter.is_set():
                release_waiter.set()
                # The bound callback must run (and be skipped) while the gate
                # is still closed, so only release() can replay the cleanup.
                preconditions.append(waiter_returned.wait(2))
                preconditions.append(callbacks_ran.wait(2))
            return subprocess.CompletedProcess(argv, 0)
        if argv[0] == "ack-hook":
            release_waiter.wait(10)
            waiter_returned.set()
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        if argv[0] == "delivery-hook":
            events.append("delivery")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        return fake(argv, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(run_item, "ACK_UNSIGNALLED_JOIN_SECONDS", 0.2)
    hooks = make_hooks(
        run_cmd=run_cmd,
        assigned_issue_ack=["ack-hook"],
        delivery_check=["delivery-hook"],
    )
    outcome = execute_plan(plan, item, config, hooks)
    future = outcome.late_ack_cleanup._future
    assert not future.done()
    future.add_done_callback(lambda _f: callbacks_ran.set())
    assert events == []
    run_post_session(plan, item, outcome, config, hooks)
    assert preconditions == [True, True]
    # release() replays synchronously; no later executor callback can add it.
    assert events == ["delivery", "cleanup", "cleanup"]


def test_waiter_done_before_post_session_cleanup_cleans_up_once(tmp_path, monkeypatch):
    """An already-finished waiter is covered by the caller's --cleanup.

    AI-review P2 5e7ad80b66c2 on gptme/gptme-contrib#3184: release() replayed a
    second blocking cleanup (up to 25s) on the interruption path.
    """
    from gptme_runloops import run_item

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    original_touch = Path.touch
    events = []
    release_waiter = threading.Event()

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            events.append("cleanup")
            return subprocess.CompletedProcess(argv, 0)
        if argv[0] == "ack-hook":
            release_waiter.wait(10)
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        if argv[0] == "delivery-hook":
            events.append("delivery")
            return subprocess.CompletedProcess(argv, 0, stdout='{"outcome":"handled"}')
        return fake(argv, **kwargs)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(run_item, "ACK_UNSIGNALLED_JOIN_SECONDS", 0.2)
    hooks = make_hooks(
        run_cmd=run_cmd,
        assigned_issue_ack=["ack-hook"],
        delivery_check=["delivery-hook"],
    )
    outcome = execute_plan(plan, item, config, hooks)
    release_waiter.set()
    future = outcome.late_ack_cleanup._future
    for _ in range(200):
        if future.done():
            break
        threading.Event().wait(0.01)
    assert future.done()
    run_post_session(plan, item, outcome, config, hooks)
    assert events.count("cleanup") == 1


def test_interruption_while_collecting_ack_still_cleans_up(tmp_path, monkeypatch):
    from concurrent.futures import Future

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    fake = FakeRunCmd()

    def interrupted_result(self, *args, **kwargs):
        raise SystemExit(143)

    monkeypatch.setattr(Future, "result", interrupted_result)
    with pytest.raises(SystemExit) as exc:
        execute_plan(
            plan,
            item,
            make_config(tmp_path),
            make_hooks(run_cmd=fake, assigned_issue_ack=["ack-hook"]),
        )
    assert exc.value.code == 143
    calls = fake.find("ack-hook")
    assert len(calls) == 2
    assert "--await-response" in calls[0]["argv"]
    assert "--cleanup" in calls[1]["argv"]


@pytest.mark.parametrize(
    "stage,error_type",
    [
        ("trajectory", RuntimeError),
        ("trajectory", SystemExit),
        ("delivery", SystemExit),
    ],
)
def test_finalization_failure_still_cleans_ack(
    tmp_path, monkeypatch, stage, error_type
):
    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    ack_calls = []

    def fail(*args, **kwargs):
        raise error_type(143)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            ack_calls.append(argv)
        if argv[0] == "delivery-hook":
            fail()
        return fake(argv, **kwargs)

    if stage == "trajectory":
        monkeypatch.setattr("gptme_runloops.run_item.resolve_backend_trajectory", fail)
    with pytest.raises(error_type) as exc:
        run_work_file(
            _write_work_file(tmp_path, item),
            config,
            make_hooks(
                run_cmd=run_cmd,
                assigned_issue_ack=["ack-hook"],
                delivery_check=["delivery-hook"],
                claim_tool=["claim-hook"],
            ),
            backend="codex",
        )
    assert exc.value.args == (143,)
    assert len(ack_calls) == 2
    startup, cleanup = ack_calls
    assert "--await-response" in startup
    assert "--cleanup" in cleanup
    for flag in ("--session-id", "--backend", "--detail", "--since"):
        assert cleanup[cleanup.index(flag) + 1] == startup[startup.index(flag) + 1]
    assert fake.find("work-abandon"), "cleanup must not prevent claim release"


def test_cleanup_timeout_still_releases_claim(tmp_path):
    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    events = []
    cleanup_timeouts = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            events.append("cleanup_timeout")
            cleanup_timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if "work-abandon" in argv:
            events.append("claim_released")
        return fake(argv, **kwargs)

    assert (
        run_work_file(
            _write_work_file(tmp_path, item),
            config,
            make_hooks(
                run_cmd=run_cmd,
                assigned_issue_ack=["ack-hook"],
                claim_tool=["claim-hook"],
            ),
            backend="codex",
        )
        == 0
    )
    assert events == ["cleanup_timeout", "claim_released"]
    assert len(cleanup_timeouts) == 1
    assert cleanup_timeouts[0] <= 25


def test_ack_setup_failure_does_not_prevent_runner(tmp_path, monkeypatch):
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    fake = FakeRunCmd()

    def no_temp_space(*args, **kwargs):
        raise OSError("temporary filesystem full")

    monkeypatch.setattr("gptme_runloops.run_item.TemporaryDirectory", no_temp_space)
    outcome = execute_plan(
        plan,
        item,
        make_config(tmp_path),
        make_hooks(run_cmd=fake, assigned_issue_ack=["ack-hook"]),
    )
    assert outcome.exit_code == 0
    assert len(fake.find("/fake/run.sh")) == 1
    assert not fake.find("ack-hook")


def test_interruption_during_submit_signals_before_join(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    original_submit = ThreadPoolExecutor.submit
    observed_stop = threading.Event()
    fake = FakeRunCmd()

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--await-response" in argv:
            stop = Path(argv[argv.index("--stop-file") + 1])
            for _ in range(100):
                if stop.exists():
                    observed_stop.set()
                    break
                threading.Event().wait(0.01)
        return fake(argv, **kwargs)

    def interrupted_submit(self, *args, **kwargs):
        original_submit(self, *args, **kwargs)
        raise SystemExit(143)

    monkeypatch.setattr(ThreadPoolExecutor, "submit", interrupted_submit)
    with pytest.raises(SystemExit) as exc:
        execute_plan(
            plan,
            item,
            make_config(tmp_path),
            make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"]),
        )
    assert exc.value.code == 143
    assert observed_stop.is_set(), "executor joined without signalling the waiter"
    calls = fake.find("ack-hook")
    assert len(calls) == 2
    assert "--cleanup" in calls[1]["argv"]


def test_interruption_before_post_session_releases_late_ack_gate(tmp_path, monkeypatch):
    """The outer lifecycle must release a gate whose post-session never starts."""
    from gptme_runloops import run_item

    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    original_touch = Path.touch
    release_waiter = threading.Event()
    cleaned = threading.Event()

    def touch(path, *args, **kwargs):
        if path.name == "stop":
            raise OSError("temporary filesystem full")
        return original_touch(path, *args, **kwargs)

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook":
            if "--cleanup" in argv:
                cleaned.set()
            else:
                assert release_waiter.wait(5)
            return subprocess.CompletedProcess(argv, 0, stdout='{"acked":true}')
        return fake(argv, **kwargs)

    def interrupted_post_session(*args, **kwargs):
        raise SystemExit(143)

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(run_item, "ACK_UNSIGNALLED_JOIN_SECONDS", 0.01)
    monkeypatch.setattr(run_item, "run_post_session", interrupted_post_session)
    try:
        with pytest.raises(SystemExit) as exc:
            run_work_file(
                _write_work_file(tmp_path, item),
                config,
                make_hooks(
                    run_cmd=run_cmd,
                    assigned_issue_ack=["ack-hook"],
                    claim_tool=["claim-hook"],
                ),
                backend="codex",
            )
        assert exc.value.code == 143
        assert fake.find("work-abandon")
    finally:
        release_waiter.set()
    assert cleaned.wait(2), "post-session interruption left the late-ack gate closed"


@pytest.mark.parametrize("first_cleanup_seconds", [20, 25])
@pytest.mark.parametrize("interruption", [SystemExit(143), KeyboardInterrupt()])
@pytest.mark.parametrize(
    "exception_chain", ["direct", "context", "cause", "suppressed", "cycle"]
)
def test_waiter_finishing_during_cleanup_shares_stop_budget(
    tmp_path, monkeypatch, first_cleanup_seconds, interruption, exception_chain
):
    """Replay must not spend a second 25s before claim release on interruption."""
    from concurrent.futures import Future

    from gptme_runloops import assigned_issue_ack, run_item

    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    item = make_item(types=["assigned_issue"])
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    future = Future()
    timeouts = []

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            timeouts.append(kwargs["timeout"])
            clock[0] += kwargs["timeout"] if future.done() else first_cleanup_seconds
            if not future.done():
                future.set_result("{}")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return fake(argv, **kwargs)

    def interrupted_execute(plan, item, config, hooks, **kwargs):
        gate = kwargs["late_ack_cleanup"]
        gate.bind(
            future,
            lambda deadline: assigned_issue_ack.run_assigned_issue_ack(
                item, plan, config, hooks, cleanup_deadline=deadline
            ),
        )
        if exception_chain == "direct":
            raise interruption
        if exception_chain == "cause":
            # Explicit cause without implicit context must also retain the stop.
            raise RuntimeError("finalization failed") from interruption
        try:
            raise interruption
        except BaseException:
            if exception_chain == "suppressed":
                raise RuntimeError("finalization failed") from None
            if exception_chain == "cycle":
                # Exception chains can be cyclic; traversal must still terminate.
                outer = RuntimeError("finalization failed")
                outer.__cause__ = outer
                raise outer
            raise RuntimeError("finalization failed")

    monkeypatch.setattr(run_item, "_execute_plan", interrupted_execute)
    expected = type(interruption) if exception_chain == "direct" else RuntimeError
    with pytest.raises(expected) as exc:
        run_work_file(
            _write_work_file(tmp_path, item),
            config,
            make_hooks(
                run_cmd=run_cmd,
                assigned_issue_ack=["ack-hook"],
                claim_tool=["claim-hook"],
            ),
            backend="codex",
        )
    if isinstance(exc.value, SystemExit):
        assert exc.value.code == 143
    assert fake.find("work-abandon")
    assert clock[0] - 100 <= 25, "serial cleanup exhausted the service stop budget"
    assert timeouts == ([25, 5] if first_cleanup_seconds == 20 else [25])


@pytest.mark.parametrize("first_cleanup_seconds", [20, 25])
def test_normal_post_session_replays_late_ack_after_cleanup_timeout(
    tmp_path, monkeypatch, first_cleanup_seconds
):
    """Normal completion has no service-stop deadline to drop a late ack for."""
    from concurrent.futures import Future

    from gptme_runloops import assigned_issue_ack

    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    outcome = execute_plan(plan, item, config, make_hooks(run_cmd=fake))
    future = Future()
    timeouts = []
    ack_present = [False]

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            timeouts.append(kwargs["timeout"])
            if not future.done():
                clock[0] += first_cleanup_seconds
                ack_present[0] = True
                future.set_result("{}")
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            ack_present[0] = False
            return subprocess.CompletedProcess(argv, 0)
        return fake(argv, **kwargs)

    hooks = make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"])
    outcome.late_ack_cleanup.bind(
        future,
        lambda deadline: assigned_issue_ack.run_assigned_issue_ack(
            item, plan, config, hooks, cleanup_deadline=deadline
        ),
    )
    run_post_session(plan, item, outcome, config, hooks)
    assert timeouts == [25, 25], "normal replay must get its own bounded attempt"
    assert not ack_present[0], "late acknowledgement was dropped after timeout"


@pytest.mark.parametrize("chain", ["none", "ordinary", "cycle"])
def test_non_interrupt_exception_chain_has_no_stop_deadline(chain):
    from gptme_runloops.assigned_issue_ack import _is_interrupted

    exc = RuntimeError("ordinary failure")
    if chain == "ordinary":
        exc.__cause__ = OSError("another ordinary failure")
    elif chain == "cycle":
        exc.__context__ = exc
    assert not _is_interrupted(exc)
    assert not _is_interrupted(None)


def test_ordinary_exception_replays_late_ack_with_fresh_budget(tmp_path, monkeypatch):
    """Only interruption shares the stop budget; a RuntimeError has no deadline."""
    from concurrent.futures import Future

    from gptme_runloops import assigned_issue_ack, run_item

    clock = [100.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    item = make_item(types=["assigned_issue"])
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    config = make_config(tmp_path)
    fake = FakeRunCmd()
    outcome = execute_plan(plan, item, config, make_hooks(run_cmd=fake))
    future = Future()
    timeouts = []
    ack_present = [False]

    def run_cmd(argv, **kwargs):
        if argv[0] == "ack-hook" and "--cleanup" in argv:
            timeouts.append(kwargs["timeout"])
            if not future.done():
                clock[0] += 25
                ack_present[0] = True
                future.set_result("{}")
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            ack_present[0] = False
            return subprocess.CompletedProcess(argv, 0)
        return fake(argv, **kwargs)

    def failing_post_session(*args, **kwargs):
        raise RuntimeError("post-session bug")

    monkeypatch.setattr(run_item, "_run_post_session", failing_post_session)
    hooks = make_hooks(run_cmd=run_cmd, assigned_issue_ack=["ack-hook"])
    outcome.late_ack_cleanup.bind(
        future,
        lambda deadline: assigned_issue_ack.run_assigned_issue_ack(
            item, plan, config, hooks, cleanup_deadline=deadline
        ),
    )
    with pytest.raises(RuntimeError, match="post-session bug"):
        run_post_session(plan, item, outcome, config, hooks)
    assert timeouts == [25, 25], "a non-interrupt exception reused the stop budget"
    assert not ack_present[0], "late acknowledgement was dropped after timeout"

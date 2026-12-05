"""Acting on a PR owner: message, resume as a fork, queue, or start fresh."""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path

import pytest
from gptme_runloops import run_item
from gptme_runloops.pr_owner import Owner, RouteDecision
from gptme_runloops.pr_resume import deliver_message, lock_owner
from gptme_runloops.run_item import (
    RunItem,
    RunItemConfig,
    RunItemHooks,
    derive_lock_paths,
    predict_cc_trajectory_path,
    run_work_file,
)

OWNER = "11111111-2222-3333-4444-555555555555"
HOOK = Path(__file__).parents[3] / "scripts/claude-code-hooks/pr-event-inbox.py"


@pytest.fixture(autouse=True)
def isolated_cc_failure_logs(tmp_path, monkeypatch):
    # Exercise the real failure classifier without reading or unlinking a live
    # runner's /tmp/cc-last-session-log.txt or its referenced stream.
    # A CLAUDE_CONFIG_DIR inherited from the caller (e.g. a Claude Code session)
    # redirects run_item's transcript lookup and claude args, which these tests
    # script themselves.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        run_item,
        "_inspect_cc_failure",
        partial(run_item._inspect_cc_failure, tmp_dir=tmp_path),
    )


def run_hook(inbox: Path, **payload) -> str:
    return subprocess.run(
        [sys.executable, str(HOOK), "--inbox", str(inbox)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        env={},
    ).stdout


class Runner:
    """Stands in for run.sh: writes the transcript a forked resume would."""

    def __init__(self, config: RunItemConfig, exits=(0,), starts=True) -> None:
        self.config, self.exits, self.starts = config, list(exits), starts
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        if argv[0] != "/fake/run.sh":
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.calls.append(argv)
        code = self.exits.pop(0) if self.exits else 0
        if self.starts and "--claude-args" in argv:
            path = transcript(self.config, kwargs["env"]["CC_SESSION_ID"])
            path.write_text('{"uuid": "old"}\n{"uuid": "new"}\n')
        return subprocess.CompletedProcess(argv, code, "", "")


def transcript(config: RunItemConfig, session_id: str) -> Path:
    path = Path(
        predict_cc_trajectory_path(
            config.resolved_cc_projects_dir, config.workspace, session_id
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def setup(tmp_path: Path, route: str, *, owner_transcript=True, **config_kw):
    kwargs = dict(
        workspace=tmp_path,
        author="bot",
        state_dir=tmp_path / "state-dir",
        pending_state_dir=tmp_path / "pending",
        lock_dir=tmp_path,
        lock_history=tmp_path / "lock-history.log",
        records_dir=tmp_path / "records",
        dispatch_ledger=tmp_path / "dispatch.jsonl",
        cc_projects_dir=tmp_path / "cc",
        cc_credentials_path=tmp_path / "credentials.json",
        pr_owner_mode="on",
        pr_owner_event_types="pr_update ci_failure",
    )
    kwargs.update(config_kw)
    config = RunItemConfig(**kwargs)
    if owner_transcript:
        transcript(config, OWNER).write_text('{"uuid": "old"}\n')

    def resolve(ref, policy):
        owner = Owner(session_id=OWNER, harness="claude-code", resume_id=OWNER)
        return RouteDecision(ref, route, "test", "sha", owner)

    work = tmp_path / "work.jsonl"
    work.write_text(
        json.dumps(
            {
                "repo": "o/r",
                "number": 7,
                "title": "t",
                "detail": "review comment",
                "types": ["pr_update"],
                "type": "pr_update",
            }
        )
        + "\n"
    )
    assert RunItem.from_grouped_json(work.read_text()).number == 7
    return config, work, resolve


def run(config, work, resolve, runner) -> int:
    hooks = RunItemHooks(
        runner=["/fake/run.sh"], run_cmd=runner, resolve_pr_owner=resolve
    )
    return run_work_file(work, config, hooks, backend="claude-code")


def routes(config) -> list[dict]:
    path = config.resolved_pr_owner_state_dir / "routes.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def phases(config) -> list[str]:
    return [
        json.loads(line)["phase"]
        for line in config.resolved_dispatch_ledger.read_text().splitlines()
    ]


def test_resume_forks_the_owner_and_accounts_only_new_records(tmp_path) -> None:
    config, work, resolve = setup(tmp_path, "resume")
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 0
    [argv] = runner.calls
    assert argv[argv.index("--claude-args") + 1] == f"--resume {OWNER} --fork-session"
    assert argv[-1].startswith("You are resuming the session")
    [delta] = (config.resolved_pr_owner_state_dir / "trajectories").glob("*.jsonl")
    assert delta.read_text() == '{"uuid": "new"}\n'
    assert transcript(config, OWNER).read_text() == '{"uuid": "old"}\n'
    assert routes(config)[-1]["started"] is True
    # released for the next event
    assert lock_owner(config.resolved_pr_owner_state_dir, OWNER) is not None


@pytest.mark.parametrize(
    "config_kw",
    [
        {"pr_owner_mode": "shadow"},
        {"pr_owner_mode": "off"},
        {"pr_owner_event_types": "ci_failure"},
        {"owner_transcript": False},
    ],
)
def test_not_adopted_or_not_resumable_runs_fresh(tmp_path, config_kw) -> None:
    config, work, resolve = setup(tmp_path, "resume", **config_kw)
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 0
    [argv] = runner.calls
    assert "--claude-args" not in argv


def test_resolver_failure_runs_fresh(tmp_path) -> None:
    config, work, _ = setup(tmp_path, "resume")

    def broken(ref, policy):
        raise subprocess.SubprocessError("gh down")

    runner = Runner(config)
    assert run(config, work, broken, runner) == 0
    assert len(runner.calls) == 1
    assert routes(config)[0]["action_reason"] == "routing-error"


def test_resume_that_never_starts_falls_back_to_fresh(tmp_path) -> None:
    config, work, resolve = setup(tmp_path, "resume")
    runner = Runner(config, exits=[1, 0], starts=False)
    assert run(config, work, resolve, runner) == 0
    assert ["--claude-args" in argv for argv in runner.calls] == [True, False]


def test_stale_fork_does_not_count_as_a_started_resume(tmp_path, monkeypatch) -> None:
    config, work, resolve = setup(tmp_path, "resume")
    monkeypatch.setattr(run_item.time, "time", lambda: 1800000000.0)
    first = Runner(config)
    assert run(config, work, resolve, first) == 0
    second = Runner(config, exits=[1, 0], starts=False)
    assert run(config, work, resolve, second) == 0
    assert ["--claude-args" in argv for argv in second.calls] == [True, False]
    assert routes(config)[-1]["started"] is False


def test_snapshot_failure_runs_fresh_without_delivering(tmp_path, monkeypatch) -> None:
    config, work, resolve = setup(tmp_path, "message", pr_owner_message_wait_sec=30)
    original = run_item.promote_item_state

    def missing_snapshot(config_, *args, **kwargs):
        if config_.state_dir != config.state_dir:
            raise FileNotFoundError("pending snapshot was replaced")
        return original(config_, *args, **kwargs)

    monkeypatch.setattr(run_item, "promote_item_state", missing_snapshot)
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 0
    assert len(runner.calls) == 1
    assert "--claude-args" not in runner.calls[0]
    assert not (config.resolved_pr_owner_state_dir / "inbox").exists()
    assert phases(config)[-1] == "completed"


def test_event_during_a_resume_is_queued_not_run(tmp_path) -> None:
    config, work, resolve = setup(tmp_path, "resume")
    held = lock_owner(config.resolved_pr_owner_state_dir, OWNER)
    assert held is not None
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 75
    assert runner.calls == []
    assert routes(config)[0]["action"] == "defer"
    completed = json.loads(config.resolved_dispatch_ledger.read_text().splitlines()[-1])
    assert completed["exit_code"] == 75
    assert completed["failures"] == 0
    held.close()
    assert run(config, work, resolve, runner) == 0
    assert len(runner.calls) == 1


@pytest.mark.parametrize("carried", [True, False])
def test_running_owner_takes_the_message_through_the_hook(tmp_path, carried) -> None:
    config, work, resolve = setup(tmp_path, "message", pr_owner_message_wait_sec=30)
    inbox = config.resolved_pr_owner_state_dir / "inbox"
    config.pending_state_dir.mkdir()
    pending = {
        "o-r-pr-7.state": "head-sha",
        "o-r-issue-7.state": "issue-watermark",
        "notif-123.state": "2026-12-02T18:00:00Z",
        "notif-123.map": "o/r#7",
        "o-r-pr-8.state": "sibling-head",
        "notif-456.state": "2026-12-02T19:00:00Z",
        "notif-456.map": "o/r#8",
    }
    for name, value in pending.items():
        (config.pending_state_dir / name).write_text(value)
    payload = json.loads(work.read_text())
    # The carried watermark is newer than the shared pending snapshot.
    if carried:
        payload["notification_states"] = [
            {"id": "123", "updated_at": "2026-12-02T18:30:00Z"}
        ]
    work.write_text(json.dumps(payload) + "\n")
    seen: list[str] = []

    def owner_session() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not seen:
            out = run_hook(inbox, hook_event_name="PostToolUse", session_id=OWNER)
            if out:
                # A parent sweep advanced the shared pending snapshot while
                # delivery waited. Only the dispatched watermark was handled.
                (config.pending_state_dir / "o-r-pr-7.state").write_text("new-head")
                (config.pending_state_dir / "notif-123.state").write_text(
                    "2026-12-02T19:30:00Z"
                )
                seen.append(out)
            time.sleep(0.1)

    thread = threading.Thread(target=owner_session)
    thread.start()
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 0
    thread.join()
    assert runner.calls == []
    context = json.loads(seen[0])["hookSpecificOutput"]["additionalContext"]
    assert "o/r#7" in context and "review comment" in context
    assert "delivered_to_owner" in phases(config)
    for name in ("o-r-pr-7.state", "o-r-issue-7.state", "notif-123.map"):
        assert (config.state_dir / name).read_text() == pending[name]
    expected = "2026-12-02T18:30:00Z" if carried else pending["notif-123.state"]
    assert (config.state_dir / "notif-123.state").read_text() == expected
    for name in ("o-r-pr-8.state", "notif-456.state", "notif-456.map"):
        assert not (config.state_dir / name).exists()
    completed = json.loads(config.resolved_dispatch_ledger.read_text().splitlines()[-1])
    assert completed["phase"] == "completed"
    assert completed["effect"] == "observed"
    assert completed["outcome"] == "succeeded"


def test_running_owner_in_same_slot_defers_without_consuming_state(tmp_path) -> None:
    config, work, resolve = setup(tmp_path, "message", pr_owner_message_wait_sec=30)
    config.pending_state_dir.mkdir()
    name = "o-r-pr-7.state"
    (config.pending_state_dir / name).write_text("pending-head")
    lock_file, _ = derive_lock_paths(config, "o-r-7")
    runner = Runner(config)
    with lock_file.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        hooks = RunItemHooks(
            runner=["/fake/run.sh"], run_cmd=runner, resolve_pr_owner=resolve
        )
        assert (
            run_work_file(work, config, hooks, backend="claude-code", slot_key="o-r-7")
            == 0
        )
    assert not runner.calls
    assert not (config.state_dir / name).exists()
    assert (config.pending_state_dir / name).read_text() == "pending-head"
    assert not (config.resolved_pr_owner_state_dir / "inbox").exists()


def test_unread_message_is_withdrawn_and_runs_fresh(tmp_path) -> None:
    config, work, resolve = setup(tmp_path, "message", pr_owner_message_wait_sec=1)
    runner = Runner(config)
    assert run(config, work, resolve, runner) == 0
    assert len(runner.calls) == 1
    inbox = config.resolved_pr_owner_state_dir / "inbox"
    # a hook firing later must not receive the event a second time
    assert run_hook(inbox, hook_event_name="Stop", session_id=OWNER) == ""


def test_hook_stop_blocks_and_subagents_do_not_consume(tmp_path) -> None:
    clock = iter([0.0, 0.0, 100.0])
    outputs: list[str] = []

    def during_wait(_seconds: float) -> None:
        outputs.append(
            run_hook(
                tmp_path, hook_event_name="PostToolUse", session_id=OWNER, agent_id="a"
            )
        )
        outputs.append(run_hook(tmp_path, hook_event_name="Stop", session_id=OWNER))

    assert deliver_message(
        tmp_path, OWNER, "fix CI", 10, sleep=during_wait, clock=lambda: next(clock)
    )
    assert outputs[0] == ""
    assert json.loads(outputs[1])["decision"] == "block"


def test_hook_leaves_an_unreadable_message_for_the_sender(tmp_path) -> None:
    """Renaming before reading reported an unread message as delivered (#2736)."""
    box = tmp_path / OWNER
    box.mkdir()
    (box / "1.pending").write_text("readable")
    (box / "2.pending").write_bytes(b"\xff")
    (box / "3.pending").mkdir()  # read raises an OSError
    out = run_hook(tmp_path, hook_event_name="PostToolUse", session_id=OWNER)
    assert "readable" in out
    assert sorted(p.name for p in box.iterdir()) == [
        "1.taken",
        "2.pending",
        "3.pending",
    ]

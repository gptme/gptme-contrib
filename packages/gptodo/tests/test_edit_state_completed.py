"""Tests for auto-injection of completed when editing state to done/cancelled.

When `gptodo edit --set state done` (or cancelled) is called, `completed` should
be automatically populated with the current UTC datetime if it is not already set.
This provides a machine-readable completion timestamp without requiring callers to
set it manually.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import load_tasks
from gptodo.validate_frontmatter import validate_timestamp_syntax


ACTIVE_TASK = """\
---
state: active
created: 2026-06-16T00:00:00+00:00
---
# Some Active Task
"""

ACTIVE_TASK_WITH_COMPLETED = """\
---
state: active
created: 2026-06-16T00:00:00+00:00
completed: 2026-06-10T12:00:00+00:00
---
# Task With Pre-existing Completed
"""

RECURRING_TASK = """\
---
state: active
created: 2026-06-16T00:00:00+00:00
recur: 7d
wait: 2026-06-23T00:00:00+00:00
---
# A Recurring Task
"""

RECURRING_TASK_WITH_COMPLETED = """\
---
state: active
created: 2026-06-16T00:00:00+00:00
recur: 7d
wait: 2026-06-23T00:00:00+00:00
completed: 2026-06-10T12:00:00+00:00
---
# A Recurring Task With A Stale Stamp
"""


def test_edit_state_done_auto_sets_completed(tmp_path: Path, monkeypatch) -> None:
    """Transitioning to done auto-injects completed as a UTC ISO datetime."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK)

    monkeypatch.chdir(tmp_path)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])
    after = datetime.now(timezone.utc)

    assert result.exit_code == 0, f"edit failed: {result.output}"

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.metadata["state"] == "done"
    assert "completed" in task.metadata, "completed should be auto-set on done transition"
    assert "completed: None ->" in result.output
    injected = datetime.fromisoformat(str(task.metadata["completed"]))
    if injected.tzinfo is None:
        injected = injected.replace(tzinfo=timezone.utc)
    assert (
        before <= injected <= after
    ), f"completed {injected!r} not between {before!r} and {after!r}"
    raw_frontmatter = (tasks_dir / "my-task.md").read_text().split("---", maxsplit=2)[1]
    assert validate_timestamp_syntax(raw_frontmatter) == []


def test_edit_state_cancelled_auto_sets_completed(tmp_path: Path, monkeypatch) -> None:
    """Transitioning to cancelled auto-injects completed as a UTC ISO datetime."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK)

    monkeypatch.chdir(tmp_path)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "cancelled"])
    after = datetime.now(timezone.utc)

    assert result.exit_code == 0, f"edit failed: {result.output}"

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    task = tasks[0]
    assert task.metadata["state"] == "cancelled"
    assert "completed" in task.metadata, "completed should be auto-set on cancelled transition"
    injected = datetime.fromisoformat(str(task.metadata["completed"]))
    if injected.tzinfo is None:
        injected = injected.replace(tzinfo=timezone.utc)
    assert before <= injected <= after


def test_edit_state_done_replaces_stale_completed(tmp_path: Path, monkeypatch) -> None:
    """A task reopened outside gptodo gets a fresh completion timestamp."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK_WITH_COMPLETED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, f"edit failed: {result.output}"

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    stored = datetime.fromisoformat(str(tasks[0].metadata["completed"]))
    assert stored > datetime(2026, 6, 10, 12, tzinfo=timezone.utc)


def test_edit_unrelated_field_does_not_inject_completed(tmp_path: Path, monkeypatch) -> None:
    """Editing an unrelated field on an active task must NOT inject completed."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "priority", "high"])

    assert result.exit_code == 0, f"edit failed: {result.output}"

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    assert (
        "completed" not in tasks[0].metadata
    ), "completed must not be injected when only editing an unrelated field"


def test_edit_state_done_recurring_does_not_set_completed(tmp_path: Path, monkeypatch) -> None:
    """Recurring tasks transitioning to done reset to waiting and must not get completed."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(RECURRING_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, f"edit failed: {result.output}"

    tasks = load_tasks(tasks_dir)
    assert len(tasks) == 1
    task = tasks[0]
    # Recurring tasks reset to waiting — completed should not be stamped on reset
    assert task.metadata["state"] == "waiting", "recurring task must reset to waiting"
    assert (
        "completed" not in task.metadata
    ), "recurring done tasks must not carry a completed stamp into the next cycle"


def test_reopening_terminal_task_clears_completed_for_next_cycle(
    tmp_path: Path, monkeypatch
) -> None:
    """Reopening a terminal task drops the stamp so re-completion re-stamps it.

    Without the reopen-clear, the stale first-close value survives and the
    ``not post.metadata.get("completed")`` guard suppresses the second stamp,
    leaving the task permanently advertising its *first* completion time.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(
        ACTIVE_TASK_WITH_COMPLETED.replace("state: active", "state: done")
    )

    monkeypatch.chdir(tmp_path)
    reopened = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "active", "--force"])
    assert reopened.exit_code == 0, reopened.output
    assert "completed" not in load_tasks(tasks_dir)[0].metadata

    closed = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])
    assert closed.exit_code == 0, closed.output
    completed = datetime.fromisoformat(str(load_tasks(tasks_dir)[0].metadata["completed"]))
    assert completed > datetime(2026, 6, 10, 12, tzinfo=timezone.utc)


def test_reopening_preserves_explicitly_set_completed(tmp_path: Path, monkeypatch) -> None:
    """An explicit ``--set completed`` survives the reopen-clear in the same edit."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(
        ACTIVE_TASK_WITH_COMPLETED.replace("state: active", "state: done")
    )

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "edit",
            "my-task",
            "--set",
            "state",
            "active",
            "--set",
            "completed",
            "2026-01-01T00:00:00+00:00",
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    assert load_tasks(tasks_dir)[0].metadata["completed"] == "2026-01-01T00:00:00+00:00"


def test_malformed_recur_is_terminal_and_gets_completed(tmp_path: Path, monkeypatch) -> None:
    """A recur: that is not a rule never resets the task, so done is final.

    The stamp, the cleanup of scheduling fields and the reset must agree, or such
    tasks end up permanently done with no completed stamp.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(RECURRING_TASK.replace("recur: 7d", "recur: sometimes"))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    task = load_tasks(tasks_dir)[0]
    assert task.metadata["state"] == "done", "a malformed recur must not reset to waiting"
    assert "completed" in task.metadata
    assert "wait" not in task.metadata, "terminal tasks must not keep a stale wait:"


def test_cron_recur_resets_and_keeps_next_action(tmp_path: Path, monkeypatch) -> None:
    """A cron task comes back like an interval task, on the day the rule names."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(
        """\
---
state: active
created: 2026-06-16T00:00:00+00:00
recur: "0 0 * * 1"
wait: 2026-09-02
next_action: run the weekly export
---
# Cron Task
"""
    )

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    metadata = load_tasks(tasks_dir)[0].metadata
    assert metadata["state"] == "waiting"
    assert "completed" not in metadata
    assert metadata["next_action"] == "run the weekly export"
    returns = date.fromisoformat(str(metadata["wait"]))
    assert returns > date.today()
    assert returns.strftime("%a") == "Mon", "the Wednesday in wait must not move the rule"


def test_recurring_reset_preserves_explicitly_set_completed(tmp_path: Path, monkeypatch) -> None:
    """`--set completed <value>` survives the recurrence reset.

    The stamp/clear pair documents that an explicit user value wins over the
    automation in either direction; the recurrence reset must honour the same
    contract instead of silently dropping the field the caller just set.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(RECURRING_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "edit",
            "my-task",
            "--set",
            "state",
            "done",
            "--set",
            "completed",
            "2026-05-01T00:00:00+00:00",
        ],
    )

    assert result.exit_code == 0, result.output
    task = load_tasks(tasks_dir)[0]
    assert task.metadata["state"] == "waiting", "7d recur must still reset to waiting"
    assert (
        str(task.metadata.get("completed")) == "2026-05-01T00:00:00+00:00"
    ), "an explicit --set completed must not be silently deleted by the recurrence reset"


def test_explicit_completed_clear_wins_over_auto_stamp(tmp_path: Path, monkeypatch) -> None:
    """``--set completed none`` is not silently undone by the auto-stamp."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK_WITH_COMPLETED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "edit",
            "my-task",
            "--set",
            "state",
            "done",
            "--set",
            "completed",
            "none",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "completed" not in load_tasks(tasks_dir)[0].metadata


def test_resaving_already_done_task_does_not_fabricate_completed(
    tmp_path: Path, monkeypatch
) -> None:
    """An idempotent re-save of an already-done task must not stamp "just now".

    ``--set state done`` on a task that is *already* done is a no-op transition,
    but the change is still recorded, so a post-edit-only check would stamp it.
    Legacy tasks closed before this feature shipped carry no ``completed``; a
    fabricated "completed just now" corrupts the very completion-duration and
    fast-close signals the stamp exists to measure.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(ACTIVE_TASK.replace("state: active", "state: done"))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    task = load_tasks(tasks_dir)[0]
    assert task.metadata["state"] == "done"
    assert "completed" not in task.metadata, (
        "re-saving an already-done task must not fabricate a completion time; "
        "only a real non-terminal → terminal transition stamps"
    )


@pytest.mark.parametrize(
    ("from_state", "to_state", "extra_frontmatter"),
    [
        ("waiting", "active", "waiting_for: someone\n"),
        ("backlog", "todo", ""),
    ],
)
def test_forward_transition_preserves_completed(
    tmp_path: Path, monkeypatch, from_state: str, to_state: str, extra_frontmatter: str
) -> None:
    """Ordinary forward transitions must not delete a ``completed`` the task carries.

    The reopen-clear exists for terminal → open only. Keyed off the post-edit
    state alone it also fires on waiting → active / backlog → todo, silently
    dropping a stamp that was set manually or left from an earlier cycle.
    """
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(
        ACTIVE_TASK_WITH_COMPLETED.replace("state: active", f"state: {from_state}").replace(
            "completed:", f"{extra_frontmatter}completed:"
        )
    )

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", to_state])

    assert result.exit_code == 0, result.output
    task = load_tasks(tasks_dir)[0]
    assert task.metadata["state"] == to_state
    assert (
        "completed" in task.metadata
    ), f"{from_state} → {to_state} is not a reopen; completed must survive"
    stored = datetime.fromisoformat(str(task.metadata["completed"]))
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)


def test_recurring_reset_removes_existing_completed(tmp_path: Path, monkeypatch) -> None:
    """The recurrence reset drops a stale stamp carried in from a previous cycle."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "my-task.md").write_text(RECURRING_TASK_WITH_COMPLETED)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["edit", "my-task", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    task = load_tasks(tasks_dir)[0]
    assert task.metadata["state"] == "waiting"
    assert "completed" not in task.metadata

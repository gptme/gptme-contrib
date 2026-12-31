"""Tests for `gptodo expire` — auto-reap long-quiet tasks to unclutter the queue.

Gordon 2026-07-01: `expired` is a soft-terminal state auto-applied by
`gptodo expire` when nobody touched a task in backlog/todo for the whole expire
window (default 90 days). Revival is a plain
`gptodo edit --set state <backlog|todo>` — no --force needed — because the
point is to unclutter, not to permanently kill.

These tests cover:

  1. Default 90d window reaps only tasks that meet ALL predicates
     (state, age, no recur, no future wait, non-high priority).
  2. --days N adjusts the window.
  3. --state restricts which eligible states get reaped.
  4. --dry-run reports but does not mutate.
  5. Recurring tasks (recur:) are never reaped even when old.
  6. Tasks with a future wait: date are never reaped even when old.
  7. active/waiting/ready_for_review/done/cancelled are never reaped
     regardless of age.
  8. Expired tasks stamp expired_from and expired_at.
  9. Revival: expired → backlog is a legal transition without --force.
 10. A second run on the same tree finds nothing new to expire, except a
     prerequisite whose last open dependent expired in the run before.
 11. --json emits a stable machine-readable contract.
 12. Expired tasks are excluded from `gptodo ready` and `gptodo next`.
 13. High-priority tasks are never reaped regardless of age.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import load_tasks


def _write(
    tasks_dir: Path,
    name: str,
    state: str,
    created: str,
    extra: str = "",
    touched: datetime | None = None,
) -> None:
    """Write a task file last touched at ``touched`` (default: when it was created)."""
    fm_lines = [f"state: {state}", f"created: {created}"]
    if extra.strip():
        fm_lines.append(extra.strip())
    path = tasks_dir / f"{name}.md"
    path.write_text("---\n" + "\n".join(fm_lines) + "\n---\n# " + name + "\n")
    if touched is None:
        touched = datetime.fromisoformat(created)
    if touched.tzinfo is None:
        touched = touched.replace(tzinfo=timezone.utc)
    os.utime(path, (touched.timestamp(), touched.timestamp()))


def _iso(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


# ---------- Basic reaping ------------------------------------------------------


def test_expire_reaps_stale_backlog_task(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"
    assert tasks[0].metadata["expired_from"] == "backlog"
    assert "expired_at" in tasks[0].metadata


def test_expire_leaves_fresh_task_untouched(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "fresh", "backlog", _iso(10))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "backlog"
    assert "expired_from" not in tasks[0].metadata


def test_expire_custom_days_window(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "middle-aged", "todo", _iso(40))

    monkeypatch.chdir(tmp_path)
    # 90d default would skip a 40d task; 30d window reaps it.
    result = CliRunner().invoke(cli, ["expire", "--days", "30"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"
    assert tasks[0].metadata["expired_from"] == "todo"


def test_expire_multiple_task_states(tmp_path: Path, monkeypatch) -> None:
    """Default should reap backlog and todo when quiet — nothing else."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old-backlog", "backlog", _iso(100))
    _write(tasks_dir, "old-todo", "todo", _iso(100))
    _write(tasks_dir, "old-someday", "someday", _iso(100))
    _write(tasks_dir, "old-active", "active", _iso(200))
    _write(tasks_dir, "old-waiting", "waiting", _iso(200))
    _write(tasks_dir, "old-review", "ready_for_review", _iso(200))
    _write(tasks_dir, "old-done", "done", _iso(200))
    _write(tasks_dir, "old-cancelled", "cancelled", _iso(200))
    _write(tasks_dir, "old-draft", "draft", _iso(200))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])
    assert result.exit_code == 0, result.output

    by_name = {t.name: t for t in load_tasks(tasks_dir)}
    assert by_name["old-backlog"].metadata["state"] == "expired"
    assert by_name["old-todo"].metadata["state"] == "expired"
    assert by_name["old-someday"].metadata["state"] == "someday"
    assert by_name["old-active"].metadata["state"] == "active"
    assert by_name["old-waiting"].metadata["state"] == "waiting"
    assert by_name["old-review"].metadata["state"] == "ready_for_review"
    assert by_name["old-done"].metadata["state"] == "done"
    assert by_name["old-cancelled"].metadata["state"] == "cancelled"
    assert by_name["old-draft"].metadata["state"] == "draft"


# ---------- --state filter -----------------------------------------------------


def test_expire_state_filter(tmp_path: Path, monkeypatch) -> None:
    """--state backlog should reap only backlog, leaving old todo/someday alone."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old-backlog", "backlog", _iso(200))
    _write(tasks_dir, "old-todo", "todo", _iso(200))
    _write(tasks_dir, "old-someday", "someday", _iso(200))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--state", "backlog"])
    assert result.exit_code == 0, result.output

    by_name = {t.name: t for t in load_tasks(tasks_dir)}
    assert by_name["old-backlog"].metadata["state"] == "expired"
    assert by_name["old-todo"].metadata["state"] == "todo"
    assert by_name["old-someday"].metadata["state"] == "someday"


# ---------- --dry-run ----------------------------------------------------------


def test_expire_dry_run_does_not_mutate(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Would expire" in result.output
    # File untouched
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "backlog"


# ---------- Skip predicates ----------------------------------------------------


def test_expire_skips_recurring_tasks(tmp_path: Path, monkeypatch) -> None:
    """Recurring tasks are legitimately dormant between fires — never reap."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "weekly-review", "todo", _iso(365), extra="recur: 7d")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "todo"


def test_expire_skips_future_wait_tasks(tmp_path: Path, monkeypatch) -> None:
    """A task with wait: in the future is intentionally hidden, not stale."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    future = (date.today() + timedelta(days=30)).isoformat()
    _write(tasks_dir, "wait-until-later", "todo", _iso(200), extra=f"wait: {future}")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "todo"


def test_expire_reaps_tasks_with_past_wait(tmp_path: Path, monkeypatch) -> None:
    """A wait: that passed more than a window ago doesn't shield a stale task."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    past = (date.today() - timedelta(days=100)).isoformat()
    _write(tasks_dir, "wait-past", "backlog", _iso(200), extra=f"wait: {past}")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"


def test_expire_handles_timezone_aware_created_timestamps(tmp_path: Path, monkeypatch) -> None:
    """Timezone-aware `created` timestamps should expire cleanly, not crash comparisons."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    created = (datetime.now(timezone(timedelta(hours=2))) - timedelta(days=200)).isoformat()
    _write(tasks_dir, "old-aware", "backlog", created)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire"])

    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"


# ---------- Revival ------------------------------------------------------------


def test_expired_task_can_be_revived_without_force(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    # Expire
    result = CliRunner().invoke(cli, ["expire"])
    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"

    # Revive to backlog — should just work, no --force
    result = CliRunner().invoke(cli, ["edit", "old", "--set", "state", "backlog"])
    assert result.exit_code == 0, result.output
    assert "illegal" not in result.output.lower()
    assert "refusing" not in result.output.lower()

    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "backlog"


def test_expired_task_can_be_revived_to_todo(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old-todo", "todo", _iso(100))

    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(cli, ["expire"])

    result = CliRunner().invoke(cli, ["edit", "old-todo", "--set", "state", "todo"])
    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "todo"


# ---------- Idempotence --------------------------------------------------------


def test_expire_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    """Second run finds nothing new to expire (already-expired tasks stay put)."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    first = CliRunner().invoke(cli, ["expire", "--json"])
    assert first.exit_code == 0
    first_payload = json.loads(first.stdout)
    assert first_payload["count"] == 1

    second = CliRunner().invoke(cli, ["expire", "--json"])
    assert second.exit_code == 0
    second_payload = json.loads(second.stdout)
    assert second_payload["count"] == 0


# ---------- --json contract ----------------------------------------------------


def test_expire_json_output(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old-a", "backlog", _iso(100))
    _write(tasks_dir, "old-b", "todo", _iso(200))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--json"])
    assert result.exit_code == 0, result.output

    payload = json.loads(result.stdout)
    assert payload["count"] == 2
    assert payload["days_threshold"] == 90
    assert set(payload["eligible_states"]) == {"backlog", "todo"}
    assert payload["dry_run"] is False
    ids = {r["id"] for r in payload["expired"]}
    assert ids == {"old-a", "old-b"}
    from_states = {r["from_state"] for r in payload["expired"]}
    assert from_states == {"backlog", "todo"}


def test_expire_json_empty_task_directory_uses_full_schema(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--json"])
    assert result.exit_code == 0, result.output

    payload = json.loads(result.stdout)
    assert payload == {
        "expired": [],
        "count": 0,
        "days_threshold": 90,
        "eligible_states": ["backlog", "todo"],
        "dry_run": False,
    }


def test_expire_json_dry_run(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output

    payload = json.loads(result.stdout)
    assert payload["count"] == 1
    assert payload["dry_run"] is True

    # Not mutated
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "backlog"


# ---------- --days validation --------------------------------------------------


def test_expire_rejects_nonpositive_days(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["expire", "--days", "0"])
    assert result.exit_code != 0
    assert "positive integer" in result.output


# ---------- Selection integration ---------------------------------------------


def test_expired_task_excluded_from_ready(tmp_path: Path, monkeypatch) -> None:
    """`gptodo ready` should not surface expired tasks."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))
    _write(tasks_dir, "fresh", "backlog", _iso(1))

    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(cli, ["expire"])

    result = CliRunner().invoke(cli, ["ready", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    ready_ids = {t["name"] for t in payload["ready_tasks"]}
    assert ready_ids == {"fresh"}
    assert "old" not in ready_ids


def test_expired_task_excluded_from_next(tmp_path: Path, monkeypatch) -> None:
    """`gptodo next` should not pick an expired task."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))
    _write(tasks_dir, "fresh", "backlog", _iso(1))

    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(cli, ["expire"])

    result = CliRunner().invoke(cli, ["next", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["next_task"] is not None
    assert payload["next_task"]["name"] == "fresh"


def test_expired_state_is_valid_state_choice_in_check(tmp_path: Path, monkeypatch) -> None:
    """An expired task should not trigger validation issues in `gptodo check`."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(
        tasks_dir,
        "old",
        "expired",
        _iso(100),
        extra="expired_from: backlog\nexpired_at: 2026-06-01",
    )

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check"])
    # check exits 1 only if there are issues; expired should be a clean state
    assert result.exit_code == 0, result.output
    assert "Invalid state" not in result.output


# ---------- expired_from / expired_at stamping --------------------------------


def test_expire_stamps_expired_from_matching_original_state(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old-someday", "someday", _iso(200))

    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(cli, ["expire", "--state", "someday"])
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"
    assert tasks[0].metadata["expired_from"] == "someday"


def test_expire_stamps_expired_at_as_iso_date(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "old", "backlog", _iso(100))

    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(cli, ["expire"])
    tasks = load_tasks(tasks_dir)
    at = str(tasks[0].metadata["expired_at"])
    # YYYY-MM-DD
    assert len(at) == 10
    datetime.strptime(at, "%Y-%m-%d")  # doesn't raise


# ---------- env var override --------------------------------------------------


def test_expire_env_var_overrides_default_days(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "middle-aged", "backlog", _iso(40))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_EXPIRE_DAYS", "30")
    result = CliRunner().invoke(cli, ["expire"])
    assert result.exit_code == 0, result.output
    tasks = load_tasks(tasks_dir)
    assert tasks[0].metadata["state"] == "expired"


# ---------- Priority guard -----------------------------------------------------


def test_expire_skips_high_priority_tasks(tmp_path: Path, monkeypatch) -> None:
    """High-priority tasks are never reaped regardless of age."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "high-prio", "someday", _iso(200), extra="priority: high")
    _write(tasks_dir, "medium-prio", "someday", _iso(200), extra="priority: medium")
    _write(tasks_dir, "no-prio", "someday", _iso(200))

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--state", "someday"])
    assert result.exit_code == 0, result.output

    by_name = {t.name: t for t in load_tasks(tasks_dir)}
    assert by_name["high-prio"].metadata["state"] == "someday"  # protected
    assert by_name["medium-prio"].metadata["state"] == "expired"
    assert by_name["no-prio"].metadata["state"] == "expired"


def test_expire_high_priority_excluded_from_json_output(tmp_path: Path, monkeypatch) -> None:
    """High-priority tasks must not appear in --json expired list."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    _write(tasks_dir, "high-prio", "backlog", _iso(200), extra="priority: high")
    _write(tasks_dir, "low-prio", "backlog", _iso(200), extra="priority: low")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["expire", "--json"])
    assert result.exit_code == 0, result.output

    payload = json.loads(result.stdout)
    assert payload["count"] == 1
    ids = {r["id"] for r in payload["expired"]}
    assert "low-prio" in ids
    assert "high-prio" not in ids


# ---------- The clock: last touched, not created ------------------------------

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=200)


def _expire_at(monkeypatch, now: datetime, *args: str) -> list[str]:
    """Run `gptodo expire` with the clock frozen at ``now``; return the expired ids."""
    monkeypatch.setattr("gptodo.expiry.utc_now", lambda: now)
    result = CliRunner().invoke(cli, ["expire", "--json", *args])
    assert result.exit_code == 0, result.output
    return sorted(record["id"] for record in json.loads(result.stdout)["expired"])


@pytest.fixture
def tasks_dir(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "tasks"
    path.mkdir()
    monkeypatch.chdir(tmp_path)
    return path


def test_untouched_task_expires_exactly_at_the_boundary(tasks_dir: Path, monkeypatch) -> None:
    _write(tasks_dir, "quiet", "todo", OLD.isoformat())
    due = OLD + timedelta(days=90)

    assert _expire_at(monkeypatch, due - timedelta(seconds=1)) == []
    assert _expire_at(monkeypatch, due) == ["quiet"]


@pytest.mark.parametrize(
    ("before", "extra"),
    [
        ("active", ""),
        ("waiting", "waiting_for: a reply"),
        ("expired", "expired_from: todo\nexpired_at: 2026-08-14"),
        ("someday", ""),
    ],
)
def test_old_task_returned_to_the_queue_gets_a_full_window(
    tasks_dir: Path, monkeypatch, before: str, extra: str
) -> None:
    """Whatever state it came back from, a 200-day-old task starts a new window."""
    _write(tasks_dir, "back", before, OLD.isoformat(), extra=extra)
    result = CliRunner().invoke(
        cli, ["edit", "back", "--set", "state", "todo", "--set", "waiting_for", "none"]
    )
    assert result.exit_code == 0, result.output
    os.utime(tasks_dir / "back.md", (NOW.timestamp(), NOW.timestamp()))

    assert _expire_at(monkeypatch, NOW) == []
    assert _expire_at(monkeypatch, NOW + timedelta(days=89, hours=23)) == []
    assert _expire_at(monkeypatch, NOW + timedelta(days=90)) == ["back"]


@pytest.mark.parametrize(
    ("extra", "command"),
    [
        (
            "gate:\n  kind: time\n  deadline: '2026-06-01T00:00:00+00:00'",
            ["gate", "sweep", "--apply"],
        ),
        (
            "depends: [first]\nwaiting_for: first",
            ["edit", "first", "--set", "state", "done"],
        ),
    ],
    ids=["waiting-release", "unblock"],
)
def test_old_task_released_by_a_command_gets_a_full_window(
    tasks_dir: Path, monkeypatch, extra: str, command: list[str]
) -> None:
    """The commands that release a waiting task touch its file themselves."""
    _write(tasks_dir, "first", "active", OLD.isoformat())
    _write(tasks_dir, "back", "waiting", OLD.isoformat(), extra=extra)
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output
    assert {t.name: t.state for t in load_tasks(tasks_dir)}["back"] == "todo"
    released = datetime.fromtimestamp((tasks_dir / "back.md").stat().st_mtime, timezone.utc)

    assert _expire_at(monkeypatch, released) == []
    assert _expire_at(monkeypatch, released + timedelta(days=89, hours=23)) == []
    assert _expire_at(monkeypatch, released + timedelta(days=91)) == ["back"]


@pytest.mark.parametrize("value", ["2026-11-30", "2026-11-30T09:00:00+02:00"])
def test_passed_wait_restarts_the_window(tasks_dir: Path, monkeypatch, value: str) -> None:
    _write(tasks_dir, "waited", "todo", OLD.isoformat(), extra=f"wait: {value}")

    assert _expire_at(monkeypatch, NOW) == []
    assert _expire_at(monkeypatch, NOW + timedelta(days=100)) == ["waited"]


def test_modified_field_counts_as_a_touch(tasks_dir: Path, monkeypatch) -> None:
    _write(tasks_dir, "edited", "todo", OLD.isoformat(), extra="modified: 2026-11-01")

    assert _expire_at(monkeypatch, NOW) == []


def test_git_commit_counts_as_a_touch(tasks_dir: Path, monkeypatch) -> None:
    """A recent commit protects a task whose mtime was reset to an old date."""
    _write(tasks_dir, "committed", "todo", OLD.isoformat())
    _write(tasks_dir, "quiet", "todo", OLD.isoformat())

    def commit(name: str, when: datetime) -> None:
        stamp = when.isoformat()
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        git += ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "add", f"{name}.md"], cwd=tasks_dir, check=True)
        subprocess.run([*git, "commit", "-qm", name], cwd=tasks_dir, check=True, env=env)

    subprocess.run(["git", "init", "-q"], cwd=tasks_dir.parent, check=True)
    commit("quiet", OLD)
    commit("committed", NOW - timedelta(days=5))

    assert _expire_at(monkeypatch, NOW, "--dry-run") == ["quiet"]


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago"])
@pytest.mark.parametrize("suffix", ["", "+00:00", "Z"])
def test_boundary_does_not_move_with_the_local_timezone(
    tasks_dir: Path, monkeypatch, zone: str, suffix: str
) -> None:
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        _write(
            tasks_dir,
            "quiet",
            "todo",
            f"2026-05-15T12:00:00{suffix}",
            touched=datetime(2026, 1, 1),
        )
        due = datetime(2026, 5, 15, 12, tzinfo=timezone.utc) + timedelta(days=90)
        assert _expire_at(monkeypatch, due - timedelta(minutes=1)) == []
        assert _expire_at(monkeypatch, due) == ["quiet"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_edit_between_selection_and_write_protects_the_task(tasks_dir: Path, monkeypatch) -> None:
    """The write re-checks the clock on the file as it is under the lock."""
    from gptodo import lifecycle

    _write(tasks_dir, "raced", "todo", OLD.isoformat())
    mutate = lifecycle.mutate_task

    def touch_then_mutate(path: Path, *args, **kwargs):
        os.utime(path, (NOW.timestamp(), NOW.timestamp()))
        return mutate(path, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "mutate_task", touch_then_mutate)

    assert _expire_at(monkeypatch, NOW) == []
    assert load_tasks(tasks_dir)[0].state == "todo"


def _before_write(monkeypatch, name: str, act: Callable[[], None]) -> None:
    """Run ``act`` once, right before the run writes the task ``name``."""
    from gptodo import lifecycle

    mutate = lifecycle.mutate_task
    pending = [act]

    def act_then_mutate(path: Path, *args, **kwargs):
        if path.stem == name and pending:
            pending.pop()()
        return mutate(path, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "mutate_task", act_then_mutate)


@pytest.mark.parametrize("edited", ["a", "b", "c"])
def test_an_edit_during_the_run_keeps_the_whole_circle(
    tasks_dir: Path, monkeypatch, edited: str
) -> None:
    """Also the tasks of the circle that were already written when the edit came."""
    created = OLD.isoformat()
    _write(tasks_dir, "a", "backlog", created, extra="depends: [b]")
    _write(tasks_dir, "b", "todo", created, extra="depends: [c]")
    _write(tasks_dir, "c", "backlog", created, extra="depends: [a]")
    _write(tasks_dir, "other", "backlog", created)
    now = NOW.timestamp()
    _before_write(monkeypatch, edited, lambda: os.utime(tasks_dir / f"{edited}.md", (now, now)))

    assert _expire_at(monkeypatch, NOW) == ["other"]
    tasks = {task.name: task for task in load_tasks(tasks_dir)}
    assert {name: task.state for name, task in tasks.items()} == {
        "a": "backlog",
        "b": "todo",
        "c": "backlog",
        "other": "expired",
    }
    assert not {"expired_from", "expired_at"} & tasks["b"].metadata.keys()


def test_a_dependency_added_during_the_run_keeps_the_task(tasks_dir: Path, monkeypatch) -> None:
    _write(tasks_dir, "base", "backlog", OLD.isoformat())
    _before_write(
        monkeypatch,
        "base",
        lambda: _write(tasks_dir, "new", "todo", NOW.isoformat(), extra="depends: [base]"),
    )

    assert _expire_at(monkeypatch, NOW) == []
    assert {task.name: task.state for task in load_tasks(tasks_dir)}["base"] == "backlog"


def test_a_restored_task_brings_back_what_it_depends_on_now(tasks_dir: Path, monkeypatch) -> None:
    """``mid`` starts to depend on ``base`` during the run, then ``new`` on ``mid``."""
    created = OLD.isoformat()
    _write(tasks_dir, "base", "backlog", created)
    _write(tasks_dir, "mid", "backlog", created)

    def add_dependencies() -> None:
        _write(tasks_dir, "mid", "backlog", created, extra="depends: [base]")
        _write(tasks_dir, "new", "todo", NOW.isoformat(), extra="depends: [mid]")

    _before_write(monkeypatch, "base", add_dependencies)

    assert _expire_at(monkeypatch, NOW) == []
    assert {t.name: t.state for t in load_tasks(tasks_dir)} == {
        "base": "backlog",
        "mid": "backlog",
        "new": "todo",
    }


def test_kept_tasks(tasks_dir: Path, monkeypatch) -> None:
    created = OLD.isoformat()
    _write(tasks_dir, "urgent", "todo", created, extra="priority: urgent")
    _write(tasks_dir, "valued", "todo", created, extra="value:\n  kind: revenue")
    _write(tasks_dir, "needed", "todo", created)
    _write(tasks_dir, "dependent", "waiting", created, extra="depends: [needed]")
    _write(tasks_dir, "was-needed", "todo", created)
    _write(tasks_dir, "finished", "done", created, extra="depends: [was-needed]")
    _write(tasks_dir, "internal", "todo", created, extra="value:\n  kind: internal")

    assert _expire_at(monkeypatch, NOW) == ["internal", "was-needed"]


def test_dependency_chain_expires_from_the_top(tasks_dir: Path, monkeypatch) -> None:
    """A prerequisite is kept while its dependent is open, even a quiet one."""
    created = OLD.isoformat()
    _write(tasks_dir, "goal", "backlog", created, extra="depends: [step]")
    _write(tasks_dir, "step", "backlog", created, extra="depends: [base]")
    _write(tasks_dir, "base", "backlog", created)

    assert [_expire_at(monkeypatch, NOW) for _ in range(4)] == [["goal"], ["step"], ["base"], []]


@pytest.mark.parametrize("state", ["someday", "draft"])
def test_a_parked_task_keeps_its_prerequisite(tasks_dir: Path, monkeypatch, state: str) -> None:
    _write(tasks_dir, "maybe", state, OLD.isoformat(), extra="depends: [base]")
    _write(tasks_dir, "base", "backlog", OLD.isoformat())

    assert _expire_at(monkeypatch, NOW) == []


@pytest.mark.parametrize(
    "extra_task, expired",
    [
        (None, ["a", "b", "c"]),
        # Only the task that needs the circle goes in this run, as in a chain.
        (("top", "backlog", "depends: [a]"), ["top"]),
        # A live task that needs one of them keeps all three.
        (("live", "active", "depends: [b]"), []),
        (("finished", "done", "depends: [b]"), ["a", "b", "c"]),
    ],
)
def test_a_circle_of_dependencies_expires_as_a_whole(
    tasks_dir: Path, monkeypatch, extra_task: tuple[str, str, str] | None, expired: list[str]
) -> None:
    created = OLD.isoformat()
    _write(tasks_dir, "a", "backlog", created, extra="depends: [b]")
    _write(tasks_dir, "b", "todo", created, extra="requires: [c]")
    _write(tasks_dir, "c", "backlog", created, extra="depends: [a, base]")
    _write(tasks_dir, "base", "backlog", created)
    if extra_task:
        name, state, extra = extra_task
        _write(tasks_dir, name, state, created, extra=extra)

    assert _expire_at(monkeypatch, NOW) == expired


@pytest.mark.parametrize(
    "state, extra", [("active", ""), ("someday", ""), ("backlog", "priority: high\n")]
)
def test_one_kept_task_keeps_the_whole_circle(
    tasks_dir: Path, monkeypatch, state: str, extra: str
) -> None:
    _write(tasks_dir, "a", "backlog", OLD.isoformat(), extra="depends: [b]")
    _write(tasks_dir, "b", "backlog", OLD.isoformat(), extra="depends: [c]")
    _write(tasks_dir, "c", state, OLD.isoformat(), extra=f"{extra}depends: [a]")

    assert _expire_at(monkeypatch, NOW) == []


def test_a_task_that_depends_on_itself_expires(tasks_dir: Path, monkeypatch) -> None:
    _write(tasks_dir, "loop", "backlog", OLD.isoformat(), extra="depends: [loop]")

    assert _expire_at(monkeypatch, NOW) == ["loop"]


def test_looking_for_expired_tasks_does_not_touch_files(tasks_dir: Path, monkeypatch) -> None:
    _write(tasks_dir, "quiet", "todo", OLD.isoformat())
    _write(tasks_dir, "fresh", "todo", NOW.isoformat())

    def snapshot() -> dict[str, tuple[bytes, int]]:
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tasks_dir.glob("*.md")}

    before = snapshot()
    assert _expire_at(monkeypatch, NOW, "--dry-run") == ["quiet"]
    assert snapshot() == before

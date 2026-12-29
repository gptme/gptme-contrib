"""Tests for `gptodo status --compact` mode.

Compact mode should show backlog, todo, active, and ready_for_review tasks.
It must NOT hide todo/ready_for_review tasks (regression from the original
["backlog", "active"]-only filter).
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import _note_compact_default, cli
from gptodo.utils import format_time_ago


def write_task(tasks_dir: Path, name: str, **metadata: object) -> None:
    lines = ["---"]
    for key, value in metadata.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {item}")
        else:
            lines.append(f"{key}: {value}")
    lines.extend(["---", f"# {name}"])
    (tasks_dir / f"{name}.md").write_text("\n".join(lines))


def _run_status_compact(tmp_path: Path, monkeypatch) -> str:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["status", "--compact"])
    assert result.exit_code == 0, result.output
    return result.output


def test_status_compact_includes_todo_tasks(tmp_path: Path, monkeypatch) -> None:
    """Compact mode must show todo tasks, not just backlog/active."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "backlog-task", state="backlog", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "todo-task", state="todo", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")

    output = _run_status_compact(tmp_path, monkeypatch)

    assert "backlog-task" in output
    assert "todo-task" in output, "compact mode must show todo tasks"
    assert "active-task" in output


def test_status_compact_includes_ready_for_review_tasks(tmp_path: Path, monkeypatch) -> None:
    """Compact mode must show ready_for_review tasks."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "rfr-task", state="ready_for_review", created="2026-01-01T00:00:00")

    output = _run_status_compact(tmp_path, monkeypatch)

    assert "active-task" in output
    assert "rfr-task" in output, "compact mode must show ready_for_review tasks"


def test_status_compact_excludes_hidden_states(tmp_path: Path, monkeypatch) -> None:
    """Compact mode must not show waiting, done, cancelled, someday, or draft tasks."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "waiting-task", state="waiting", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "done-task", state="done", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "cancelled-task", state="cancelled", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "someday-task", state="someday", created="2026-01-01T00:00:00")
    write_task(tasks_dir, "draft-task", state="draft", created="2026-01-01T00:00:00")

    output = _run_status_compact(tmp_path, monkeypatch)

    assert "active-task" in output
    assert "waiting-task" not in output
    assert "done-task" not in output
    assert "cancelled-task" not in output
    assert "someday-task" not in output
    assert "draft-task" not in output


def test_status_no_double_blank_under_header(tmp_path: Path, monkeypatch) -> None:
    """The 'Tasks Status' header must not be followed by two blank lines."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["status", "--compact"])
    assert result.exit_code == 0, result.output
    # A double blank line renders as three consecutive newlines.
    assert "\n\n\n" not in result.output, "double blank line under header"


def test_status_summary_flag_shows_summary_once_and_no_listing(tmp_path: Path, monkeypatch) -> None:
    """--summary shows exactly one summary and omits the task listing (no duplicate)."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["status", "--summary"])
    assert result.exit_code == 0, result.output
    assert result.output.count("Summary:") == 1, "summary must not be duplicated"
    assert "active-task" not in result.output, "--summary must not print the task listing"


def test_status_default_and_compact_have_single_summary(tmp_path: Path, monkeypatch) -> None:
    """Every mode prints the summary exactly once, never twice."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    write_task(tasks_dir, "active-task", state="active", created="2026-01-01T00:00:00")
    monkeypatch.chdir(tmp_path)
    for args in (["status"], ["status", "--compact"], ["status", "--compact", "--summary"]):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert result.output.count("Summary:") == 1, f"{args}: summary count"


def test_format_time_ago_date_only_uses_day_resolution() -> None:
    """Date-only (midnight) timestamps report day resolution, not fake hours."""
    now = datetime.now()
    today_midnight = datetime(now.year, now.month, now.day)
    assert format_time_ago(today_midnight) == "today"
    assert format_time_ago(today_midnight - timedelta(days=1)) == "yesterday"
    assert format_time_ago(today_midnight - timedelta(days=3)) == "3d ago"


def test_format_time_ago_future_date_only_reports_future() -> None:
    """Future date-only timestamps must not be mislabeled as today."""
    now = datetime.now()
    tomorrow_midnight = datetime(now.year, now.month, now.day) + timedelta(days=1)
    assert format_time_ago(tomorrow_midnight) == "future"


def test_format_time_ago_with_time_component_keeps_precision() -> None:
    """Timestamps that carry a time-of-day keep hour/minute precision."""
    dt = datetime.now() - timedelta(hours=3, minutes=1, seconds=7)
    assert format_time_ago(dt) == "3h ago"


def _mixed_tasks(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    for state in ("active", "waiting", "someday", "done"):
        write_task(tasks_dir, f"{state}-task", state=state, created="2026-01-01T00:00:00")


def _status(tmp_path: Path, monkeypatch, *args: str):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["status", *args])
    assert result.exit_code == 0, result.output
    return result


def test_status_default_lists_open_work_and_says_what_it_left_out(
    tmp_path: Path, monkeypatch
) -> None:
    _mixed_tasks(tmp_path)
    result = _status(tmp_path, monkeypatch)

    assert "active-task" in result.output
    for state in ("waiting", "someday", "done"):
        assert f"{state}-task" not in result.output
    assert "3 more task(s) not listed; use --full" in result.output


def test_status_note_goes_to_stderr(capsys) -> None:
    _note_compact_default({"active": [object()], "done": [object()]})  # type: ignore[list-item]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("1 more task(s) not listed")


@pytest.mark.parametrize("all_types", [False, True])
@pytest.mark.parametrize(
    "filters, hidden",
    [
        ([], 3),
        (["--pool", "frontier"], 2),
        (["--exclude-pool", "general"], 2),
        (["--pool", "general"], 1),
        (["--exclude-pool", "frontier"], 1),
        (["--pool", "missing"], 0),
        (["--pool", "frontier", "--exclude-pool", "frontier"], 0),
    ],
)
def test_status_note_matches_full_view_after_pool_filters(
    tmp_path: Path, monkeypatch, all_types: bool, filters: list[str], hidden: int
) -> None:
    _mixed_tasks(tmp_path)
    for state in ("waiting", "someday"):
        write_task(
            tmp_path / "tasks",
            f"{state}-task",
            state=state,
            pool="frontier",
            created="2026-01-01T00:00:00",
        )
    tweets = tmp_path / "tweets"
    tweets.mkdir()
    write_task(tweets, "queued-tweet", state="queued", created="2026-01-01T00:00:00")
    args = [*(["--all"] if all_types else []), *filters]
    default = _status(tmp_path, monkeypatch, *args).output
    full = _status(tmp_path, monkeypatch, "--full", *args).output
    newly_listed = sum(
        f"{state}-task" in full and f"{state}-task" not in default
        for state in ("active", "waiting", "someday", "done")
    )
    assert newly_listed == hidden
    if hidden:
        assert f"{hidden} more task(s) not listed; use --full" in default
    else:
        assert "not listed" not in default
    assert "not listed" not in full
    if all_types and not filters:
        assert "queued-tweet" in default
        assert "queued-tweet" in full


@pytest.mark.parametrize(
    "args", [[], ["--all"], ["--issues"], ["--full"], ["--compact"], ["--summary"], ["--json"]]
)
def test_status_process_keeps_note_off_stdout(tmp_path: Path, monkeypatch, args: list[str]) -> None:
    """Use actual process streams, independent of Click's mixed Result.output."""
    _mixed_tasks(tmp_path)
    foreign = tmp_path / "foreign" / "tasks"
    foreign.mkdir(parents=True)
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(foreign))
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"external={foreign}")
    monkeypatch.setenv("TASKS_REPO_ROOT", str(foreign.parent))
    env = os.environ.copy()
    for key in ("GPTODO_TASKS_DIR", "GPTODO_TASKS_PATH", "TASKS_REPO_ROOT"):
        env.pop(key, None)
    source = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (source, env.get("PYTHONPATH"))))
    result = subprocess.run(
        [sys.executable, "-m", "gptodo", "status", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "not listed" not in result.stdout
    if args in ([], ["--all"], ["--issues"]):
        assert result.stderr == "3 more task(s) not listed; use --full for all task states.\n"
        assert "active-task" in result.stdout
        assert "waiting-task" not in result.stdout
    else:
        assert result.stderr == ""
    if args == ["--json"]:
        assert len(json.loads(result.stdout)["tasks"]) == 4


@pytest.mark.parametrize("args", [[], ["--compact"], ["--full"]])
def test_status_retains_backlog_preview(tmp_path: Path, monkeypatch, args: list[str]) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for i in range(6):
        write_task(tasks, f"backlog-{i}", state="backlog", created="2026-01-01T00:00:00")
    result = _status(tmp_path, monkeypatch, *args)
    assert sum(f"backlog-{i}" in result.output for i in range(6)) == 5
    assert "... and 1 more" in result.output
    listing = CliRunner().invoke(cli, ["list", "--limit", "0"])
    assert listing.exit_code == 0, listing.output
    assert all(f"backlog-{i}" in listing.output for i in range(6))


def test_status_full_lists_every_task_without_a_note(tmp_path: Path, monkeypatch) -> None:
    _mixed_tasks(tmp_path)
    result = _status(tmp_path, monkeypatch, "--full")

    for state in ("active", "waiting", "someday", "done"):
        assert f"{state}-task" in result.output
    assert "not listed" not in result.output


def test_status_note_only_when_the_default_hid_something(tmp_path: Path, monkeypatch) -> None:
    _mixed_tasks(tmp_path)
    assert _status(tmp_path, monkeypatch, "--compact").output.count("not listed") == 0
    assert _status(tmp_path, monkeypatch, "--summary").output.count("not listed") == 0
    for state in ("waiting", "someday", "done"):
        (tmp_path / "tasks" / f"{state}-task.md").unlink()
    assert _status(tmp_path, monkeypatch).output.count("not listed") == 0


def test_status_default_keeps_other_types_complete(tmp_path: Path, monkeypatch) -> None:
    """Compact states are task states: a compact tweet list would be empty."""
    tweets = tmp_path / "tweets"
    tweets.mkdir()
    write_task(tweets, "queued-tweet", state="queued", created="2026-01-01T00:00:00")
    (tmp_path / "tasks").mkdir()

    assert "queued-tweet" in _status(tmp_path, monkeypatch, "--type", "tweets").output
    assert "queued-tweet" in _status(tmp_path, monkeypatch, "--all").output

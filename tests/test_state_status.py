"""Regression tests for scripts/state-status.py."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console

SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "state-status.py"

spec = importlib.util.spec_from_file_location("state_status", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["state_status"] = mod
spec.loader.exec_module(mod)

find_repo_root = mod.find_repo_root
format_time_ago = mod.format_time_ago
print_status_section = mod.print_status_section
FileStatus = mod.FileStatus
StateChecker = mod.StateChecker
CONFIGS = mod.CONFIGS


def test_find_repo_root_raises_outside_git_repo(tmp_path: Path) -> None:
    """find_repo_root must not silently treat an arbitrary directory as a repo root."""
    with pytest.raises(RuntimeError, match="No git repository found above"):
        find_repo_root(tmp_path)


def test_format_time_ago_accepts_aware_and_naive_datetimes() -> None:
    """format_time_ago must handle both timezone-aware and naive datetimes."""
    aware_utc = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert format_time_ago(aware_utc) == "5m ago"

    plus_two = timezone(timedelta(hours=2))
    aware_offset = datetime.now(plus_two) - timedelta(hours=3)
    assert format_time_ago(aware_offset) == "3h ago"

    naive_local = datetime.now() - timedelta(minutes=10)
    assert format_time_ago(naive_local) == "10m ago"


def test_state_checker_and_print_status_section_handle_mixed_timestamps(
    tmp_path: Path,
) -> None:
    """Files with aware ISO frontmatter and fallback timestamps sort and print cleanly."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    aware_task = tasks_dir / "aware-task.md"
    aware_task.write_text(
        "---\n"
        "state: active\n"
        "created: 2026-01-01T10:00:00+00:00\n"
        "modified: 2026-01-02T12:00:00+00:00\n"
        "---\n"
        "# Aware task\n",
        encoding="utf-8",
    )

    fallback_task = tasks_dir / "fallback-task.md"
    fallback_task.write_text(
        "---\nstate: active\n---\n# Fallback task without timestamps\n",
        encoding="utf-8",
    )

    checker = StateChecker(tmp_path, CONFIGS["tasks"])
    results = checker.check_all()
    active_items = results["active"]
    assert len(active_items) == 2
    assert all(item.created.tzinfo is not None for item in active_items)
    assert all(item.modified.tzinfo is not None for item in active_items)

    buf = StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None)
    print_status_section(console, "In active", active_items)
    output = buf.getvalue()
    assert "aware-task" in output
    assert "fallback-task" in output


def test_print_status_section_sorts_mixed_naive_and_aware_items(tmp_path: Path) -> None:
    """print_status_section must not crash when given mixed naive and aware FileStatus."""
    items = [
        FileStatus(
            path=tmp_path / "aware.md",
            state="active",
            issues=[],
            created=datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
            modified=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        ),
        FileStatus(
            path=tmp_path / "naive.md",
            state="active",
            issues=[],
            created=datetime(2026, 1, 1, 9, 0),
            modified=datetime(2026, 1, 3, 10, 0),
        ),
    ]
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None)
    print_status_section(console, "In active", items)
    output = buf.getvalue()
    assert output.index("naive") < output.index("aware")

"""Tests for ``gptodo stale``: the last-change clock and the state filter."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import STALE_OPEN_STATES, cli

NOW = datetime.now(timezone.utc)


def _git(repo: Path, *args: str, when: datetime | None = None) -> None:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    if when is not None:
        env |= {"GIT_AUTHOR_DATE": when.isoformat(), "GIT_COMMITTER_DATE": when.isoformat()}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def tasks_dir(tmp_path: Path) -> Path:
    path = tmp_path / "tasks"
    path.mkdir()
    return path


def _task(tasks_dir: Path, name: str, mtime_days: int, state: str = "active", extra: str = ""):
    path = tasks_dir / f"{name}.md"
    path.write_text(f"---\nstate: {state}\ncreated: 2020-01-01T00:00:00\n{extra}---\n# {name}\n")
    stamp = (NOW - timedelta(days=mtime_days)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _stale(tasks_dir: Path, *args: str) -> dict[str, int]:
    result = CliRunner().invoke(cli, ["--tasks-dir", str(tasks_dir), "stale", "--json", *args])
    assert result.exit_code == 0, result.output
    return {t["name"]: t["days_since_modified"] for t in json.loads(result.stdout)["stale_tasks"]}


def test_last_change_clock_in_git(tasks_dir: Path) -> None:
    recent = (NOW - timedelta(days=5)).isoformat()
    _task(tasks_dir, "old", 90)
    _task(tasks_dir, "touched", 5)  # a checkout or restore sets a new mtime
    _task(tasks_dir, "modified-field", 90, extra=f"modified: {recent}\n")
    _task(tasks_dir, "edited", 90)
    _task(tasks_dir, "recent-commit", 90)
    repo = tasks_dir.parent
    _git(repo, "init", "-q")
    committed = ["old", "touched", "modified-field", "edited"]
    _git(repo, "add", *(f"tasks/{name}.md" for name in committed))
    _git(repo, "commit", "-qm", "old", when=NOW - timedelta(days=60))
    _git(repo, "add", "tasks/recent-commit.md")
    _git(repo, "commit", "-qm", "recent", when=NOW - timedelta(days=5))
    _task(tasks_dir, "edited", 5, extra="priority: high\n")
    _task(tasks_dir, "untracked-new", 5)
    _task(tasks_dir, "untracked-old", 90)

    assert _stale(tasks_dir) == {"old": 60, "touched": 60, "untracked-old": 90}


@pytest.mark.parametrize("staged", [False, True])
def test_recreated_archived_name_keeps_its_fresh_mtime(tasks_dir: Path, staged: bool) -> None:
    repo = tasks_dir.parent
    _git(repo, "init", "-q")
    _task(tasks_dir, "reused", 90)
    _task(tasks_dir, "old", 90)
    _git(repo, "add", "tasks/reused.md", "tasks/old.md")
    _git(repo, "commit", "-qm", "original tasks", when=NOW - timedelta(days=90))
    (tasks_dir / "archive").mkdir()
    _git(repo, "mv", "tasks/reused.md", "tasks/archive/reused.md")
    _git(repo, "commit", "-qm", "archive task", when=NOW - timedelta(days=60))

    # The archived name is reused for a new task, before or after git add.
    _task(tasks_dir, "reused", 0)
    if staged:
        _git(repo, "add", "tasks/reused.md")
    assert _stale(tasks_dir) == {"old": 90}


def test_repository_without_commits_uses_mtime(tasks_dir: Path) -> None:
    _git(tasks_dir.parent, "init", "-q")
    _task(tasks_dir, "old", 90)
    _task(tasks_dir, "new", 5)
    assert _stale(tasks_dir) == {"old": 90}


def test_works_outside_git(tasks_dir: Path) -> None:
    _task(tasks_dir, "old", 90)
    _task(tasks_dir, "new", 5)
    assert _stale(tasks_dir) == {"old": 90}


def test_open_covers_every_unfinished_state_and_nothing_else(tasks_dir: Path) -> None:
    for state in (*STALE_OPEN_STATES, "done", "cancelled"):
        _task(tasks_dir, f"t-{state}", 90, state=state)
    assert set(_stale(tasks_dir, "--state", "open")) == {f"t-{s}" for s in STALE_OPEN_STATES}
    assert {"t-done", "t-cancelled"} <= set(_stale(tasks_dir, "--state", "all"))
    assert set(_stale(tasks_dir)) == {"t-active"}
    assert set(_stale(tasks_dir, "--state", "todo")) == {"t-todo"}


def test_reports_without_changing_a_file(tasks_dir: Path) -> None:
    path = _task(tasks_dir, "old", 90, state="waiting")
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert _stale(tasks_dir, "--state", "open") == {"old": 90}
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before

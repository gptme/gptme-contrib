"""Tests for ``gptodo gate watch``."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.frontmatter_compat import frontmatter
from gptodo.gate_watch import Watch, resolve_watch, watch_until


def _write_task(tasks_dir: Path, name: str, **meta: object) -> Path:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    meta.setdefault("state", "waiting")
    meta.setdefault("created", "2026-11-29")
    path = tasks_dir / f"{name}.md"
    path.write_text(frontmatter.dumps(frontmatter.Post(f"# {name}\n", **meta)))
    return path


def _run(tasks_dir: Path, *args: str):
    return CliRunner().invoke(
        cli, ["gate", "watch", *args], env={"GPTODO_TASKS_DIR": str(tasks_dir)}
    )


def test_past_time_gate_resolves(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", gate={"kind": "time", "deadline": "2026-01-01T00:00:00Z"})
    result = _run(tasks, "t", "--once", "--timeout", "30")
    assert result.exit_code == 0, result.output
    assert "RESOLVED" in result.output


def test_task_gate_resolves_when_dependency_done(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "dep", state="done")
    _write_task(tasks, "t", gate={"kind": "task", "ref": "dep"}, depends=["dep"])
    result = _run(tasks, "t", "--once", "--timeout", "30")
    assert result.exit_code == 0, result.output


def test_task_gate_waits_on_requires_not_just_depends(tmp_path: Path) -> None:
    """``requires`` is the canonical field; ``depends`` may be absent entirely."""
    tasks = tmp_path / "tasks"
    _write_task(tasks, "a", state="done")
    _write_task(tasks, "b", state="todo")
    path = _write_task(tasks, "t", gate={"kind": "task", "ref": "a"}, requires=["a", "b"])
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source.startswith("gate:task")
    resolved, detail = watch.check()
    assert resolved is False and "b=todo" in detail


def test_task_gate_with_missing_dep_file_stays_waiting(tmp_path: Path) -> None:
    """A dependency with no task file reads as still waiting, not "uncheckable"."""
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", gate={"kind": "task", "ref": "a"}, requires=["a"])
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source.startswith("gate:task")
    resolved, detail = watch.check()
    assert resolved is False and "a=missing" in detail


def test_event_gate_runs_authored_probe(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", gate={"kind": "event"}, probe="true")
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.check()[0] is True


def test_structured_waiting_for_time_resolves(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", waiting_for={"type": "time", "ref": "2026-01-01T00:00:00"})
    result = _run(tasks, "t", "--once", "--timeout", "30")
    assert result.exit_code == 0, result.output


def test_unreachable_api_stays_waiting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gh = fake_bin / "gh"
    gh.write_text("#!/bin/sh\necho 'error connecting to api.github.com' >&2\nexit 1\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", gate={"kind": "pr", "ref": "gptme/gptme#1"})
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source.startswith("gate:pr")
    resolved, detail = watch.check()
    assert resolved is False and "still waiting" in detail


def test_timeout_exits_124() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    rc = watch_until(
        Watch(source="test", check=lambda: (False, "nope")),
        timeout=150,
        interval=60,
        once=True,
        emit=lambda _: None,
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert rc == 124
    assert sleeps == [60, 60, 30]  # one probe per interval, last sleep clipped


def test_without_once_emits_state_changes_only() -> None:
    results = iter([(False, "a"), (False, "a"), (True, "b"), (True, "b"), (True, "b")])
    lines: list[str] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    rc = watch_until(
        Watch(source="test", check=lambda: next(results)),
        timeout=200,
        interval=60,
        once=False,
        emit=lines.append,
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert rc == 0
    assert lines == ["waiting: a", "RESOLVED: b"]


def test_no_checkable_condition_exits_2(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", waiting_for="someone to reply")
    result = _run(tasks, "t", "--once")
    assert result.exit_code == 2
    assert "no checkable wait condition" in result.output


def test_missing_task_exits_2(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    result = _run(tasks, "nope", "--once")
    assert result.exit_code == 2


def test_authored_probe_runs_from_workspace_root(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "dep", state="done")
    path = _write_task(
        tasks, "t", gate={"kind": "event"}, probe='grep -q "^state: done" tasks/dep.md'
    )
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.check()[0] is True

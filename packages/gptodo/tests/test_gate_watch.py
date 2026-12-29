"""Tests for ``gptodo gate watch``."""

from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta, timezone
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


def _yesterday() -> str:
    """A timestamp that is always in the past, whatever the host clock says."""
    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def _run(tasks_dir: Path, *args: str):
    return CliRunner().invoke(
        cli, ["gate", "watch", *args], env={"GPTODO_TASKS_DIR": str(tasks_dir)}
    )


def test_past_time_gate_resolves(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", gate={"kind": "time", "deadline": _yesterday()})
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


def test_task_gate_resolves_a_url_dependency_from_issue_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A URL in ``requires`` resolves on the issue state, not as ``tasks/42.md``."""
    tasks = tmp_path / "tasks"
    _write_task(tasks, "a", state="done")
    url = "https://github.com/owner/repo/issues/42"
    path = _write_task(tasks, "t", gate={"kind": "task", "ref": "a"}, requires=["a", url])

    monkeypatch.setattr("gptodo.gate_watch.fetch_url_state", lambda _url: {"state": "OPEN"})
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source.startswith("gate:task")
    resolved, detail = watch.check()
    assert resolved is False and "issues/42=OPEN" in detail

    monkeypatch.setattr("gptodo.gate_watch.fetch_url_state", lambda _url: {"state": "CLOSED"})
    resolved, detail = watch.check()
    assert resolved is True and "issues/42" in detail

    # A merged PR reports MERGED, which is resolved too.
    monkeypatch.setattr("gptodo.gate_watch.fetch_url_state", lambda _url: {"state": "MERGED"})
    resolved, detail = watch.check()
    assert resolved is True and "issues/42" in detail


def test_task_gate_with_no_effective_dependency_is_uncheckable(tmp_path: Path) -> None:
    """A task gate whose ref names no task file and declares no deps exits 2."""
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", gate={"kind": "task", "ref": "gone"}, requires=[])
    assert resolve_watch(path, tasks) is None


def test_url_dependency_unreachable_stays_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = tmp_path / "tasks"
    url = "https://github.com/owner/repo/issues/42"
    path = _write_task(tasks, "t", gate={"kind": "task", "ref": url}, requires=[url])
    monkeypatch.setattr("gptodo.gate_watch.fetch_url_state", lambda _url: None)
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source.startswith("gate:task")
    resolved, detail = watch.check()
    assert resolved is False and "unknown" in detail


def test_event_gate_runs_authored_probe(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", gate={"kind": "event"}, probe="true")
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.check()[0] is True


def test_structured_waiting_for_time_resolves(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", waiting_for={"type": "time", "ref": _yesterday()})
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
        follow=False,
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
        follow=True,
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


def test_structured_waiting_for_missing_task_stays_waiting(tmp_path: Path) -> None:
    """An explicit ``{type: task}`` ref with no file is checkable and waits."""
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", waiting_for={"type": "task", "ref": "not-yet"})
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.source == "waiting_for"
    resolved, detail = watch.check()
    assert resolved is False and "not-yet=missing" in detail


def test_non_finite_duration_is_a_usage_error(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", waiting_for="someone to reply")
    for bad in ("inf", "nan"):
        result = _run(tasks, "t", "--once", "--timeout", bad)
        assert result.exit_code == 2, (bad, result.output)
        assert "positive finite number" in result.output


def test_task_id_path_components_are_stripped(tmp_path: Path) -> None:
    """A ``..``-laden task id must not read a file outside the tasks tree."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text(
        frontmatter.dumps(
            frontmatter.Post(
                "# outside", state="waiting", gate={"kind": "time", "deadline": _yesterday()}
            )
        )
    )
    result = _run(tasks, "../outside", "--once")
    assert result.exit_code == 2


def test_default_exits_0_on_first_resolution() -> None:
    """A background watch must wake the session, not poll to the deadline."""
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    rc = watch_until(
        Watch(source="test", check=lambda: (True, "done")),
        timeout=7200,
        interval=60,
        emit=lambda _: None,
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert rc == 0
    assert sleeps == []  # exited immediately


def test_follow_exits_0_when_the_probe_flaps_after_resolving() -> None:
    """A gh outage after the gate fired must not be reported as a timeout."""
    results = iter([(False, "a"), (True, "b"), (False, "a")])
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    rc = watch_until(
        Watch(source="test", check=lambda: next(results, (False, "a"))),
        timeout=200,
        interval=60,
        follow=True,
        emit=lambda _: None,
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert rc == 0


def test_task_id_accepts_an_md_suffix(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "t", gate={"kind": "time", "deadline": _yesterday()})
    result = _run(tasks, "t.md", "--once")
    assert result.exit_code == 0, result.output


def test_authored_probe_runs_from_workspace_root(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_task(tasks, "dep", state="done")
    path = _write_task(
        tasks, "t", gate={"kind": "event"}, probe='grep -q "^state: done" tasks/dep.md'
    )
    watch = resolve_watch(path, tasks)
    assert watch is not None and watch.check()[0] is True


@pytest.mark.parametrize("ref", ["time_gate: " + "later " * 100, "待" * 100, "bad\x00ref"])
def test_prose_wait_is_not_required_to_be_a_valid_filename(tmp_path: Path, ref: str) -> None:
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", waiting_for=ref)
    assert resolve_watch(path, tasks) is None


@pytest.mark.parametrize("ref", ["x" * 300, "待" * 100])
def test_explicit_invalid_task_ref_remains_waiting(tmp_path: Path, ref: str) -> None:
    tasks = tmp_path / "tasks"
    path = _write_task(tasks, "t", waiting_for={"type": "task", "ref": ref})
    watch = resolve_watch(path, tasks)
    assert watch is not None
    assert watch.check()[0] is False


def _old_find_task_file(tasks_dir: Path, task_id: str) -> Path | None:
    name = Path(task_id).name.removesuffix(".md")
    direct = tasks_dir / f"{name}.md"
    if direct.is_file():
        return direct
    return next((p for p in sorted(tasks_dir.rglob("*.md")) if p.stem == name), None)


def test_find_task_file_index_matches_the_full_tree_walk(tmp_path: Path) -> None:
    from gptodo.gate_watch import find_task_file

    tasks = tmp_path / "tasks"
    _write_task(tasks, "top")
    _write_task(tasks / "archive", "old")
    _write_task(tasks / "archive", "dup")
    _write_task(tasks / "templates", "dup")
    _write_task(tasks / "archive" / "deep", "deeper")
    (tasks / "notes.txt").write_text("not a task")
    for task_id in ["top", "old", "dup", "deeper", "missing", "top.md", "../x/old", "[o]ld", "*"]:
        assert find_task_file(tasks, task_id) == _old_find_task_file(tasks, task_id), task_id


def test_find_task_file_index_sees_added_and_removed_files(tmp_path: Path) -> None:
    from gptodo.gate_watch import find_task_file

    tasks = tmp_path / "tasks"
    _write_task(tasks, "here")
    _age(tasks)  # an index is only kept for a tree that has been quiet
    assert find_task_file(tasks, "later") is None  # builds the index
    added = _write_task(tasks / "archive", "later")
    _age(tasks)
    assert find_task_file(tasks, "later") == added  # rebuilds, and is kept
    added.unlink()
    assert find_task_file(tasks, "later") is None
    _age(tasks)
    assert find_task_file(tasks, "later") is None  # cached again
    nested = _write_task(tasks / "a" / "b", "later")  # a new sub-directory
    assert find_task_file(tasks, "later") == nested


def _age(tasks: Path) -> None:
    """Backdate every directory so the tree counts as quiet."""
    old = (datetime.now().timestamp() - 600,) * 2
    for root, _dirs, _files in os.walk(tasks):
        os.utime(root, old)


def test_find_task_file_does_not_keep_an_index_built_during_a_change(tmp_path: Path) -> None:
    from gptodo.gate_watch import find_task_file

    tasks = tmp_path / "tasks"
    _write_task(tasks / "archive", "here")  # just written: tree is not quiet
    archive = tasks / "archive"
    before = archive.stat().st_mtime_ns
    assert find_task_file(tasks, "later") is None
    added = _write_task(archive, "later")  # not top level, so only the index can find it
    os.utime(archive, ns=(before, before))  # a change inside the same mtime tick
    assert find_task_file(tasks, "later") == added


def test_find_task_file_skips_an_unreadable_directory_like_rglob(tmp_path: Path) -> None:
    from gptodo.gate_watch import find_task_file

    tasks = tmp_path / "tasks"
    kept = _write_task(tasks / "archive", "dep")
    locked = tasks / "locked"
    locked.mkdir()
    _write_task(tasks, "top")
    _age(tasks)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("directory permissions are not enforced (running as root)")
        assert find_task_file(tasks, "dep") == kept == _old_find_task_file(tasks, "dep")
    finally:
        locked.chmod(0o755)

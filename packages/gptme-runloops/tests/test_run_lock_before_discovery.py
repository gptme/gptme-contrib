"""An overlapping run that loses the run lock must not consume discovery state.

Regression tests for gptme/gptme-contrib#3055: ``BaseRunLoop.run()`` called
``has_work()`` before taking the non-blocking run lock. For project monitoring,
``has_work()`` commits "seen" watermarks, so a run that then lost the lock
dropped every item it had just discovered.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from gptme_runloops.base import BaseRunLoop
from gptme_runloops.project_monitoring import ProjectMonitoringRun
from gptme_runloops.utils.lock import RunLoopLock


@pytest.fixture(autouse=True)
def isolate_lock_history(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    history = tmp_path / "lock-history.log"
    monkeypatch.setattr(RunLoopLock, "HISTORY_FILE", history)
    return history


class _RecordingRun(BaseRunLoop):
    __test__ = False

    def __init__(self, workspace: Path, work: bool) -> None:
        super().__init__(workspace, "test")
        self._work = work
        self.has_work_calls = 0

    def has_work(self) -> bool:
        self.has_work_calls += 1
        self._work_description = "item#1"
        return self._work

    def generate_prompt(self) -> str:
        return "prompt"


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "logs").mkdir(parents=True)
    return ws


def test_lock_busy_run_skips_has_work(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    holder = RunLoopLock(ws / "logs", "test")
    assert holder.acquire(wait=False)
    try:
        run = _RecordingRun(ws, work=True)
        assert run.run() == 1
        assert run.has_work_calls == 0
    finally:
        holder.release()


def test_no_work_run_leaves_no_calendar_entry(
    tmp_path: Path, isolate_lock_history: Path
) -> None:
    ws = _workspace(tmp_path)
    run = _RecordingRun(ws, work=False)
    assert run.run() == 0
    assert run.has_work_calls == 1
    assert run.lock.lock_fd is None
    # A check-only run holds the lock quietly: no ACQUIRED/RELEASED history.
    assert (
        not isolate_lock_history.exists()
        or isolate_lock_history.read_text(encoding="utf-8") == ""
    )
    # ... and releases it, so the next run can take it.
    assert RunLoopLock(ws / "logs", "test").acquire(wait=False)


def test_working_run_records_calendar_entry_with_description(
    tmp_path: Path, isolate_lock_history: Path
) -> None:
    ws = _workspace(tmp_path)
    run = _RecordingRun(ws, work=True)
    with patch.object(run, "execute") as execute:
        execute.return_value = MagicMock(exit_code=0)
        with (
            patch.object(run, "post_run"),
            patch.object(run, "pre_run", return_value=True) as pre_run,
        ):
            assert run.run() == 0
        pre_run.assert_called_once_with()
    lines = isolate_lock_history.read_text(encoding="utf-8").splitlines()
    assert [line.split("|")[1] for line in lines] == ["ACQUIRED", "RELEASED"]
    assert lines[0].split("|")[5] == "item#1"


def _fake_gh(cmd, *args, **kwargs):
    if cmd[:3] == ["gh", "issue", "list"]:
        return MagicMock(
            returncode=0,
            stdout=json.dumps([{"number": 456, "title": "Fix bug", "url": "u/456"}]),
            stderr="",
        )
    return MagicMock(returncode=1, stdout="", stderr="")


def test_lock_busy_pm_run_does_not_drop_new_item(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    holder = ProjectMonitoringRun(ws, target_repos=["o/r"], author="bob")
    assert holder.lock.acquire(wait=False)  # previous PM session still running
    try:
        overlapping = ProjectMonitoringRun(ws, target_repos=["o/r"], author="bob")
        with patch("gptme_runloops.project_monitoring.subprocess.run", _fake_gh):
            assert overlapping.run() == 1  # lost the lock, did no work
    finally:
        holder.lock.release()
    nxt = ProjectMonitoringRun(ws, target_repos=["o/r"], author="bob")
    with patch("gptme_runloops.project_monitoring.subprocess.run", _fake_gh):
        items = nxt.discover_work()
    assert [(i.item_type, i.number) for i in items] == [("assigned_issue", 456)]

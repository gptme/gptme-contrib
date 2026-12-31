"""What `ProjectMonitoringRun` finds after a failed run, and in long lists."""

import sys

import pytest
from gptme_runloops.project_monitoring import ProjectMonitoringRun
from gptme_runloops.utils.execution import ExecutionResult
from gptme_runloops.utils.executor import GptmeExecutor


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


class _FakeExecutor(GptmeExecutor):
    """Returns the given results in turn, repeating the last one."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def execute(self, prompt, **kwargs):
        self.calls += 1
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    """A `gh` on PATH with N assigned issues, N failing PRs and one notification."""

    def install(n):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            f"#!{sys.executable} -I\nN = {n}\n"
            + """
import json, sys
args = sys.argv[1:]
stamp = "2026-12-31T00:00:00Z"
if args[:2] in (["issue", "list"], ["pr", "list"]):
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
    rows = [
        {"number": i, "title": f"t{i}", "url": "u", "updatedAt": stamp,
         "statusCheckRollup": [{"conclusion": "FAILURE", "status": "COMPLETED"}]}
        for i in range(N, 0, -1)
    ]
    print(json.dumps(rows[:limit]))
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"updatedAt": stamp, "headSha": "", "lastComment": None, "aiReviewMarker": ""}))
elif args[:2] == ["api", "notifications"]:
    print(json.dumps([{"id": "1", "reason": "mention", "unread": True, "updated_at": stamp,
        "repository": {"full_name": "o/r"},
        "subject": {"title": "n", "type": "Issue", "url": "https://api/repos/o/r/issues/99"}}]))
elif "--slurp" in args:
    print("[[]]")
else:
    print("[]")
"""
        )
        gh.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    return install


def _monitoring_run(workspace, monkeypatch, executor):
    monkeypatch.setattr(ProjectMonitoringRun, "_record_session", lambda self, r: None)
    monkeypatch.setattr(ProjectMonitoringRun, "pre_run", lambda self: True)
    return ProjectMonitoringRun(
        workspace, target_repos=["o/r"], author="bot", executor=executor
    )


def _items(run):
    return sorted((i.item_type, i.number) for i in run._discovered_work)


@pytest.mark.parametrize(
    "failure",
    [
        ExecutionResult(75),
        ExecutionResult(124, timed_out=True),
        RuntimeError("backend crashed"),
    ],
)
def test_failed_session_keeps_its_work(workspace, monkeypatch, fake_gh, failure):
    """A run whose session failed must find the same work again next time."""
    fake_gh(1)
    executor = _FakeExecutor(failure, ExecutionResult(0))

    first = _monitoring_run(workspace, monkeypatch, executor)
    assert first.run() != 0
    found = _items(first)
    assert {t for t, _ in found} >= {"assigned_issue", "notification", "pr_update"}

    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.run() == 0
    assert _items(second) == found

    # The session succeeded this time, so nothing is announced again.
    third = _monitoring_run(workspace, monkeypatch, executor)
    assert third.run() == 0
    assert executor.calls == 2


def test_failed_session_keeps_earlier_marks(workspace, monkeypatch, fake_gh):
    """Only the failed run's marks are taken back."""
    fake_gh(2)
    marks = workspace / "logs/.project-monitoring-state/o-r-assigned-issues.state"
    marks.parent.mkdir(parents=True, exist_ok=True)
    marks.write_text("1")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    run.run()
    assert marks.read_text() == "1"


def test_repeatedly_failing_work_backs_off(workspace, monkeypatch, fake_gh):
    """Work that fails every time is tried less often, and is not lost."""
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(124, timed_out=True))
    for _ in range(3):
        _monitoring_run(workspace, monkeypatch, executor).run()
    assert executor.calls == 3

    monkeypatch.setattr("gptme_runloops.base.random.randint", lambda a, b: a)
    assert _monitoring_run(workspace, monkeypatch, executor).run() == 0
    assert executor.calls == 3

    monkeypatch.setattr("gptme_runloops.base.random.randint", lambda a, b: b)
    assert _monitoring_run(workspace, monkeypatch, executor).run() == 124
    assert executor.calls == 4


def test_more_than_30_items_are_seen(workspace, monkeypatch, fake_gh):
    """`gh` lists 30 items unless told otherwise."""
    fake_gh(35)
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(0)))
    assert len(run.check_assigned_issues("o/r")) == 35
    assert len(run.check_ci_failures("o/r")) == 35
    assert len(run.check_pr_updates("o/r")) == 35

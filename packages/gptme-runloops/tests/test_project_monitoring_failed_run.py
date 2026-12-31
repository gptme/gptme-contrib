"""What `ProjectMonitoringRun` finds after a failed run, and in long lists."""

import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from gptme_runloops.project_monitoring import ProjectMonitoringRun
from gptme_runloops.unfinished_work import UnfinishedWork, WorkItem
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
import json, os, sys
args = sys.argv[1:]
if os.environ.get("FAKE_GH_LOG"):
    with open(os.environ["FAKE_GH_LOG"], "a") as log:
        log.write(" ".join(args) + "\\n")
if os.environ.get("FAKE_GH_FAIL") and args[:1] == ["api"] and "issues/" in args[1]:
    sys.exit(1)
N = int(os.environ.get("FAKE_GH_COUNT", N))
stamp = os.environ.get("FAKE_GH_STAMP", "2026-12-31T00:00:00Z")
if args[:2] in (["issue", "list"], ["pr", "list"]):
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
    rows = [
        {"number": i, "title": f"t{i}", "url": "u", "updatedAt": stamp,
         "isDraft": os.environ.get("FAKE_GH_DRAFT") == "1",
         "statusCheckRollup": [{"conclusion": os.environ.get("FAKE_GH_LIST_CI", os.environ.get("FAKE_GH_CI", "FAILURE")), "status": "COMPLETED"}]}
        for i in range(N, 0, -1)
    ]
    # Like gh: only open items, and only those assigned to the one asked for.
    if os.environ.get("FAKE_GH_STATE", "open") != "open":
        rows = []
    if "--assignee" in args and args[args.index("--assignee") + 1] != os.environ.get("FAKE_GH_ASSIGNEE", "bot"):
        rows = []
    print(json.dumps(rows[:limit]))
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"updatedAt": stamp, "headSha": "", "lastComment": None, "aiReviewMarker": "",
        "isDraft": os.environ.get("FAKE_GH_DRAFT") == "1",
        "statusCheckRollup": [{"conclusion": os.environ.get("FAKE_GH_CI", "FAILURE")}]}))
elif args[:2] == ["api", "notifications"]:
    print(json.dumps([{"id": "1", "reason": "mention", "unread": True, "updated_at": "2026-12-31T00:00:00Z",
        "repository": {"full_name": "o/r"},
        "subject": {"title": "n", "type": "Issue", "url": "https://api/repos/o/r/issues/99"}}]))
elif args[:1] == ["api"] and args[1].startswith("repos/o/r/issues/"):
    print(json.dumps({"state": os.environ.get("FAKE_GH_STATE", "open"),
        "assignees": [{"login": os.environ.get("FAKE_GH_ASSIGNEE", "bot")}]}))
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


@pytest.mark.parametrize(
    "variable,value,pending_numbers",
    [
        ("FAKE_GH_COUNT", "2", {2}),
        ("FAKE_GH_STAMP", "2026-12-31T00:05:00Z", {1}),
    ],
)
def test_success_acknowledges_only_the_items_in_its_prompt(
    workspace, monkeypatch, fake_gh, variable, value, pending_numbers
):
    fake_gh(1)

    class DiscoverDuringSession(_FakeExecutor):
        def execute(self, prompt, **kwargs):
            # A second discovery under the same run lock must not let the first
            # session acknowledge work that arrived after its prompt was built.
            assert "t2" not in prompt
            monkeypatch.setenv(variable, value)
            assert run.has_work()
            return ExecutionResult(0)

    run = _monitoring_run(workspace, monkeypatch, DiscoverDuringSession())
    assert run.run() == 0
    pending = run._unfinished.begin([])
    assert pending
    assert {item.number for item in pending} == pending_numbers


def test_killed_run_keeps_its_work(workspace, monkeypatch, fake_gh):
    """A run that never gets to its end has already saved its work."""
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(0))
    first = _monitoring_run(workspace, monkeypatch, executor)
    assert first.has_work()

    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.run() == 0
    assert _items(second) == _items(first)
    assert "Earlier tries" in second.generate_prompt()


def test_killed_process_keeps_its_work(workspace, monkeypatch, fake_gh):
    """SIGKILL during a real run releases its lock but retains its saved work."""
    fake_gh(1)
    marker = workspace / "session-started"
    script = """
import sys, time
from pathlib import Path
from gptme_runloops.project_monitoring import ProjectMonitoringRun
from gptme_runloops.utils.executor import GptmeExecutor
workspace = Path(sys.argv[1])
class BlockingExecutor(GptmeExecutor):
    def execute(self, prompt, **kwargs):
        (workspace / "session-started").write_text("started", encoding="utf-8")
        time.sleep(60)
ProjectMonitoringRun.pre_run = lambda self: True
ProjectMonitoringRun(workspace, target_repos=["o/r"], author="bot",
    executor=BlockingExecutor()).run()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(workspace)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while (
            not marker.exists() and proc.poll() is None and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert marker.exists(), "monitoring process never reached its session"
        proc.kill()
        proc.communicate(timeout=10)
        assert proc.returncode == -9
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)

    executor = _FakeExecutor(ExecutionResult(0))
    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.run() == 0
    assert executor.calls == 1
    assert {t for t, _ in _items(second)} >= {
        "assigned_issue",
        "ci_failure",
        "pr_update",
    }
    assert "Earlier tries" in second.generate_prompt()


def _item(number, item_type="assigned_issue"):
    return WorkItem("o/r", item_type, number, f"t{number}", "u", "d")


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("gptme_runloops.unfinished_work.time.time", lambda: now[0])
    return now


def _numbers(items):
    return [item.number for item in items]


def test_item_that_always_fails_leaves_new_items_alone(tmp_path, clock):
    work = UnfinishedWork(tmp_path / "work.json")
    assert _numbers(work.begin([_item(1)])) == [1]
    assert _numbers(work.begin([])) == [1]
    # A new item shares the third failing session, then gets one of its own.
    assert _numbers(work.begin([_item(2)])) == [2, 1]
    clock[0] += 3600  # as long as a session can last
    alone = work.begin([])
    assert _numbers(alone) == [2]
    work.finish(alone)
    assert work.begin([]) == []

    clock[0] += 3600
    assert _numbers(work.begin([])) == [1]
    clock[0] += 2 * 3600
    assert work.begin([]) == []


def test_item_is_given_up_after_a_week(tmp_path, clock):
    work = UnfinishedWork(tmp_path / "work.json")
    work.begin([_item(1)])
    clock[0] += 7 * 24 * 3600 + 1
    assert work.begin([]) == []
    # New activity on it counts as new work.
    assert _numbers(work.begin([_item(1)])) == [1]


def test_new_activity_starts_the_tries_again(tmp_path, clock):
    work = UnfinishedWork(tmp_path / "work.json")
    work.begin([_item(1)])
    clock[0] += 6 * 24 * 3600
    assert work.begin([_item(1)]) == [_item(1)]
    clock[0] += 2 * 24 * 3600
    assert _numbers(work.begin([])) == [1]


def test_work_found_by_discovery_itself_is_not_kept(tmp_path, clock):
    work = UnfinishedWork(tmp_path / "work.json")
    review = _item(7, "contributor_unreviewed")
    assert work.begin([review, _item(0, "linear_notification_retry")])
    assert work.begin([]) == []
    # A retry on a pull request goes before its first review.
    work.begin([_item(7, "notification")])
    assert [i.item_type for i in work.begin([review])] == ["notification"]


@pytest.mark.parametrize("item_type", ["notification", "pr_update", "ci_failure"])
def test_first_review_waits_for_backed_off_work(tmp_path, clock, item_type):
    work = UnfinishedWork(tmp_path / "work.json")
    work.begin([_item(7, item_type)])
    work.begin([])
    work.begin([])  # third failure starts the two-hour wait
    review = _item(7, "contributor_unreviewed")
    assert work.begin([review]) == []
    clock[0] += 2 * 3600
    assert [i.item_type for i in work.begin([review])] == [item_type]


@pytest.mark.parametrize("item_type", ["pr_update", "ci_failure"])
def test_other_event_type_does_not_reset_a_retry(tmp_path, clock, item_type):
    work = UnfinishedWork(tmp_path / "work.json")
    work.begin([_item(7, item_type)])
    assert "**Earlier tries**: 1" in work.begin([])[0].details
    assert "**Earlier tries**: 2" in work.begin([])[0].details
    mention = _item(7, "notification")
    notification = work.begin([mention])
    assert notification == [mention]
    work.finish(notification)
    assert work.begin([]) == []
    clock[0] += 2 * 3600
    retried = work.begin([])
    assert len(retried) == 1
    assert retried[0].item_type == item_type
    assert "**Earlier tries**: 3" in retried[0].details


@pytest.mark.parametrize(
    "payload",
    [b"{", b"[]", b'{"a": {"item": {}}}', b'{"a": 1}', b"\xff", b'{"a": "\xe2\x82'],
)
@pytest.mark.parametrize("operation", ["begin", "finish"])
def test_damaged_file_is_kept_aside_not_erased(
    tmp_path, clock, payload, operation, caplog
):
    path = tmp_path / "work.json"
    path.write_bytes(payload)
    work = UnfinishedWork(path)
    if operation == "begin":
        assert _numbers(work.begin([_item(1)])) == [1]
    else:
        work.finish([_item(1)])
        assert work.begin([]) == []
        work.begin([_item(1)])
    aside = list(tmp_path.glob("work.json.corrupt-*"))
    assert [p.read_bytes() for p in aside] == [payload]
    assert str(aside[0]) in caplog.text
    # The new state starts fresh and tracks item 1.
    assert _numbers(UnfinishedWork(path).begin([])) == [1]


@pytest.mark.parametrize("payload", [b"{", b"\xff", b'{"a": "\xe2\x82'])
def test_damaged_file_that_cannot_be_moved_is_left_alone(
    tmp_path, clock, monkeypatch, payload
):
    path = tmp_path / "work.json"
    path.write_bytes(payload)

    def refuse(src, dst):
        raise PermissionError("no")

    monkeypatch.setattr("gptme_runloops.unfinished_work.os.replace", refuse)
    work = UnfinishedWork(path)
    assert _numbers(work.begin([_item(1)])) == [1]
    work.finish([_item(1)])
    assert path.read_bytes() == payload
    assert list(tmp_path.glob("work.json.corrupt-*")) == []


def test_failed_read_keeps_pending_work_and_recovers(tmp_path, clock, monkeypatch):
    path = tmp_path / "work.json"
    work = UnfinishedWork(path)
    work.begin([_item(1)])
    before = path.read_bytes()

    real = Path.read_text
    failing = [True]

    def flaky(self, *args, **kwargs):
        if self == path and failing[0]:
            raise OSError("transient")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    # Work still goes ahead, but the stored state is not touched.
    session = work.begin([_item(2)])
    assert _numbers(session) == [2]
    work.finish(session)
    assert path.read_bytes() == before
    assert list(tmp_path.glob("work.json.corrupt-*")) == []

    failing[0] = False
    assert _numbers(work.begin([])) == [1]


def test_closed_work_is_not_tried_again(workspace, monkeypatch, fake_gh):
    """Only the mention is left once the issue and the pull request are closed."""
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(75))
    _monitoring_run(workspace, monkeypatch, executor).run()
    monkeypatch.setenv("FAKE_GH_STATE", "closed")
    second = _monitoring_run(workspace, monkeypatch, executor)
    second.run()
    assert _items(second) == [("notification", 99)]


@pytest.mark.parametrize(
    "variable,value,dropped",
    [
        ("FAKE_GH_ASSIGNEE", "someone-else", "assigned_issue"),
        ("FAKE_GH_CI", "SUCCESS", "ci_failure"),
        ("FAKE_GH_DRAFT", "1", "ci_failure"),
    ],
)
def test_retry_rechecks_live_reason(
    workspace, monkeypatch, fake_gh, variable, value, dropped
):
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(75))
    first = _monitoring_run(workspace, monkeypatch, executor)
    assert first.run() != 0
    assert dropped in {i.item_type for i in first._discovered_work}
    monkeypatch.setenv(variable, value)
    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.run() != 0
    assert dropped not in {i.item_type for i in second._discovered_work}
    assert "notification" in {i.item_type for i in second._discovered_work}


def test_ci_failure_can_be_found_again_after_a_stale_live_read(
    workspace, monkeypatch, fake_gh
):
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(75))
    assert _monitoring_run(workspace, monkeypatch, executor).run() != 0
    # The per-PR read says green while the list still reports failure.
    monkeypatch.setenv("FAKE_GH_LIST_CI", "FAILURE")
    monkeypatch.setenv("FAKE_GH_CI", "SUCCESS")
    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.run() != 0
    assert "ci_failure" in {i.item_type for i in second._discovered_work}
    monkeypatch.setenv("FAKE_GH_CI", "FAILURE")
    third = _monitoring_run(workspace, monkeypatch, executor)
    assert third.run() != 0
    assert "ci_failure" in {i.item_type for i in third._discovered_work}


def test_discovery_review_does_not_bypass_failed_work(
    workspace, monkeypatch, fake_gh, clock
):
    fake_gh(1)
    monkeypatch.setattr(
        ProjectMonitoringRun,
        "check_contributor_unreviewed",
        lambda self, repo: [_item(1, "contributor_unreviewed")],
    )
    executor = _FakeExecutor(ExecutionResult(75))
    for _ in range(3):
        assert _monitoring_run(workspace, monkeypatch, executor).run() != 0
    # Discovery now offers only the first review; the old work is cooling down.
    fourth = _monitoring_run(workspace, monkeypatch, executor)
    assert fourth.run() == 0
    assert _items(fourth) == []
    assert executor.calls == 3


def test_more_than_30_items_are_seen(workspace, monkeypatch, fake_gh):
    """`gh` lists 30 items unless told otherwise."""
    fake_gh(35)
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(0)))
    assert len(run.check_assigned_issues("o/r")) == 35
    assert len(run.check_ci_failures("o/r")) == 35
    assert len(run.check_pr_updates("o/r")) == 35


def _retry_reads(log):
    """The `gh` reads that only a retry's live check makes."""
    lines = log.read_text().splitlines() if log.exists() else []
    return [
        line
        for line in lines
        if (line.startswith("api repos/o/r/issues/") and not line.endswith("/99"))
        or "isDraft,statusCheckRollup" in line
    ]


def _second_run_reads(workspace, monkeypatch, tmp_path, n, **env):
    """Fail a session over *n* items of each kind, then count what the retry reads."""
    log = tmp_path / "gh.log"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    executor = _FakeExecutor(ExecutionResult(75))
    assert _monitoring_run(workspace, monkeypatch, executor).run() != 0
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    log.unlink()
    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.has_work()
    return second, _retry_reads(log)


@pytest.mark.parametrize("n", [2, 40])
def test_retries_the_lists_still_show_need_no_reads(
    workspace, monkeypatch, fake_gh, tmp_path, n
):
    """Every pull request and issue is still open, so discovery already knows."""
    fake_gh(n)
    second, reads = _second_run_reads(workspace, monkeypatch, tmp_path, n)
    types = [i.item_type for i in second._discovered_work]
    assert types.count("assigned_issue") == n
    assert types.count("ci_failure") == n
    assert reads == []


@pytest.mark.parametrize("n", [2, 40])
def test_closed_retries_cost_one_read_per_target(
    workspace, monkeypatch, fake_gh, tmp_path, n
):
    """A closed pull request has three kinds of retry but is read once."""
    fake_gh(n)
    second, reads = _second_run_reads(
        workspace, monkeypatch, tmp_path, n, FAKE_GH_STATE="closed"
    )
    assert {i.item_type for i in second._discovered_work} == {"notification"}
    assert len(reads) == n
    assert len(set(reads)) == n


@pytest.mark.parametrize("n", [2, 40])
def test_unreadable_live_state_keeps_the_retries(
    workspace, monkeypatch, fake_gh, tmp_path, n
):
    fake_gh(n)
    second, reads = _second_run_reads(
        workspace, monkeypatch, tmp_path, n, FAKE_GH_STATE="closed", FAKE_GH_FAIL="1"
    )
    types = [i.item_type for i in second._discovered_work]
    assert types.count("ci_failure") == n
    assert types.count("pr_update") == n
    # Each failed read is made once, not once per kind of retry.
    assert len(reads) == n


@pytest.mark.parametrize("n", [2, 40])
def test_spent_budget_stops_the_reads_and_keeps_the_retries(
    workspace, monkeypatch, fake_gh, tmp_path, n
):
    fake_gh(n)
    monkeypatch.setattr(ProjectMonitoringRun, "_RETRY_CHECK_BUDGET", 0.0)
    second, reads = _second_run_reads(
        workspace, monkeypatch, tmp_path, n, FAKE_GH_STATE="closed"
    )
    types = [i.item_type for i in second._discovered_work]
    assert types.count("assigned_issue") == 0  # the list no longer shows them
    assert types.count("ci_failure") == n
    assert types.count("pr_update") == n
    assert reads == []


def test_budget_runs_out_part_way(workspace, monkeypatch, fake_gh, tmp_path):
    fake_gh(10)
    clock = [0.0]
    monkeypatch.setattr(
        "gptme_runloops.project_monitoring.time.monotonic", lambda: clock[0]
    )
    original = ProjectMonitoringRun._live_read

    def slow_read(self, *cmd):
        value = original(self, *cmd)
        clock[0] += 30.0  # each read takes as long as its timeout
        return value

    monkeypatch.setattr(ProjectMonitoringRun, "_live_read", slow_read)
    second, reads = _second_run_reads(
        workspace, monkeypatch, tmp_path, 10, FAKE_GH_STATE="closed"
    )
    # 120 s of budget at 30 s a read: four targets are read, the rest are kept.
    assert len(reads) == 4
    kept = [i for i in second._discovered_work if i.item_type == "ci_failure"]
    assert len(kept) == 6


def test_failing_list_keeps_a_retry_when_dedup_hides_it_from_admission(
    workspace, monkeypatch, fake_gh
):
    """list green -> list failing with comments deduped, while the per-PR read is green."""
    fake_gh(1)
    executor = _FakeExecutor(ExecutionResult(75))
    assert _monitoring_run(workspace, monkeypatch, executor).run() != 0
    # An earlier green list emptied the admission set.
    (workspace / "logs/.project-monitoring-state/o-r-ci-failures.state").write_text("")
    monkeypatch.setattr(
        ProjectMonitoringRun,
        "should_post_comment",
        lambda self, repo, number, kind: kind != "ci_failure",
    )
    monkeypatch.setenv("FAKE_GH_LIST_CI", "FAILURE")
    monkeypatch.setenv("FAKE_GH_CI", "SUCCESS")
    second = _monitoring_run(workspace, monkeypatch, executor)
    assert second.has_work()
    assert "ci_failure" in {i.item_type for i in second._discovered_work}
    # And the list's green view retires it again.
    monkeypatch.setenv("FAKE_GH_LIST_CI", "SUCCESS")
    third = _monitoring_run(workspace, monkeypatch, executor)
    third.has_work()
    assert "ci_failure" not in {i.item_type for i in third._discovered_work}


# --- a failed session's own push --------------------------------------------

_JQ = shutil.which("jq")
_needs_jq = pytest.mark.skipif(_JQ is None, reason="needs jq")


class _Pr:
    """One open PR as GitHub reports it. The code's own `--jq` runs in real jq."""

    def __init__(self, path, clock):
        self.path, self.clock = path, clock
        self.commits, self.comments, self.reviews, self.inline = [], [], [], []
        self.fail = ""
        self.comment("reviewer", "please fix")

    def _now(self):
        self.clock[0] += 60
        now = datetime.fromtimestamp(self.clock[0], timezone.utc)
        return f"{now:%Y-%m-%dT%H:%M:%SZ}"

    def _save(self, now):
        self.path.write_text(json.dumps({**vars(self), "path": "", "updatedAt": now}))

    def push(self, by, committer=None, made=None):
        """Push one commit, *made* at an earlier time if given."""
        now = self._now()
        who = {"login": committer or by}
        self.commits.append(
            {
                "sha": f"c{len(self.commits)}",
                "parents": [{"sha": c["sha"]} for c in self.commits[-1:]],
                "author": {"login": by},
                "committer": who,
                "commit": {"committer": {"date": made or now}},
            }
        )
        self._save(now)

    def comment(self, by, body="no"):
        now = self._now()
        self.comments.append({"author": {"login": by}, "body": body, "createdAt": now})
        self._save(now)

    def review(self, by):
        now = self._now()
        self.reviews.append({"author": {"login": by}, "body": "", "submittedAt": now})
        self._save(now)

    def inline_comment(self, by, body="no"):
        now = self._now()
        self.inline.append({"user": {"login": by}, "body": body, "created_at": now})
        self._save(now)

    def label(self):
        self._save(self._now())


@pytest.fixture
def pr(tmp_path, monkeypatch, clock):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable} -I\nJQ = {_JQ!r}\n"
        + """
import json, os, subprocess, sys
args = sys.argv[1:]
pr = json.load(open(os.environ["FAKE_PR"]))
if pr["fail"] and pr["fail"] in " ".join(args):
    sys.exit(1)
if args[:2] == ["pr", "list"]:
    print(json.dumps([{"number": 5, "title": "t", "url": "u", "headRefName": "b",
                       "headRefOid": pr["commits"][-1]["sha"] if pr["commits"] else "",
                       "isDraft": False, "updatedAt": pr["updatedAt"]}]))
    sys.exit()
if args[:2] == ["pr", "view"]:
    raw = {**pr, "headRefOid": "head"}
elif args[:2] == ["api", "graphql"]:
    # gh turns the value of -F into a number, boolean or null where it can, and
    # GitHub then refuses it for a String.
    typed = [b.split("=", 1) for a, b in zip(args, args[1:]) if a == "-F"]
    if any(k in ("owner", "name") and (v in ("true", "false", "null") or v.isdigit())
           for k, v in typed):
        sys.exit(1)
    raw = {"data": {"repository": {"pullRequest": {"reviews": {"nodes": pr["reviews"]}}}}}
elif "/pulls/5/commits" in " ".join(args):
    raw = pr["commits"]
elif "/pulls/5/comments" in " ".join(args):
    field = "updated_at" if "sort=updated" in " ".join(args) else "created_at"
    raw = sorted(pr["inline"], key=lambda r: r.get(field, r["created_at"]), reverse=True)
elif "/issues/5/comments" in " ".join(args):
    raw = [{"user": r["author"], "body": r["body"],
            "created_at": r["createdAt"],
            "updated_at": r.get("updatedAt", r["createdAt"])} for r in pr["comments"]]
else:
    raw = []
# REST's since is strict: include only comments updated after the supplied second.
url = next((arg for arg in args if "&since=" in arg), "")
if url:
    since = url.split("&since=", 1)[1]
    raw = [r for r in raw if (r.get("updated_at") or r["created_at"]) > since]
print(subprocess.run([JQ, "-c", args[args.index("--jq") + 1]], input=json.dumps(raw),
                     capture_output=True, text=True, check=True).stdout)
"""
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_PR", str(tmp_path / "pr.json"))
    return _Pr(tmp_path / "pr.json", clock)


@pytest.fixture
def tries(workspace, monkeypatch, pr, clock):
    """Start a session that fails; returns the PR's count and whether it was handed out."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))

    def start():
        clock[0] += 60
        session = run._unfinished.begin(run.check_pr_updates("o/r"))
        entries = json.loads(run._unfinished.path.read_text())
        return [e["tries"] for e in entries.values()], len(session)

    return start


@_needs_jq
@pytest.mark.parametrize(
    "by, committer, counts",
    [
        ("bot", None, [1, 2, 3, 3, 3, 3]),  # its own push: waits after the third try
        ("human", None, [1, 1, 1, 1, 1, 1]),
        ("bot", "human", [1, 1, 1, 1, 1, 1]),  # rebased or amended by somebody else
        ("bot", "web-flow", [1, 1, 1, 1, 1, 1]),
    ],
)
def test_only_the_agents_own_push_keeps_the_count(pr, tries, by, committer, counts):
    seen = []
    for _ in counts:
        seen.append(tries()[0][0])
        pr.push(by, committer)
    assert seen == counts


@_needs_jq
def test_own_push_keeps_the_wait_and_the_week(pr, tries, clock):
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    clock[0] += 2 * 3600
    assert tries() == ([4], 1)
    clock[0] += 7 * 24 * 3600
    pr.push("bot")
    assert tries() == ([], 0)


@_needs_jq
@pytest.mark.parametrize(
    "act",
    [
        lambda pr: pr.push("human"),
        lambda pr: pr.comment("reviewer"),
        lambda pr: pr.review("reviewer"),
        lambda pr: pr.inline_comment("reviewer"),
        lambda pr: pr.comment("bot", '<!-- bob-ai-review {"sha": "x"} -->'),
        lambda pr: pr.inline_comment("bot", "<!-- bob-ai-review-finding -->"),
    ],
    ids=["push", "comment", "review", "inline", "ai-review", "ai-finding"],
)
@pytest.mark.parametrize("own_push_last", [False, True])
def test_other_activity_beside_an_own_push_starts_again(pr, tries, act, own_push_last):
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    act(pr)
    if own_push_last:
        pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
def test_a_change_without_a_trace_is_only_delayed(pr, tries, clock):
    """A label beside an own push isn't told apart, but the next try gets the PR."""
    for _ in range(3):
        tries()
        pr.push("bot")
    pr.label()
    assert tries() == ([3], 0)
    clock[0] += 2 * 3600
    assert tries() == ([4], 1)


@_needs_jq
@pytest.mark.parametrize(
    "fail",
    ["/commits", "api graphql", "/issues/5/comments?", "/pulls/5/comments?"],
)
def test_a_failed_lookup_starts_again(pr, tries, fail):
    tries()
    pr.push("bot")
    pr.fail = fail
    pr.label()
    assert tries() == ([1], 1)


@_needs_jq
def test_own_push_without_a_failed_try_is_found(pr, tries):
    pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
def test_push_of_a_commit_created_in_an_earlier_try_starts_again(pr, tries):
    """Documented limit: commit dates cannot identify a later push of old work."""
    tries()
    pr.push("bot")
    old_commit_date = pr.commits[-1]["commit"]["committer"]["date"]
    tries()
    # The next attempt pushes an existing commit with its original timestamp.
    pr.push("bot")
    pr.commits[-1]["commit"]["committer"]["date"] = old_commit_date
    pr._save(pr._now())
    assert tries() == ([1], 1)


@_needs_jq
def test_own_push_with_unreadable_retry_state_is_still_discovered(
    workspace, monkeypatch, pr
):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    run._unfinished.begin(run.check_pr_updates("o/r"))
    path = run._unfinished.path
    before = path.read_bytes()
    pr.push("bot")
    read_text = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("retry state is unreadable")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    found = run.check_pr_updates("o/r")
    assert len(found) == 1
    assert not found[0].own_push
    assert len(run._unfinished.begin(found)) == 1
    assert path.read_bytes() == before


@_needs_jq
@pytest.mark.parametrize(
    "act",
    [
        lambda pr: pr.push("human"),
        lambda pr: pr.comment("reviewer"),
        lambda pr: pr.review("reviewer"),
        lambda pr: pr.inline_comment("reviewer"),
        lambda pr: pr.comment("bot", '<!-- bob-ai-review {"sha": "x"} -->'),
        lambda pr: pr.inline_comment("bot", "<!-- bob-ai-review-finding -->"),
    ],
    ids=["push", "comment", "review", "inline", "ai-review", "ai-finding"],
)
def test_activity_during_discovery_starts_a_fresh_try(
    workspace, monkeypatch, pr, tries, clock, act
):
    """Feedback after the list read but before begin() is not the session's output."""
    for _ in range(2):
        tries()
        pr.push("bot")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))

    def discover():
        found = run.check_pr_updates("o/r")
        act(pr)  # GitHub changes while discovery continues through other repos.
        clock[0] += 60
        return found

    monkeypatch.setattr(run, "discover_work", discover)
    assert run.has_work()
    pr.push("bot")  # The third attempt fails after pushing its own commit.
    assert tries() == ([1], 1)


@_needs_jq
@pytest.mark.parametrize("own_push", [False, True])
def test_own_push_is_not_persisted(workspace, monkeypatch, pr, own_push):
    """The discovery hint must not add a key the previous WorkItem rejects."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    found = run.check_pr_updates("o/r")
    found[0].own_push = own_push
    session = run._unfinished.begin(found)
    stored = json.loads(run._unfinished.path.read_text())
    item = next(iter(stored.values()))["item"]
    assert set(item) == {
        "repo",
        "item_type",
        "number",
        "title",
        "url",
        "details",
        "_generation",
    }
    # Restart using the real reader: the hint is transient, the retry is not.
    restarted = UnfinishedWork(run._unfinished.path)
    pending = restarted.begin([])
    assert len(pending) == 1
    assert not pending[0].own_push
    assert pending[0]._generation == session[0]._generation


@_needs_jq
@pytest.mark.parametrize("inline", [False, True], ids=["summary", "inline"])
@pytest.mark.parametrize("own_push_last", [False, True])
def test_edited_feedback_beside_own_push_starts_again(pr, tries, inline, own_push_last):
    """The reviewer edits an old summary, rather than creating a new comment."""
    if inline:
        pr.inline_comment("bot", "old finding")
        comment = pr.inline[-1]
        key = "updated_at"
    else:
        pr.comment("bot", "old summary")
        comment = pr.comments[-1]
        key = "updatedAt"
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    if not own_push_last:
        pr.push("bot")
    now = pr._now()
    comment[key] = now
    comment["body"] = (
        "<!-- bob-ai-review-finding -->"
        if inline
        else '<!-- bob-ai-review {"sha": "new"} -->'
    )
    pr._save(now)
    if own_push_last:
        pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
def test_edited_inline_after_own_response_is_admitted(pr, tries):
    pr.inline_comment("reviewer")
    edited = pr.inline[-1]
    pr.inline_comment("reviewer", "another old finding")
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    pr.comment("bot", "fixed this")
    assert tries() == ([3], 0)
    # Another, newer-created inline is older than our response too; ordering
    # by creation would hide the edit even if its timestamp were read correctly.
    edited["updated_at"] = pr._now()
    edited["body"] = "this still fails"
    pr._save(edited["updated_at"])
    pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
def test_edited_submitted_review_starts_again(pr, tries):
    pr.review("reviewer")
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    now = pr._now()
    pr.reviews[-1].update(body="this still fails", lastEditedAt=now)
    pr._save(now)
    pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
@pytest.mark.parametrize("own_push_last", [False, True])
def test_submitting_an_edited_draft_review_starts_again(pr, tries, own_push_last):
    """Submission is new feedback even when the draft's edit timestamp is old."""
    draft = {
        "author": {"login": "reviewer"},
        "body": "please fix this too",
        "submittedAt": None,
        "lastEditedAt": pr._now(),
    }
    pr.reviews.append(draft)
    pr._save(draft["lastEditedAt"])
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    if not own_push_last:
        pr.push("bot")
    draft["submittedAt"] = pr._now()
    pr._save(draft["submittedAt"])
    if own_push_last:
        pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
@pytest.mark.parametrize("edited", [False, True])
def test_pending_review_does_not_restart_the_count(pr, tries, edited):
    pr.reviews.append(
        {
            "author": {"login": "reviewer"},
            "body": "draft",
            "submittedAt": None,
            "lastEditedAt": pr._now() if edited else None,
        }
    )
    pr._save(pr._now())
    counts = []
    for _ in range(4):
        counts.append(tries()[0][0])
        pr.push("bot")
    assert counts == [1, 2, 3, 3]


@_needs_jq
@pytest.mark.parametrize("inline", [False, True])
def test_rest_keeps_feedback_in_the_observation_and_attempt_second(
    workspace, monkeypatch, pr, tries, clock, inline
):
    for _ in range(2):
        tries()
        pr.push("bot")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    # The observation and begin have the same timestamp as the last own push.
    assert len(run._unfinished.begin(run.check_pr_updates("o/r"))) == 1
    clock[0] -= 59.5
    if inline:
        pr.inline_comment("reviewer")
    else:
        pr.comment("reviewer")
    pr.push("bot")
    assert tries() == ([1], 1)


@_needs_jq
@pytest.mark.parametrize(
    "act",
    [
        lambda pr: pr.comment("reviewer"),
        lambda pr: pr.inline_comment("reviewer"),
        lambda pr: pr.review("reviewer"),
    ],
    ids=["comment", "inline", "review"],
)
def test_feedback_after_observation_in_the_same_second(
    workspace, monkeypatch, pr, tries, clock, act
):
    """The list was read early in a second, and the feedback came later in it."""
    for _ in range(2):
        tries()
        pr.push("bot")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    found = run.check_pr_updates("o/r")
    clock[0] -= 59.5
    act(pr)
    clock[0] += 20
    assert len(run._unfinished.begin(found)) == 1
    pr.push("bot")
    assert tries() == ([1], 1)
    # The same feedback doesn't start the count again.
    pr.push("bot")
    assert tries() == ([2], 1)


@_needs_jq
@pytest.mark.parametrize("by, count", [("human", 1), ("bot", 3)])
def test_older_commit_pushed_after_the_observation(
    workspace, monkeypatch, pr, tries, clock, by, count
):
    pr.push("human")
    made = pr._now()
    for _ in range(2):
        tries()
        pr.push("bot")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    clock[0] += 60
    found = run.check_pr_updates("o/r")
    pr.push(by, made=made)
    clock[0] += 60
    assert len(run._unfinished.begin(found)) == 1
    pr.push("bot")
    assert tries()[0] == [count]


@_needs_jq
def test_commit_dated_in_the_future_restarts_only_once(pr, tries, clock):
    pr.push("human", made="2099-01-01T00:00:00Z")
    counts = []
    for _ in range(4):
        counts.append(tries()[0][0])
        pr.push("bot")
    assert counts == [1, 2, 3, 3]


@_needs_jq
def test_push_before_an_ignored_mention_starts_again(pr, tries):
    """The mention moves the observation on, but nobody has seen the push yet."""
    for _ in range(3):
        tries()
        pr.push("bot")
    assert tries() == ([3], 0)
    pr.push("human")
    pr.comment("bot", "@greptileai review")
    assert tries() == ([3], 0)
    pr.push("bot")
    pr.comments.pop()  # deleted, so the last comment is the reviewer's again
    pr.label()
    assert tries() == ([1], 1)


@_needs_jq
def test_state_from_before_the_head_was_stored(workspace, pr, tries):
    """An observation with only its first line is judged by dates, as before."""
    counts = []
    for _ in range(4):
        counts.append(tries()[0][0])
        (state,) = workspace.rglob("o-r-pr-5.state")
        state.write_text(state.read_text().split("\n")[0])
        pr.push("bot")
    assert counts == [1, 2, 3, 3]


@_needs_jq
@pytest.mark.parametrize("repo", ["o/r", "1/1", "o/true", "o/false", "o/null"])
def test_own_push_in_a_repository_with_a_name_like_a_value(
    workspace, monkeypatch, pr, clock, repo
):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    counts = []
    for _ in range(4):
        clock[0] += 60
        run._unfinished.begin(run.check_pr_updates(repo))
        (entry,) = json.loads(run._unfinished.path.read_text()).values()
        counts.append(entry["tries"])
        pr.push("bot")
    assert counts == [1, 2, 3, 3]

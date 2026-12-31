"""What `ProjectMonitoringRun` finds after a failed run, and in long lists."""

import json
import shutil
import subprocess
import sys
import time
from datetime import datetime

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


def test_unreadable_file_is_ignored(tmp_path, clock):
    path = tmp_path / "work.json"
    for text in ("{", "[]", '{"a": {"item": {}}}', '{"a": 1}'):
        path.write_text(text)
        assert _numbers(UnfinishedWork(path).begin([_item(1)])) == [1]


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


# --- a failed session's own push --------------------------------------------

_JQ = shutil.which("jq")
_BASE = "2026-12-31T08:00:00Z"
_PUSH = "2026-12-31T09:00:00Z"
_LATER = "2026-12-31T10:00:00Z"


@pytest.fixture
def pr_gh(tmp_path, monkeypatch):
    """A `gh` with one open PR whose raw `pr view` data is read from pr.json.

    The `--jq` expression the code asks for is run by the real jq, so the
    expression itself is under test, not only the code that reads its output.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pr_file = tmp_path / "pr.json"
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable} -I\nJQ = {_JQ!r}\n"
        + """
import json, os, subprocess, sys
args = sys.argv[1:]
pr = json.load(open(os.environ["FAKE_PR"]))
if args[:2] == ["pr", "list"]:
    print(json.dumps([{"number": 5, "title": "t", "url": "u", "headRefName": "b",
                       "isDraft": pr.get("isDraft", False), "updatedAt": pr["updatedAt"]}]))
elif args[:2] == ["pr", "view"]:
    out = subprocess.run([JQ, "-c", args[args.index("--jq") + 1]],
                         input=json.dumps(pr), capture_output=True, text=True, check=True)
    print(out.stdout)
elif args[:1] == ["api"] and "/pulls/5/comments" in args[1]:
    if pr.get("inline_failure") == "bad-json":
        print("{")
        sys.exit(0)
    if pr.get("inline_failure"):
        sys.exit(1)
    inline = pr.get("inline")
    raw = ([{"user": {"login": inline["login"]}, "body": inline["body"],
             "created_at": inline["createdAt"]}] if inline else [])
    out = subprocess.run([JQ, "-c", args[args.index("--jq") + 1]],
                         input=json.dumps(raw), capture_output=True, text=True, check=True)
    print(out.stdout)
elif args[:1] == ["api"] and "/commits/" in args[1]:
    out = subprocess.run([JQ, "-r", args[args.index("--jq") + 1]],
                         input=json.dumps(pr["headCommit"]), capture_output=True, text=True, check=True)
    print(out.stdout)
else:
    print("[]")
"""
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_PR", str(pr_file))

    def push(by, at=_PUSH, pushed=None, **extra):
        """The PR as GitHub reports it after a push by `by` (a reviewer asked first)."""
        committer = extra.pop("committer", by)
        oid = f"head-{pushed or at}"
        pr_file.write_text(
            json.dumps(
                {
                    "updatedAt": at,
                    "headCommit": {"committer": {"login": committer}},
                    "headRefOid": oid,
                    "comments": [
                        {
                            "author": {"login": "reviewer"},
                            "body": "please fix",
                            "createdAt": _BASE,
                        }
                    ],
                    "commits": [
                        {
                            "oid": "old",
                            "authors": [{"login": "bot"}],
                            "committedDate": "2026-12-30T00:00:00Z",
                        },
                        {
                            "oid": oid,
                            "authors": [{"login": by}],
                            "committedDate": pushed or at,
                        },
                    ],
                    "reviews": [],
                    **extra,
                }
            )
        )

    return push


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize(
    "standing_marker", [False, True], ids=["review-output", "standing-findings"]
)
def test_own_push_does_not_hide_ai_review(
    workspace, monkeypatch, pr_gh, standing_marker
):
    """The summary may be edited in place, older than the push in createdAt order."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    marker = (
        "<!-- bob-ai-review "
        + json.dumps({"sha": f"head-{_PUSH}", "findings": [{"fp": "p1"}]})
        + " -->"
    )
    comments = [{"author": {"login": "bot"}, "body": marker, "createdAt": _BASE}]
    if standing_marker:
        comments.append(
            {
                "author": {"login": "bot"},
                "body": "earlier response",
                "createdAt": "2026-12-31T08:30:00Z",
            }
        )
    pr_gh(
        "bot",
        at=_LATER,
        pushed=_PUSH,
        comments=comments,
        reviews=[{"author": {"login": "bot"}, "submittedAt": _LATER}],
    )
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize("committer", ["maintainer", "web-flow", None])
def test_maintainer_rebase_of_own_commit_stays_inbound(
    workspace, monkeypatch, pr_gh, committer
):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, committer=committer)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize("activity", ["comment", "review", "inline"])
def test_offset_commit_time_does_not_hide_newer_activity(
    workspace, monkeypatch, pr_gh, activity
):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    extra = {}
    if activity == "comment":
        extra["comments"] = [
            {"author": {"login": "reviewer"}, "body": "please fix", "createdAt": _LATER}
        ]
    elif activity == "review":
        extra["reviews"] = [{"author": {"login": "reviewer"}, "submittedAt": _LATER}]
    else:
        extra["inline"] = {
            "login": "reviewer",
            "body": "please fix",
            "createdAt": _LATER,
        }
    pr_gh("bot", at=_LATER, pushed="2026-12-31T11:00:00+02:00", **extra)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize(
    "pushed", ["2026-12-31T11:00:00Z", "not-a-date", "2026-12-31T09:00:00"]
)
def test_uncertain_commit_clock_stays_inbound(workspace, monkeypatch, pr_gh, pushed):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=pushed)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_own_push_with_offset_still_keeps_its_count(workspace, monkeypatch, pr_gh):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed="2026-12-31T11:00:00+02:00")
    assert run.check_pr_updates("o/r") == []


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_pr_gh_uses_jq_resolved_outside_system_path(
    workspace, monkeypatch, tmp_path, request
):
    """The fixture must use the discovered executable, not rediscover it on its reduced PATH."""
    custom = tmp_path / "custom-jq"
    used = tmp_path / "used-custom-jq"
    custom.write_text(
        f"#!{sys.executable} -I\n"
        "import pathlib, subprocess, sys\n"
        f"pathlib.Path({str(used)!r}).touch()\n"
        f"sys.exit(subprocess.call([{_JQ!r}, *sys.argv[1:]]))\n"
    )
    custom.chmod(0o755)
    monkeypatch.setitem(globals(), "_JQ", str(custom))
    pr_gh = request.getfixturevalue("pr_gh")
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH)
    assert run.check_pr_updates("o/r") == []
    assert used.exists()


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize("failure", ["nonzero", "bad-json"])
def test_failed_inline_lookup_keeps_own_push_inbound(
    workspace, monkeypatch, pr_gh, failure
):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, inline_failure=failure)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_non_push_update_after_own_push_stays_inbound(workspace, monkeypatch, pr_gh):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE, isDraft=True)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, isDraft=True)
    assert run.check_pr_updates("o/r") == []
    # Readying the same head changes updatedAt but is not another own push.
    pr_gh("bot", at="2026-12-31T11:00:00Z", pushed=_PUSH, isDraft=False)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize(
    "change",
    [{"isDraft": False}, {"baseRefName": "v2"}, {"labels": [{"name": "urgent"}]}],
    ids=["ready", "base", "label"],
)
def test_change_beside_own_push_in_one_poll_stays_inbound(
    workspace, monkeypatch, pr_gh, change
):
    """The new head alone doesn't say that the push was the latest update."""
    before = {"isDraft": True, "baseRefName": "master", "labels": []}
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE, **before)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, **{**before, **change})
    assert len(run.check_pr_updates("o/r")) == 1
    # The change was seen once; a further own push is its own again.
    pr_gh("bot", at="2026-12-31T11:00:00Z", **{**before, **change})
    assert run.check_pr_updates("o/r") == []


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize("activity", ["comment", "review", "inline"])
def test_activity_in_the_second_of_the_commit_stays_inbound(
    workspace, monkeypatch, pr_gh, activity
):
    by_reviewer = {
        "comment": {
            "comments": [
                {"author": {"login": "reviewer"}, "body": "no", "createdAt": _PUSH}
            ]
        },
        "review": {
            "reviews": [{"author": {"login": "reviewer"}, "submittedAt": _PUSH}]
        },
        "inline": {"inline": {"login": "reviewer", "body": "no", "createdAt": _PUSH}},
    }
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_BASE)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, **by_reviewer[activity])
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize("fields", ["", " old-head"], ids=["no-head", "no-metadata"])
def test_legacy_comment_state_stays_inbound(workspace, monkeypatch, pr_gh, fields):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    state = run.state_dir / "o-r-pr-5-comment.state"
    state.write_text(f"update {datetime.now().isoformat()} {_BASE}{fields}")
    pr_gh("bot", at=_LATER, pushed=_PUSH)
    assert len(run.check_pr_updates("o/r")) == 1


def _tries(tmp_path_state):
    data = json.loads(tmp_path_state.read_text())
    return [e["tries"] for e in data.values()]


def _runs(workspace, monkeypatch, pr_gh, by, n=6):
    """n runs of check_pr_updates + UnfinishedWork.begin where each run's PR
    shows a fresh push by `by` and the session never succeeds."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    counts = []
    for i in range(n):
        pr_gh(by, at=f"2026-12-31T09:{i:02d}:00Z")
        run._unfinished.begin(run.check_pr_updates("o/r"))
        counts.append(_tries(run._unfinished.path)[0])
    return counts


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize(
    "by, expected",
    [
        ("bot", [1, 2, 3, 3, 3, 3]),  # its own push: waits after the third try
        ("human", [1, 1, 1, 1, 1, 1]),  # somebody else's push: new activity
    ],
)
def test_push_by_the_failed_session_keeps_its_count(
    workspace, monkeypatch, clock, pr_gh, by, expected
):
    assert _runs(workspace, monkeypatch, pr_gh, by) == expected


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_own_push_does_not_extend_the_week(workspace, monkeypatch, clock, pr_gh):
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at="2026-12-31T09:00:00Z")
    run._unfinished.begin(run.check_pr_updates("o/r"))
    clock[0] += 6 * 24 * 3600
    pr_gh("bot", at="2026-12-31T09:10:00Z")
    assert run.check_pr_updates("o/r") == []
    clock[0] += 2 * 24 * 3600
    pr_gh("bot", at="2026-12-31T09:20:00Z")
    assert run._unfinished.begin(run.check_pr_updates("o/r")) == []


@pytest.mark.skipif(_JQ is None, reason="needs jq")
@pytest.mark.parametrize(
    "newer",
    [
        {
            "comments": [
                {"author": {"login": "reviewer"}, "body": "no", "createdAt": _LATER}
            ]
        },
        {"reviews": [{"author": {"login": "reviewer"}, "submittedAt": _LATER}]},
        {"inline": {"login": "reviewer", "body": "no", "createdAt": _LATER}},
    ],
    ids=["comment", "review", "inline-comment"],
)
def test_other_activity_after_the_push_is_new(workspace, monkeypatch, pr_gh, newer):
    """A comment, review or inline comment by somebody else still counts."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_PUSH)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, pushed=_PUSH, **newer)
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_head_commit_missing_from_the_list_is_new(workspace, monkeypatch, pr_gh):
    """gh lists at most 100 commits; a head it can't see is not known to be ours."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_PUSH)
    assert len(run.check_pr_updates("o/r")) == 1
    pr_gh("bot", at=_LATER, headRefOid="unlisted")
    assert len(run.check_pr_updates("o/r")) == 1


@pytest.mark.skipif(_JQ is None, reason="needs jq")
def test_ci_failure_after_own_push_is_still_found(workspace, monkeypatch, pr_gh):
    """Only an `update` is skipped; failing CI on the pushed head is new work."""
    run = _monitoring_run(workspace, monkeypatch, _FakeExecutor(ExecutionResult(75)))
    pr_gh("bot", at=_PUSH)
    assert run.should_post_comment("o/r", 5, "update")
    pr_gh("bot", at=_LATER)
    assert run.should_post_comment("o/r", 5, "ci_failure")

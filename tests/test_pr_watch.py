"""Tests for scripts/github/pr-watch.py's unresolved-review-thread reporting.

GitHub is stubbed: no network.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "github" / "pr-watch.py"
)
spec = importlib.util.spec_from_file_location("pr_watch", MODULE_PATH)
if spec is None or spec.loader is None:
    pytest.skip(f"Could not load module from {MODULE_PATH}", allow_module_level=True)
pr_watch = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pr_watch
spec.loader.exec_module(pr_watch)


def thread_node(
    tid: str,
    login: str = "reviewer",
    typename: str = "User",
    resolved: bool = False,
    body: str = "a finding",
    db_id: int = 1,
    path: str = "src/x.py",
    line: int | None = 10,
    original_line: int | None = 10,
    outdated: bool = False,
) -> dict:
    return {
        "id": tid,
        "isResolved": resolved,
        "isOutdated": outdated,
        "path": path,
        "line": line,
        "originalLine": original_line,
        "comments": {
            "nodes": [
                {
                    "databaseId": db_id,
                    "author": {"__typename": typename, "login": login},
                    "body": body,
                    "url": f"https://github.com/o/r/pull/1#discussion_r{db_id}",
                }
            ]
        },
    }


def page(nodes: list[dict], cursor: str | None = None) -> dict:
    return {
        "repository": {
            "pullRequest": {
                "reviewThreads": {
                    "pageInfo": {
                        "hasNextPage": cursor is not None,
                        "endCursor": cursor,
                    },
                    "nodes": nodes,
                }
            }
        }
    }


class FakeGitHub:
    """Answers the REST paths snapshot() reads and the threads GraphQL query."""

    def __init__(
        self,
        pages: list[dict],
        login: str = "me",
        inline_by_poll: list[list[dict]] | None = None,
        pr_state: str = "open",
        errors: dict[str, list[Exception]] | None = None,
    ) -> None:
        self.pr_state = pr_state
        # path prefix -> exceptions the next GETs of it raise, in order
        self.errors = errors or {}
        self.gets: list[str] = []
        self.pages = pages
        self.login = login
        self.graphql_calls: list[dict[str, Any]] = []
        self.inline_by_poll = inline_by_poll or [[]]
        self.inline_polls = 0

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        self.graphql_calls.append(variables)
        return self.pages[min(len(self.graphql_calls), len(self.pages)) - 1]

    def get(self, path: str) -> Any:
        self.gets.append(path)
        for prefix, errs in self.errors.items():
            if path.startswith(prefix) and errs:
                raise errs.pop(0)
        if path == "user":
            return {"login": self.login}
        if path.startswith("repos/o/r/pulls/"):
            return {
                "head": {"sha": "abcdef1234"},
                "state": self.pr_state,
                "merged": False,
            }
        raise AssertionError(f"unexpected GET {path}")

    def get_all(self, path: str, key: str | None = None) -> list[Any]:
        if path.startswith("repos/o/r/pulls/1/comments"):
            polls = self.inline_by_poll
            self.inline_polls += 1
            return polls[min(self.inline_polls, len(polls)) - 1]
        if path.endswith("/status"):
            return []
        if "check-runs" in path:
            return [
                {
                    "id": 1,
                    "name": "test",
                    "status": "completed",
                    "conclusion": "success",
                    "check_suite": {"id": 1},
                }
            ]
        return []


def test_excerpt_strips_html_and_collapses_whitespace() -> None:
    body = (
        '<!-- marker {"fp": "x", "line": 3} -->\n'
        "<details><summary>**P1**</summary>\n\n  Fix   this &amp; that\n</details>"
    )
    assert pr_watch.excerpt(body) == "**P1** Fix this & that"


def test_excerpt_keeps_bare_angle_brackets() -> None:
    body = "if count < limit then the -> arrow\n\nthen a <b>bold</b> end"
    out = pr_watch.excerpt(body)
    assert out == "if count < limit then the -> arrow then a bold end"


def test_excerpt_keeps_generic_and_unknown_tag_lookalikes() -> None:
    body = "`Vec<String>` and <think>note</think> but <details><b>kept</b></details>"
    assert pr_watch.excerpt(body) == "`Vec<String>` and <think>note</think> but kept"


@pytest.mark.parametrize(
    "type_name", ["Vec<I>", "Box<P>", "PhantomData<A>", "List<B>", "Foo<H1>"]
)
def test_excerpt_keeps_uppercase_generic_parameters(type_name: str) -> None:
    assert pr_watch.excerpt(f"`{type_name}` but <i>real markup</i>") == (
        f"`{type_name}` but real markup"
    )


def test_snapshot_live_lines_show_the_finding_not_the_html_marker() -> None:
    marker = "<!-- bob-ai-review sha=abc -->\n<details><summary>**P2** real finding</summary>"

    class Stub:
        def get(self, path: str) -> Any:
            return {"head": {"sha": "abcdef1234"}, "state": "open"}

        def get_all(self, path: str, key: str | None = None) -> list[Any]:
            if path.endswith("/issues/1/comments"):
                return [
                    {
                        "id": 7,
                        "updated_at": "t",
                        "user": {"login": "bot"},
                        "body": marker,
                        "html_url": "u",
                    }
                ]
            return []

    snap = pr_watch.snapshot(Stub(), "o/r", 1, set())
    assert snap["items"]["c7"]["text"] == "**P2** real finding"


def test_excerpt_truncates() -> None:
    out = pr_watch.excerpt("word " * 100)
    assert len(out) <= pr_watch.THREAD_TEXT
    assert out.endswith("...")
    assert pr_watch.excerpt(None) == ""


def test_unresolved_threads_pages_and_normalizes() -> None:
    gh = FakeGitHub(
        [
            page(
                [
                    thread_node("T1", login="greptile-apps", typename="Bot", db_id=11),
                    thread_node("T2", resolved=True, db_id=12),
                ],
                cursor="c1",
            ),
            page(
                [thread_node("T3", db_id=13, line=None, original_line=7, outdated=True)]
            ),
        ]
    )
    threads = pr_watch.unresolved_threads(gh, "o/r", 1)
    assert [t["id"] for t in threads] == ["T1", "T3"]
    # GraphQL bot logins lack the REST "[bot]" suffix that --ignore uses.
    assert threads[0]["login"] == "greptile-apps[bot]"
    assert threads[0]["key"] == "i11"
    assert threads[1]["line"] == 7 and threads[1]["outdated"]
    assert gh.graphql_calls[0]["after"] is None
    assert gh.graphql_calls[1]["after"] == "c1"


def test_thread_line_format() -> None:
    gh = FakeGitHub(
        [
            page(
                [
                    thread_node("T1", body="<b>Bug</b>  here", db_id=5),
                    thread_node(
                        "T2", db_id=6, line=None, original_line=3, outdated=True
                    ),
                ]
            )
        ]
    )
    t1, t2 = pr_watch.unresolved_threads(gh, "o/r", 1)
    assert (
        pr_watch.thread_line(t1)
        == "THREAD by reviewer [src/x.py:10]: Bug here  https://github.com/o/r/pull/1#discussion_r5"
    )
    assert "[src/x.py:3, outdated]" in pr_watch.thread_line(t2)


def test_report_threads_once_per_run() -> None:
    gh = FakeGitHub(
        [
            page([thread_node("T1")]),
            page([thread_node("T1"), thread_node("T2", db_id=2)]),
        ]
    )
    seen: set[str] = set()
    first = pr_watch.report_threads(
        pr_watch.unresolved_threads(gh, "o/r", 1), seen, set()
    )
    second = pr_watch.report_threads(
        pr_watch.unresolved_threads(gh, "o/r", 1), seen, set()
    )
    assert len(first) == 1 and "discussion_r1" in first[0]
    assert len(second) == 1 and "discussion_r2" in second[0]


def test_report_threads_ignore_and_live_inline() -> None:
    gh = FakeGitHub(
        [
            page(
                [
                    thread_node("T1", login="me", db_id=1),
                    thread_node("T2", db_id=2),
                    thread_node("T3", db_id=3),
                ]
            )
        ]
    )
    threads = pr_watch.unresolved_threads(gh, "o/r", 1)
    seen: set[str] = set()
    # T1 opened by an ignored login, T2 already reported live as INLINE.
    out = pr_watch.report_threads(threads, seen, {"me"}, {"i2"})
    assert len(out) == 1 and "discussion_r3" in out[0]
    # Skipped threads are marked seen, so a later sweep stays quiet about them.
    assert seen == {"T1", "T2", "T3"}


def run_main(monkeypatch: pytest.MonkeyPatch, gh: FakeGitHub, *args: str) -> int:
    monkeypatch.setattr(pr_watch, "GitHub", lambda: gh)
    monkeypatch.setattr(sys, "argv", ["pr-watch.py", "o/r#1", *args])
    return int(pr_watch.main())


def test_startup_lists_own_threads_and_once_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub(
        [
            page(
                [
                    thread_node("T1", login="me", db_id=1),
                    thread_node("T2", login="codecov", typename="Bot", db_id=2),
                ]
            )
        ]
    )
    assert run_main(monkeypatch, gh, "--once") == 0
    out = capsys.readouterr().out.splitlines()
    # Own unresolved thread is listed at start; codecov[bot] stays ignored.
    assert out[0].startswith("WATCH o/r#1 open;") and out[0].endswith(
        "1 unresolved thread"
    )
    assert out[1].startswith("THREAD by me [src/x.py:10]")
    assert len(out) == 2


def test_explicit_ignore_of_own_login_hides_startup_threads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([page([thread_node("T1", login="me", db_id=1)])])
    assert run_main(monkeypatch, gh, "--status", "--ignore", "me") == 0
    assert "THREAD" not in capsys.readouterr().out


def test_already_closed_pr_prints_state_to_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([page([])], pr_state="closed")
    assert run_main(monkeypatch, gh) == 0
    assert "STATE o/r#1 is already closed" in capsys.readouterr().out.splitlines()


def test_status_lists_threads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([page([thread_node("T1")])])
    assert run_main(monkeypatch, gh, "--status") == 0
    assert "  THREAD by reviewer [src/x.py:10]" in capsys.readouterr().out


def test_threads_off_makes_no_graphql_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([])
    assert run_main(monkeypatch, gh, "--status", "--threads-interval", "0") == 0
    assert gh.graphql_calls == []
    assert "THREAD" not in capsys.readouterr().out


def inline_comment(cid: int, login: str = "reviewer") -> dict:
    return {
        "id": cid,
        "user": {"login": login},
        "updated_at": "2026-01-01T00:00:00Z",
        "path": "src/x.py",
        "line": 10,
        "body": "a finding",
        "html_url": f"https://github.com/o/r/pull/1#discussion_r{cid}",
    }


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.now += s


def test_sweep_reports_new_and_raced_threads_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Start: comment 4 is already in the REST baseline but GraphQL does not list
    # its thread yet (the race). Poll 1: comment 5 arrives live as INLINE.
    gh = FakeGitHub(
        [
            page([]),
            page(
                [
                    thread_node("T4", db_id=4),
                    thread_node("T5", db_id=5),
                    thread_node("T6", login="me", db_id=6),
                ]
            ),
            page([thread_node("T4", db_id=4), thread_node("T5", db_id=5)]),
        ],
        inline_by_poll=[
            [inline_comment(4)],
            [inline_comment(4), inline_comment(5)],
        ],
    )
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    rc = run_main(
        monkeypatch,
        gh,
        "--interval",
        "20",
        "--threads-interval",
        "20",
        "--timeout",
        "40",
    )
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("INLINE new by reviewer") and "discussion_r5" in out[0]
    # T4 raced the baseline: reported. T5 was just reported as INLINE and T6 is
    # our own thread opened mid-watch: both quiet. The second sweep adds nothing.
    assert [line.rsplit("#", 1)[-1] for line in out[1:-1]] == ["discussion_r4"]
    assert out[1].startswith("THREAD by reviewer")
    assert out[-1].startswith("TIMEOUT")
    assert len(gh.graphql_calls) == 3


def test_statuses_are_paginated_and_unknown_state_is_not_finished() -> None:
    per_page = pr_watch.PER_PAGE
    statuses = [{"context": f"ci/{i}", "state": "success"} for i in range(per_page)] + [
        {"context": "ci/late-fail", "state": "failure"},
        {"context": "ci/weird", "state": "queued"},
    ]

    class PagedGitHub:
        # Real page-walking get_all over a stubbed get: no token lookup.
        get_all = pr_watch.GitHub.get_all

        def get(self, path: str) -> Any:
            if path == "repos/o/r/pulls/1":
                return {"head": {"sha": "abcdef1234"}, "state": "open"}
            if "/status?" in path:
                n = int(path.rsplit("page=", 1)[1])
                start = (n - 1) * per_page
                return {"statuses": statuses[start : start + per_page]}
            if "check-runs" in path:
                return {"check_runs": []}
            return []

    snap = pr_watch.snapshot(PagedGitHub(), "o/r", 1, set())
    assert len(snap["checks"]) == per_page + 2
    assert snap["checks"]["status/ci/late-fail"][1:] == ("failure", True)
    assert snap["checks"]["status/ci/weird"][1:] == ("queued", False)
    assert pr_watch.has_failure(snap)
    assert not pr_watch.all_done(snap)


def snap(items: dict | None = None, checks: dict | None = None) -> dict:
    return {
        "state": "open",
        "sha": "abcdef1",
        "items": items or {},
        "checks": checks or {},
        "check_ids": {},
    }


def comment_item(text: str, updated: str = "t1", n: int = 1) -> dict:
    return {
        "kind": "COMMENT",
        "login": "bob",
        "updated": updated,
        "where": "",
        "text": text,
        "url": f"https://github.com/o/r/pull/1#issuecomment-{n}",
    }


@pytest.mark.parametrize(
    "text",
    ["@greptileai review", "@TimeToBuildBob review", "  @coderabbitai full review "],
)
def test_review_trigger_comments_are_not_reported(text: str) -> None:
    new = snap({"c1": comment_item(text)})
    assert pr_watch.events(snap(), new) == []
    # An edit of the trigger (the helper re-uses its comment) stays quiet too.
    edited = snap({"c1": comment_item(text, updated="t2")})
    assert pr_watch.events(new, edited) == []


def test_a_comment_that_says_more_than_the_trigger_is_reported() -> None:
    text = "@greptileai review: the P1 on line 113 is fixed in 5eede41, please re-check"
    out = pr_watch.events(snap(), snap({"c1": comment_item(text)}))
    assert len(out) == 1 and out[0].startswith("COMMENT new by bob")


def test_ci_failures_collapse_into_one_line_and_cancellations_stay_apart() -> None:
    running = {f"run/1/j{i}": (f"j{i}", "in_progress", False) for i in range(7)}
    done = {
        "run/1/j0": ("j0", "failure", True),
        "run/1/j1": ("j1", "timed_out", True),
        **{f"run/1/j{i}": (f"j{i}", "failure", True) for i in range(2, 5)},
        "run/1/j5": ("j5", "cancelled", True),
        "run/1/j6": ("j6", "cancelled", True),
    }
    out = pr_watch.events(snap(checks=running), snap(checks=done))
    assert out == [
        "CI-FAIL j0=failure, j1=timed_out, j2=failure, j3=failure (+1 more) on abcdef1",
        "CI-CANCELLED 2 check(s) on abcdef1",
    ]


def test_single_ci_failure_keeps_the_old_line_format() -> None:
    old = snap(checks={"run/1/test": ("test", "in_progress", False)})
    new = snap(checks={"run/1/test": ("test", "failure", True)})
    assert pr_watch.events(old, new) == ["CI-FAIL test=failure on abcdef1"]


def test_coalesce_keeps_only_the_last_edit_of_a_comment() -> None:
    lines = [
        "COMMENT new by a: first  https://x/1",
        "PUSH head a -> b",
        "COMMENT edited by a: second  https://x/1",
        "INLINE new by b [f:1]: other  https://x/2",
    ]
    # Created in this batch, so the surviving line still says "new".
    assert pr_watch.coalesce(lines) == [
        "PUSH head a -> b",
        "COMMENT new by a: second  https://x/1",
        "INLINE new by b [f:1]: other  https://x/2",
    ]


def burst_run(
    monkeypatch: pytest.MonkeyPatch, polls: list[dict], *args: str
) -> list[str]:
    """Run main() over scripted snapshots; return each separate stdout write."""
    seq = iter([snap(), *polls])
    last = snap()

    def fake_snapshot(*_: Any) -> dict:
        nonlocal last
        last = next(seq, last)
        return dict(last, items=dict(last["items"]))

    writes: list[str] = []

    def fake_print(*parts: Any, file: Any = None, **_: Any) -> None:
        if file is None or file is sys.stdout:
            writes.append(" ".join(str(p) for p in parts))

    monkeypatch.setattr(pr_watch, "snapshot", fake_snapshot)
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    monkeypatch.setattr(pr_watch, "print", fake_print, raising=False)
    gh = FakeGitHub([page([])])
    run_main(monkeypatch, gh, "--threads-interval", "0", "--timeout", "120", *args)
    return [w for w in writes if not w.startswith("WATCH")]


def test_a_burst_over_several_polls_is_written_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = snap({"c1": comment_item("finding one", n=1)})
    two = snap({"c1": comment_item("finding one", n=1), "c2": comment_item("two", n=2)})
    writes = burst_run(monkeypatch, [one, two])
    assert writes[0].splitlines() == [
        "COMMENT new by bob: finding one  https://github.com/o/r/pull/1#issuecomment-1",
        "COMMENT new by bob: two  https://github.com/o/r/pull/1#issuecomment-2",
    ]
    assert writes[1].startswith("TIMEOUT") and len(writes) == 2


def test_settle_zero_writes_each_poll_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    one = snap({"c1": comment_item("finding one", n=1)})
    two = snap({"c1": comment_item("finding one", n=1), "c2": comment_item("two", n=2)})
    writes = burst_run(monkeypatch, [one, two], "--settle", "0")
    assert [len(w.splitlines()) for w in writes[:2]] == [1, 1]


def test_settle_max_flushes_a_batch_that_never_goes_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A new comment on every poll: the batch is written once it is 30 s old.
    polls = [
        snap({f"c{j}": comment_item(f"n{j}", n=j) for j in range(1, i + 1)})
        for i in range(1, 9)
    ]
    writes = burst_run(monkeypatch, polls, "--settle-max", "30")
    assert len(writes[0].splitlines()) == 4  # polls at +20, +30, +40, +50


def test_coalesce_sums_cancellations_per_pr_head() -> None:
    lines = [
        "o/r#1 CI-CANCELLED 10 check(s) on abc1234",
        "o/r#2 CI-CANCELLED 3 check(s) on def5678",
        "o/r#1 CI-CANCELLED 4 check(s) on abc1234",
    ]
    assert pr_watch.coalesce(lines) == [
        "o/r#2 CI-CANCELLED 3 check(s) on def5678",
        "o/r#1 CI-CANCELLED 14 check(s) on abc1234",
    ]


def test_ci_summary_counts_cancellations_and_caps_names() -> None:
    checks = {f"run/1/b{i}": (f"b{i}", "failure", True) for i in range(6)}
    checks |= {f"run/1/c{i}": (f"c{i}", "cancelled", True) for i in range(9)}
    out = pr_watch.ci_summary(snap(checks=checks))
    assert out == (
        "15 checks on abcdef1; not ok: b0=failure, b1=failure, b2=failure, "
        "b3=failure (+2 more); 9 cancelled"
    )
    only_cancelled = {f"run/1/c{i}": (f"c{i}", "cancelled", True) for i in range(3)}
    assert pr_watch.ci_summary(snap(checks=only_cancelled)) == (
        "3 checks on abcdef1; 3 cancelled"
    )


def test_cancelled_checks_are_not_a_failure_to_wake_on() -> None:
    cancelled = snap(checks={"run/1/a": ("a", "cancelled", True)})
    assert not pr_watch.has_failure(cancelled)
    failed = snap(checks={"run/1/a": ("a", "failure", True)})
    assert pr_watch.has_failure(failed)


@pytest.mark.parametrize(
    "text",
    [
        "@TimeToBuildBob fix",
        "@TimeToBuildBob fix the flaky test please",
        "@claude explain",
    ],
)
def test_agent_commands_are_reported(text: str) -> None:
    out = pr_watch.events(snap(), snap({"c1": comment_item(text)}))
    assert len(out) == 1 and out[0].startswith("COMMENT new by bob")


def test_coalesce_keeps_new_for_a_comment_created_and_edited_in_one_batch() -> None:
    lines = [
        "COMMENT new by a: draft  https://x/1",
        "COMMENT edited by a: final  https://x/1",
    ]
    assert pr_watch.coalesce(lines) == ["COMMENT new by a: final  https://x/1"]


def test_coalesce_ignores_new_by_inside_an_excerpt() -> None:
    lines = [
        "COMMENT edited by a: see the new by-law  https://x/1",
        "COMMENT edited by a: final  https://x/1",
    ]
    assert pr_watch.coalesce(lines) == ["COMMENT edited by a: final  https://x/1"]


def test_coalesce_keeps_new_with_a_repo_tag() -> None:
    lines = [
        "o/r#1 INLINE new by a [f:1]: draft  https://x/9",
        "o/r#1 INLINE edited by a [f:1]: final  https://x/9",
    ]
    assert pr_watch.coalesce(lines) == [
        "o/r#1 INLINE new by a [f:1]: final  https://x/9"
    ]


# --- issues -------------------------------------------------------------------


def http_404(path: str) -> Exception:
    import urllib.error

    return urllib.error.HTTPError(path, 404, "Not Found", {}, None)  # type: ignore[arg-type]


def linked_event(
    num: int, actor: str = "bob", state: str = "open", merged: bool = False
) -> dict:
    return {
        "event": "cross-referenced",
        "actor": {"login": actor},
        "source": {
            "issue": {
                "number": num,
                "title": f"fix {num}",
                "state": state,
                "html_url": f"https://github.com/o/r/pull/{num}",
                "repository": {"full_name": "o/r"},
                "pull_request": {
                    "merged_at": "2026-01-01T00:00:00Z" if merged else None
                },
            }
        },
    }


class FakeIssueGitHub:
    """An issue: pulls/N 404s; comments and timeline change per poll."""

    def __init__(self, polls: list[dict], login: str = "me") -> None:
        self.polls = polls  # each: {"state", "reason", "comments", "timeline"}
        self.login = login
        self.n = 0
        self.paths: list[str] = []
        self.graphql_calls: list[Any] = []

    def cur(self) -> dict:
        return self.polls[min(self.n, len(self.polls)) - 1]

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        self.graphql_calls.append(variables)
        raise AssertionError("no review-thread queries for an issue")

    def get(self, path: str) -> Any:
        self.paths.append(path)
        if path == "user":
            return {"login": self.login}
        if path.startswith("repos/o/r/pulls/"):
            raise http_404(path)
        if path == "repos/o/r/issues/1":
            self.n += 1
            p = self.cur()
            return {"state": p.get("state", "open"), "state_reason": p.get("reason")}
        raise AssertionError(f"unexpected GET {path}")

    def get_all(self, path: str, key: str | None = None) -> list[Any]:
        self.paths.append(path)
        p = self.cur()
        if path.startswith("repos/o/r/issues/1/comments"):
            return list(p.get("comments", []))
        if path.startswith("repos/o/r/issues/1/timeline"):
            return list(p.get("timeline", []))
        raise AssertionError(f"unexpected list GET {path}")


def issue_comment(n: int, login: str = "bob", body: str = "on it") -> dict:
    return {
        "id": n,
        "user": {"login": login},
        "updated_at": f"t{n}",
        "body": body,
        "html_url": f"https://github.com/o/r/issues/1#issuecomment-{n}",
    }


def run_issue(monkeypatch: pytest.MonkeyPatch, gh: FakeIssueGitHub, *args: str) -> int:
    monkeypatch.setattr(pr_watch, "GitHub", lambda: gh)
    monkeypatch.setattr(pr_watch.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        sys, "argv", ["pr-watch.py", "https://github.com/o/r/issues/1", *args]
    )
    return int(pr_watch.main())


def test_issue_url_is_watched_as_an_issue_without_ci_or_threads(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeIssueGitHub(
        [{"comments": [issue_comment(1)], "timeline": [linked_event(5)]}]
    )
    assert run_issue(monkeypatch, gh, "--status") == 0
    out = capsys.readouterr().out
    assert "WATCH o/r#1 issue open; 1 comments, 1 linked PRs so far" in out
    assert "  LINKED-PR o/r#5 open by bob: fix 5" in out
    assert gh.graphql_calls == []
    assert not any("check-runs" in p or "/status" in p for p in gh.paths)


def test_issue_reports_comments_linked_prs_and_close(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Startup reads the issue twice (ref_kind, then the baseline snapshot).
    gh = FakeIssueGitHub(
        [
            {},
            {},
            {"comments": [issue_comment(1)], "timeline": [linked_event(5)]},
            {
                "comments": [issue_comment(1)],
                "timeline": [linked_event(5, merged=True, state="closed")],
            },
            {
                "state": "closed",
                "reason": "completed",
                "comments": [issue_comment(1)],
                "timeline": [linked_event(5, merged=True, state="closed")],
            },
        ]
    )
    assert run_issue(monkeypatch, gh, "--settle", "0") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "COMMENT new by bob: on it  https://github.com/o/r/issues/1#issuecomment-1",
        "LINKED-PR o/r#5 open by bob: fix 5  https://github.com/o/r/pull/5",
        "LINKED-PR o/r#5 is now merged: fix 5  https://github.com/o/r/pull/5",
        "STATE issue is now closed (completed)",
    ]


def test_own_linked_pr_is_quiet_until_it_changes_state() -> None:
    gh = FakeIssueGitHub([{"timeline": [linked_event(7, actor="me")]}])
    gh.n = 0
    first = pr_watch.issue_snapshot(gh, "o/r", 1, {"me"})
    empty = {**first, "items": {}}
    assert pr_watch.events(empty, first) == []
    gh.polls = [{"timeline": [linked_event(7, actor="me", state="closed")]}]
    later = pr_watch.issue_snapshot(gh, "o/r", 1, {"me"})
    assert pr_watch.events(first, later) == [
        "LINKED-PR o/r#7 is now closed: fix 7  https://github.com/o/r/pull/7"
    ]


def test_already_closed_issue_prints_state_to_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeIssueGitHub([{"state": "closed", "reason": "not_planned"}])
    assert run_issue(monkeypatch, gh) == 0
    assert "STATE o/r#1 is already closed (not_planned)" in capsys.readouterr().out


def test_coalesce_keeps_a_linked_pr_under_every_watched_issue() -> None:
    url = "https://github.com/o/r/pull/5"
    lines = [
        f"o/r#1 LINKED-PR o/r#5 is now merged: fix 5  {url}",
        f"o/r#2 LINKED-PR o/r#5 is now merged: fix 5  {url}",
    ]
    assert pr_watch.coalesce(lines) == lines


def test_coalesce_keeps_link_and_merge_in_one_batch() -> None:
    url = "https://github.com/o/r/pull/5"
    lines = [
        f"LINKED-PR o/r#5 open by bob: fix 5  {url}",
        f"LINKED-PR o/r#5 is now merged: fix 5  {url}",
    ]
    assert pr_watch.coalesce(lines) == lines


def test_own_later_mention_does_not_hide_someone_elses_linked_pr() -> None:
    gh = FakeIssueGitHub(
        [{"timeline": [linked_event(5, actor="bob"), linked_event(5, actor="me")]}]
    )
    snap_ = pr_watch.issue_snapshot(gh, "o/r", 1, {"me"})
    assert pr_watch.events({**snap_, "items": {}}, snap_) == [
        "LINKED-PR o/r#5 open by bob: fix 5  https://github.com/o/r/pull/5"
    ]
    gh.polls = [
        {"timeline": [linked_event(5, actor="me"), linked_event(5, actor="bob")]}
    ]
    snap_ = pr_watch.issue_snapshot(gh, "o/r", 1, {"me"})
    assert pr_watch.events({**snap_, "items": {}}, snap_) == [
        "LINKED-PR o/r#5 open by bob: fix 5  https://github.com/o/r/pull/5"
    ]


@pytest.mark.parametrize("merged,state", [(True, "merged"), (False, "closed")])
def test_own_link_first_seen_already_ended_is_reported(
    merged: bool, state: str
) -> None:
    gh = FakeIssueGitHub(
        [{"timeline": [linked_event(7, actor="me", state="closed", merged=merged)]}]
    )
    snap_ = pr_watch.issue_snapshot(gh, "o/r", 1, {"me"})
    assert pr_watch.events({**snap_, "items": {}}, snap_) == [
        f"LINKED-PR o/r#7 is now {state}: fix 7  https://github.com/o/r/pull/7"
    ]


# --- startup retries ------------------------------------------------------------


def http_error(code: int, headers: dict | None = None) -> Exception:
    import urllib.error

    return urllib.error.HTTPError(
        "https://api.github.com/x",
        code,
        "Service Unavailable" if code == 503 else "err",
        headers or {},  # type: ignore[arg-type]
        None,
    )


def retry_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "retrying in" in line]


@pytest.mark.parametrize("n", [1, 2])
def test_startup_retries_a_503_then_watches(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], n: int
) -> None:
    gh = FakeGitHub(
        [page([])], errors={"repos/o/r/pulls/1": [http_error(503) for _ in range(n)]}
    )
    clock = FakeClock()
    monkeypatch.setattr(pr_watch, "time", clock)
    rc = run_main(monkeypatch, gh, "--threads-interval", "0", "--timeout", "200")
    assert rc == 0
    cap = capsys.readouterr()
    # Retries only on stderr: stdout holds nothing but the normal end of the watch.
    assert cap.out.splitlines() == ["TIMEOUT after 200s"]
    retries = retry_lines(cap.err)
    assert len(retries) == n
    assert retries[0] == (
        "o/r#1 failed (1/5), retrying in 10s: HTTP Error 503: Service Unavailable"
    )
    assert "WATCH o/r#1 open" in cap.err


def test_startup_retries_network_errors_and_user_5xx(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import http.client
    import urllib.error

    gh = FakeGitHub(
        [page([])],
        errors={
            "user": [http_error(502)],
            "repos/o/r/pulls/1": [
                urllib.error.URLError("boom"),
                TimeoutError("slow"),
                http.client.IncompleteRead(b'{"head'),
            ],
        },
    )
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    assert run_main(monkeypatch, gh, "--status") == 0
    cap = capsys.readouterr()
    assert cap.out.startswith("WATCH o/r#1 open")
    assert [line.split(" (")[0] for line in retry_lines(cap.err)] == [
        "reading the user failed",
        "o/r#1 failed",
        "o/r#1 failed",
        "o/r#1 failed",
    ]


@pytest.mark.parametrize("code", [401, 404])
def test_startup_401_404_is_fatal_at_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    gh = FakeGitHub([page([])], errors={"repos/o/r/pulls/1": [http_error(code)]})
    if code == 404:
        # A 404 on pulls means "try it as an issue"; that 404s too.
        gh.errors["repos/o/r/issues/1"] = [http_error(404)]
    clock = FakeClock()
    monkeypatch.setattr(pr_watch, "time", clock)
    assert run_main(monkeypatch, gh) == 1
    cap = capsys.readouterr()
    assert cap.out.startswith(f"ERROR can't watch o/r#1: HTTP Error {code}")
    assert retry_lines(cap.err) == []
    assert clock.now == 1000.0


def test_startup_401_on_user_is_fatal_at_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([page([])], errors={"user": [http_error(401)]})
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    assert run_main(monkeypatch, gh) == 1
    cap = capsys.readouterr()
    assert cap.out.startswith("ERROR can't read the authenticated user: HTTP Error 401")
    assert retry_lines(cap.err) == []


def test_startup_non_http_error_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub([page([])], errors={"repos/o/r/pulls/1": [KeyError("head")]})
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    assert run_main(monkeypatch, gh) == 1
    cap = capsys.readouterr()
    assert cap.out.startswith("ERROR can't watch o/r#1:")
    assert retry_lines(cap.err) == []
    assert gh.gets.count("repos/o/r/pulls/1") == 1


def test_startup_retries_stop_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub(
        [page([])], errors={"repos/o/r/pulls/1": [http_error(503) for _ in range(10)]}
    )
    clock = FakeClock()
    monkeypatch.setattr(pr_watch, "time", clock)
    assert run_main(monkeypatch, gh, "--timeout", "25") == 1
    cap = capsys.readouterr()
    # Pauses of 10 s and then the 15 s left; the try at the deadline is the last.
    assert [line.split("retrying in ")[1][:3] for line in retry_lines(cap.err)] == [
        "10s",
        "15s",
    ]
    assert clock.now == 1025.0
    assert cap.out.startswith("ERROR can't watch o/r#1: HTTP Error 503")


def test_startup_retries_stop_after_max_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A 5xx carrying rate-limit headers is still a server error: bounded retries,
    # not a wait until the (hour-away) quota reset.
    headers = {"Retry-After": "3600", "X-RateLimit-Remaining": "0"}
    gh = FakeGitHub(
        [page([])],
        errors={"repos/o/r/pulls/1": [http_error(503, headers) for _ in range(10)]},
    )
    clock = FakeClock()
    monkeypatch.setattr(pr_watch, "time", clock)
    assert run_main(monkeypatch, gh) == 1
    cap = capsys.readouterr()
    assert len(retry_lines(cap.err)) == pr_watch.MAX_FAILURES - 1
    assert clock.now == 1000.0 + 10 + 20 + 40 + 60
    assert cap.out.splitlines() == [
        "ERROR can't watch o/r#1: HTTP Error 503: Service Unavailable"
    ]


def test_startup_rate_limit_with_zero_retry_after_does_not_spin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub(
        [page([])],
        errors={"repos/o/r/pulls/1": [http_error(429, {"Retry-After": "0"})] * 3},
    )
    clock = FakeClock()
    monkeypatch.setattr(pr_watch, "time", clock)
    assert run_main(monkeypatch, gh, "--status") == 0
    cap = capsys.readouterr()
    # Rate-limit waits are not counted as failures, so each must take time.
    assert cap.err.count("rate limited; waiting 1s") == 3
    assert clock.now == 1003.0
    assert cap.out.startswith("WATCH o/r#1 open")


def test_rate_limit_wait_retry_after_http_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FakeClock starts at 1000.0 (1970-01-01 00:16:40 GMT); 00:17:20 GMT is 40s later.
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    err = http_error(429, {"Retry-After": "Thu, 01 Jan 1970 00:17:20 GMT"})
    assert pr_watch.rate_limit_wait(err) == 40.0


def test_rate_limit_wait_retry_after_past_http_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    err = http_error(429, {"Retry-After": "Thu, 01 Jan 1970 00:16:00 GMT"})
    assert pr_watch.rate_limit_wait(err) == 0.0


def test_rate_limit_wait_retry_after_invalid_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pr_watch, "time", FakeClock())
    err_with_reset = http_error(
        403,
        {
            "Retry-After": "not-a-date",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1030",
        },
    )
    assert pr_watch.rate_limit_wait(err_with_reset) == 31.0

    err_429 = http_error(429, {"Retry-After": "not-a-date"})
    assert pr_watch.rate_limit_wait(err_429) == 60.0

    err_bad_reset = http_error(
        429,
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "not-a-timestamp"},
    )
    assert pr_watch.rate_limit_wait(err_bad_reset) == 60.0

"""Peer-host contract for writer.review_main and ``python -m gptme_review.review`` (writer-port 3c)."""

from __future__ import annotations

import argparse
import json
import subprocess
from types import SimpleNamespace

import pytest
from gptme_review import review as review_cli
from gptme_review import sweep_outcome as outcome
from gptme_review import writer
from gptme_review.core import ReviewDeadline, ReviewError
from gptme_review.sweep import sweep_identity

DIFF = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,3 @@
 def f():
-    return 1
+    return 2
+# done
"""


def _peer_io(calls: list, *, pr_state: str = "OPEN"):
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))

    def gh_json(cmd, *a, **kw):
        calls.append(("gh_json", tuple(cmd)))
        if cmd[:2] == ["pr", "view"]:
            return {
                "headRefOid": "a" * 40,
                "state": pr_state,
                "title": "fix: return 2",
                "body": "",
            }
        if cmd[:1] == ["api"] and cmd[1].endswith("/comments"):
            # Marker read (gh api --paginate --slurp): no existing comments.
            return []
        if cmd[:1] == ["api"] and cmd[1].startswith("repos/") and "/" in cmd[1][6:]:
            return {"private": False, "visibility": "public"}
        return None

    def run(cmd, **kw):
        calls.append(("run", tuple(cmd)))
        out = DIFF if cmd[:3] == ["gh", "pr", "diff"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    io.gh_json = gh_json
    io.gh_paginated_list = lambda cmd, *a, **kw: []
    io.run = run
    return io


def _peer(calls: list, *, pr_state: str = "OPEN"):
    return writer.bind_io(_peer_io(calls, pr_state=pr_state))


def test_peer_plan_only_runs_without_brain_names(capsys):
    calls: list = []
    w = _peer(calls)
    rc = w.review_main(["alice/repo", "7", "--plan-only"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "single prompt" in out or "shard" in out
    assert any(c[0] == "run" and c[1][:3] == ("gh", "pr", "diff") for c in calls)


def test_peer_skips_closed_pr(capsys):
    w = _peer([], pr_state="CLOSED")
    assert w.review_main(["alice/repo", "7"]) == 0
    assert "is CLOSED" in capsys.readouterr().out


def test_peer_plan_only_does_not_record_an_unreviewable_diff(capsys):
    """--plan-only promises nothing is posted; an unreviewable diff must not PATCH/POST."""
    calls: list = []
    io = _peer_io(calls)

    def run(cmd, **kw):
        calls.append(("run", tuple(cmd)))
        if cmd[:3] == ["gh", "pr", "diff"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="too_large")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    io.run = run
    io.fetch_pr_diff_via_files_api = lambda *a, **kw: ""
    rc = writer.bind_io(io).review_main(["alice/repo", "7", "--plan-only"])
    assert rc == 2
    assert "would record" in capsys.readouterr().out
    writes = [
        c[1]
        for c in calls
        if c[0] == "run"
        and tuple(c[1][:2]) == ("gh", "api")
        and any(a in ("-f", "-F", "--input", "--method", "-X") for a in c[1])
    ]
    assert writes == []


def test_peer_refuses_the_subscription_engine(capsys):
    # Admit the subscription route deterministically so this pins the PEER's own
    # refusal (configure_subscription_plan), not an upstream routing message that
    # this package does not own.
    calls: list = []
    io = _peer_io(calls)
    admitted = SimpleNamespace(engine="subscription", reviewers=["x"], skipped=[])
    io.routing = SimpleNamespace(resolve_route=lambda repo, **kw: admitted)
    w = writer.bind_io(io)
    rc = w.review_main(["alice/repo", "7", "--engine", "subscription", "--plan-only"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "host that implements it" in err
    assert not any(c[0] == "run" and c[1][:3] == ("gh", "pr", "diff") for c in calls)


def test_subscription_hook_must_set_panel_reviewers(capsys):
    """A hook that only returns the plan dict gets a clear error before any review,
    not an AttributeError on args.panel_reviewers after the diff is fetched."""
    calls: list = []
    io = _peer_io(calls)
    admitted = SimpleNamespace(engine="subscription", reviewers=["x"], skipped=[])
    io.routing = SimpleNamespace(resolve_route=lambda repo, **kw: admitted)
    io.configure_subscription_plan = lambda args: {
        "reviewers": ["x"],
        "requested_passes": 1,
        "requested_min_agreement": 1,
    }
    rc = writer.bind_io(io).review_main(["alice/repo", "7", "--engine", "subscription"])
    assert rc == 2
    assert "args.panel_reviewers" in capsys.readouterr().err
    assert not any(c[0] == "run" and c[1][:3] == ("gh", "pr", "diff") for c in calls)


def test_peer_agent_engine_fails_closed_without_posting(capsys):
    calls: list = []
    w = _peer(calls)
    rc = w.review_main(["alice/repo", "7", "--engine", "agent", "--passes", "1"])
    assert rc == 2
    assert "host that implements it" in capsys.readouterr().err
    # Every writer publication goes through `gh api` with a write body
    # (`-f`/`-F` field, `--input`) or an explicit `--method`.
    writes = [
        c[1]
        for c in calls
        if c[0] == "run"
        and tuple(c[1][:2]) == ("gh", "api")
        and any(a in ("-f", "-F", "--input", "--method", "-X") for a in c[1])
    ]
    assert writes == []


def test_peer_agent_engine_refuses_before_any_checkout(capsys):
    """An explicit --model must not let the peer reach prepare_agent_checkout."""
    calls: list = []
    io = _peer_io(calls)

    def prepare(*a, **kw):  # pragma: no cover - must never run
        raise AssertionError("peer must not prepare an agent checkout")

    io.prepare_agent_checkout = prepare
    rc = writer.bind_io(io).review_main(
        ["alice/repo", "7", "--engine", "agent", "--model", "x/y"]
    )
    assert rc == 2
    assert "host that implements it" in capsys.readouterr().err
    assert not any(c[0] == "run" and c[1][:2] == ("gh", "repo") for c in calls)


def test_peer_defaults_refuse_instead_of_guessing():
    with pytest.raises(ReviewError):
        writer.pick_model(None, "agent")
    with pytest.raises(ReviewError):
        writer.pick_model("x/y", "agent")
    assert writer.pick_model("x/y", "llm") == ("x/y", "explicit --model")
    assert writer.pick_model(None, "llm")[0] == writer.DEFAULT_MODEL
    assert writer.shard_review_key_remaining() is None
    writer.maybe_start_shadow(1, a=2)  # no-op without a host hook
    with pytest.raises(ReviewError):
        writer.run_agent_engine()
    with pytest.raises(ReviewError):
        writer.configure_subscription_plan(argparse.Namespace())


def test_omitted_host_resolves_the_bound_writer_host():
    seen = []

    class Host(writer.DefaultWriterHost):
        def extra_static_checks(self, diff, touched_files):
            seen.append("host")
            return []

    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"), Host())
    io.gh_json = lambda *a, **kw: None
    io.run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "")
    w = writer.bind_io(io)
    w.static_preflight_findings(
        repo="alice/repo",
        number=7,
        pr_title="feat: x",
        pr_body="",
        diff=DIFF,
        touched_files={"app.py"},
    )
    assert seen == ["host"]


def test_host_namespace_wins_over_peer_defaults(capsys):
    """A host's names (Bob's routing, engines, ledgers) beat the peer defaults."""
    calls: list = []
    w = _peer(calls)
    io = w.review_main.__globals__["_io"]._ns
    routed = []

    def resolve_route(repo, **kwargs):
        routed.append((repo, kwargs["engine"]))
        raise ReviewError("host route refused")

    io.routing = argparse.Namespace(resolve_route=resolve_route)
    assert w.review_main(["alice/repo", "7", "--plan-only"]) == 2
    assert routed == [("alice/repo", "auto")]
    assert "host route refused" in capsys.readouterr().err


def test_cli_defers_on_unreadable_marker_comment(monkeypatch, capsys, tmp_path):
    """An unreadable-comments ReviewError defers (spends nothing), not exit 2.

    A refused read would look like "never reviewed" and spend a review on a PR
    that may already be reviewed at head. The pipeline defers instead of
    publishing (matching Bob's host, bob#1816).
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    base = _peer_io([])

    def boom(*a, **k):
        raise ReviewError("cannot read comments")

    base.find_marker_comment = boom
    monkeypatch.setattr(writer, "default_io", lambda identity, host=None: base)
    monkeypatch.setenv(review_cli.LOGIN_ENV, "alice-agent")
    monkeypatch.setenv(review_cli.NAMESPACE_ENV, "alice-ai-review")
    rc = review_cli.main(["alice/repo", "7"])
    assert rc == 75
    assert "cannot read comments" in capsys.readouterr().err


def test_unreadable_pr_defers_without_spending(capsys):
    """A refused PR read (quota breaker, 403, timeout) defers like a refused marker read."""
    calls: list = []
    io = _peer_io(calls)

    def refused_read(cmd, *a, **kw):
        calls.append(("gh_json", tuple(cmd)))
        return None

    io.gh_json = refused_read
    rc = writer.bind_io(io).review_main(["alice/repo", "7"])
    err = capsys.readouterr().err
    assert outcome.is_deferred_review(rc, err), (rc, err)
    assert "cannot read alice/repo#7" in err
    assert outcome.is_unreadable_review(err)
    assert len(calls) == 1
    assert calls[0][0] == "gh_json"
    assert calls[0][1][:5] == ("pr", "view", "7", "--repo", "alice/repo")


def test_cli_records_a_planned_deferral_as_completed(monkeypatch, tmp_path):
    """EXIT_DEFERRED spends nothing; the lifecycle ledger must not log a failure."""
    ledger = tmp_path / "lifecycle.jsonl"
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(ledger))
    monkeypatch.setenv(review_cli.LOGIN_ENV, "alice-agent")
    monkeypatch.setenv(review_cli.NAMESPACE_ENV, "alice-ai-review")
    bound = SimpleNamespace(review_main=lambda argv, description=None: 75)
    monkeypatch.setattr(writer, "bind_io", lambda io: bound)
    monkeypatch.setattr(
        writer, "default_io", lambda identity, host=None: SimpleNamespace()
    )
    assert review_cli.main(["alice/repo", "7"]) == 75
    rows = [json.loads(line) for line in ledger.read_text().splitlines() if line]
    terminal = [r for r in rows if r.get("event") == "terminal"]
    assert terminal and terminal[-1]["status"] == "completed"
    assert terminal[-1]["exit_code"] == 75


def test_bound_review_main_resolves_cast():
    """The clone's globals are writer's; ``cast`` must be imported there too."""
    bound = _peer([])
    assert "cast" in bound.review_main.__globals__


def test_peer_inline_markers_derive_from_the_namespace():
    """A custom namespace without INLINE_* still renders the same markers."""
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    marker, fp = io.INLINE_FINDING_MARKER, io.INLINE_FP_PREFIX
    del io.INLINE_FINDING_MARKER, io.INLINE_FP_PREFIX
    bound = writer.bind_io(io)
    assert bound.inline_finding_marker() == marker
    assert f"<!-- {io.MARKER_NAMESPACE}-fp " == fp


def test_cli_records_an_argparse_exit(monkeypatch, tmp_path):
    ledger = tmp_path / "lifecycle.jsonl"
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(ledger))
    monkeypatch.setenv(review_cli.LOGIN_ENV, "alice-agent")
    monkeypatch.setenv(review_cli.NAMESPACE_ENV, "alice-ai-review")

    def refuse(argv, description=None):
        raise SystemExit(2)

    monkeypatch.setattr(
        writer, "bind_io", lambda io: SimpleNamespace(review_main=refuse)
    )
    monkeypatch.setattr(
        writer, "default_io", lambda identity, host=None: SimpleNamespace()
    )
    with pytest.raises(SystemExit):
        review_cli.main(["alice/repo", "7"])
    rows = [json.loads(line) for line in ledger.read_text().splitlines() if line]
    terminal = [r for r in rows if r.get("event") == "terminal"]
    assert terminal and terminal[-1]["status"] == "failed"
    assert terminal[-1]["exit_code"] == 2


def test_cli_requires_an_explicit_identity(monkeypatch, capsys):
    monkeypatch.delenv(review_cli.LOGIN_ENV, raising=False)
    monkeypatch.delenv(review_cli.NAMESPACE_ENV, raising=False)
    assert review_cli.main(["alice/repo", "7"]) == 2
    assert "no default reviewer identity" in capsys.readouterr().err


def test_cli_rejects_a_malformed_identity(monkeypatch, capsys):
    monkeypatch.setenv(review_cli.LOGIN_ENV, "alice-agent")
    monkeypatch.setenv(review_cli.NAMESPACE_ENV, "Not A Slug")
    assert review_cli.main(["alice/repo", "7"]) == 2
    assert "marker_prefix" in capsys.readouterr().err


def _e2e_io(calls, *, findings, usage=None, raise_error=None):
    """A peer io driving review_main from the model call through to publish."""
    io = _peer_io(calls)

    def gh_json(cmd, *a, **kw):
        calls.append(("gh_json", tuple(cmd)))
        if cmd[:2] == ["pr", "view"]:
            return {
                "headRefOid": "a" * 40,
                "state": "OPEN",
                "title": "fix: return 2",
                "body": "",
                "author": {"login": "alice-agent"},
            }
        if cmd[:1] == ["api"] and cmd[1].endswith("/comments"):
            # Marker read (gh api --paginate --slurp): no existing comments.
            return []
        return None

    def run(cmd, **kw):
        calls.append(("run", tuple(cmd)))
        if cmd[:3] == ["gh", "pr", "diff"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=DIFF, stderr="")
        # Publish mutations: the provisional marker POST returns an id, the
        # rest succeed silently.
        if cmd[:3] == ["gh", "api", "repos/alice/repo/issues/7/comments"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="123\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    io.gh_json = gh_json
    io.run = run
    io.gh_paginated_list = lambda cmd, *a, **kw: []

    def llm_review_call(*a, **kw):
        if raise_error is not None:
            raise raise_error
        return findings, usage or {"passes": 1, "min_agreement": 1}

    io.llm_review_call = llm_review_call
    io.preload_files = lambda args, pr, ranked: (
        {"app.py": "def f():\n    return 2\n# done\n"},
        {"app.py"},
        {"files_in_diff": 1, "files_preloaded": 1, "files_truncated": 0},
    )
    io.fetch_submodule_context = lambda *a, **kw: ""
    io.maybe_start_shadow = lambda *a, **kw: None
    io.fetch_review_threads = lambda *a, **kw: []
    io.fetch_review_comments = lambda *a, **kw: []
    # Self-contained review key. Without one, review_main returns 2 before the
    # model call ("OPENROUTER_API_KEY_REVIEW not found"), so the test would pass
    # locally only because the host environment happens to carry a key and fail
    # in CI — and the model-failure test would pass for the wrong reason.
    io.review_key = lambda: "sk-or-v1-test"
    io.WRITER_HOST = SimpleNamespace(
        overlap=lambda diff, repo: None,
        overlap_note=lambda hit: "",
        overlap_finding=lambda hit: None,
        verify=lambda *a, **kw: ([], [], {}),
        log_run=lambda **kw: None,
        start_shadow=lambda *a, **kw: None,
        route_override=lambda args: None,
        extra_static_checks=lambda diff, touched: [],
        append_advisories=lambda *a, **kw: None,
    )
    return io


def test_e2e_model_to_publish_writes_the_score_and_marker(
    monkeypatch, capsys, tmp_path
):
    """One finding from the model reaches the published marker with its score.

    Guards the gap Erik flagged (contrib#2344): the model-failure path could
    change to return 0 and every unit test still passed because nothing ran
    llm -> publish end to end.
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    findings = [
        {
            "file": "app.py",
            "line": 3,
            "severity": "P1",
            "body": "returns the wrong value",
        }
    ]
    io = _e2e_io(calls, findings=findings)
    w = writer.bind_io(io)
    rc = w.review_main(["alice/repo", "7"])
    assert rc == 0, capsys.readouterr().out

    marker_bodies = [
        arg
        for c in calls
        if c[0] == "run"
        for arg in c[1]
        if isinstance(arg, str) and "alice-ai-review {" in arg
    ]
    assert marker_bodies, "no verdict marker was published"
    final = marker_bodies[-1]
    state = w.marker_state(final)
    assert isinstance(state.get("score"), int)
    assert state["score"] <= 3  # a P1 finding is not a clean pass


def test_e2e_model_failure_publishes_nothing(monkeypatch, capsys, tmp_path):
    """A ReviewError from the model path exits non-zero and posts no verdict."""
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    io = _e2e_io(calls, findings=[], raise_error=ReviewError("model exploded"))
    w = writer.bind_io(io)
    rc = w.review_main(["alice/repo", "7"])
    assert rc != 0, capsys.readouterr().out
    posted_markers = [
        arg
        for c in calls
        if c[0] == "run"
        for arg in c[1]
        if isinstance(arg, str) and "alice-ai-review {" in arg
    ]
    assert not posted_markers, "a failed review must not publish a verdict marker"


def test_e2e_unanchored_finding_posts_a_disposable_file_level_thread(
    monkeypatch, capsys, tmp_path
):
    """A finding GitHub cannot anchor to a line still gets a resolvable thread.

    Without one the self-merge gate counts it as undisposed forever and there is
    nothing for a disposition to reply to or resolve (gptme/gptme#5381).
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    findings = [
        {
            "file": "app.py",
            "line": 3,
            "severity": "P1",
            "body": "anchored finding",
        },
        {
            "file": "app.py",
            "line": 99,  # not a commentable line in DIFF
            "severity": "P1",
            "body": "finding the reviewer could not anchor",
        },
    ]
    io = _e2e_io(calls, findings=findings)
    captured: dict = {}
    base_run = io.run

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "api", "repos/alice/repo/pulls/7/reviews"]:
            captured["review"] = json.loads(kw["input"])
        elif cmd[:3] == ["gh", "api", "repos/alice/repo/pulls/7/comments"]:
            if "--paginate" in cmd:
                # Existing-thread read before posting file-level comments.
                return subprocess.CompletedProcess(cmd, 0, stdout="[[]]", stderr="")
            captured["file_level"] = json.loads(kw["input"])
        return base_run(cmd, **kw)

    io.run = run
    rc = writer.bind_io(io).review_main(["alice/repo", "7"])
    assert rc == 0, capsys.readouterr().out

    review = captured.get("review")
    assert review is not None, "no native review was posted"
    # The review payload must contain only line-anchored comments: GitHub 422s
    # a comment without line/position, which would lose the whole review.
    comments = review["comments"]
    assert len(comments) == 1, comments
    assert comments[0]["line"] == 3

    file_level = captured.get("file_level")
    assert file_level is not None, "the unanchored finding got no thread"
    assert file_level["subject_type"] == "file"
    assert file_level["path"] == "app.py"
    assert file_level["commit_id"] == "a" * 40
    body = file_level["body"]
    assert "alice-ai-review-finding" in body
    assert "alice-ai-review-fp" in body
    assert "File-level thread" in body
    assert "app.py:99" in body


def test_thread_attachment_falls_back_to_a_changed_file():
    """A path GitHub will not accept still gets a file-level thread.

    Findings on untouched files are normally filtered out of ``findings`` as
    out-of-scope, so this is a defensive fallback: never drop a blocking finding
    because its reported path cannot carry a comment.
    """
    from gptme_review.review_main import thread_attachment

    hunks = {"app.py": {1, 2}}
    assert thread_attachment({"file": "app.py", "line": 2}, hunks) == {
        "path": "app.py",
        "line": 2,
        "side": "RIGHT",
    }
    assert thread_attachment({"file": "app.py", "line": 99}, hunks) == {
        "path": "app.py"
    }
    assert thread_attachment({"file": "elsewhere.py", "line": 5}, hunks) == {
        "path": "app.py"
    }
    assert thread_attachment({"file": "app.py", "line": 5}, {}) is None


def test_dry_run_preview_handles_a_file_level_thread(monkeypatch, capsys, tmp_path):
    """``--dry-run`` must not index ``line`` on a file-level thread.

    The preview loop used ``c['line']`` unconditionally, so any dry run with an
    unanchored finding crashed with KeyError after computing the whole review.
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    findings = [
        {"file": "app.py", "line": 3, "severity": "P1", "body": "anchored"},
        {"file": "app.py", "line": 99, "severity": "P1", "body": "unanchored"},
    ]
    io = _e2e_io(calls, findings=findings)
    rc = writer.bind_io(io).review_main(["alice/repo", "7", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "app.py:file-level" in out, out


def test_reconcile_matches_a_file_level_thread_by_fingerprint():
    """A file-level thread is deduped/disposed through the same fp path.

    The reconcile step has no line filter, so a finding posted as a file-level
    comment matches its stored fingerprint exactly like a line-anchored one:
    it is not re-posted on the next pass, and the disposition step can resolve
    it.
    """
    from gptme_review.core import suppression_entry

    finding = {"file": "app.py", "line": 99, "severity": "P1", "body": "unanchored"}
    entry = suppression_entry(finding)
    body = (
        "<!-- alice-ai-review-finding -->\n"
        f"<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
        "⚠️ **P1** — unanchored finding"
    )
    threads = [{"id": "T1", "isResolved": False, "body": body}]
    w = _peer([])
    kept, stale = w.reconcile_inline_threads([finding], threads)
    assert kept == {0: {"fp": entry["fp"], "severity": "P1"}}
    assert stale == []


def test_e2e_failed_file_level_post_keeps_the_finding_in_summary_and_marker(
    monkeypatch, capsys, tmp_path
):
    """A failed file-level post must not drop the finding from the review.

    The file-level comment is the only *thread* for an unanchored finding, but
    the summary body and the marker findings are what the self-merge gate and a
    human read. If the post is rejected (HTTP 422/5xx) the finding must still be
    published in both, so a failure degrades to summary-only evidence instead of
    silently losing a blocking finding (Erik, contrib#2656 follow-up).
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    findings = [
        {
            "file": "app.py",
            "line": 99,  # not a commentable line in DIFF -> file-level thread
            "severity": "P1",
            "body": "finding that must not vanish on a failed post",
        }
    ]
    io = _e2e_io(calls, findings=findings)
    base_run = io.run
    attempted_posts: list = []

    def run(cmd, **kw):
        # Reject only the file-level single-comment POST.
        if cmd[:3] == ["gh", "api", "repos/alice/repo/pulls/7/comments"] and (
            "--input" in cmd
        ):
            attempted_posts.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="422")
        return base_run(cmd, **kw)

    io.run = run
    w = writer.bind_io(io)
    rc = w.review_main(["alice/repo", "7"])
    out = capsys.readouterr().out
    assert rc == 0, out
    # The rejected POST must actually have been attempted; otherwise the test
    # would pass without exercising the failure it is named for (e.g. if the
    # pre-post thread read failed closed and short-circuited before the POST).
    assert attempted_posts, "the failing file-level POST was never attempted"

    marker_bodies = [
        arg
        for c in calls
        if c[0] == "run"
        for arg in c[1]
        if isinstance(arg, str) and "alice-ai-review {" in arg
    ]
    assert marker_bodies, "no verdict marker was published"
    final = marker_bodies[-1]
    # The finding's own text survives in the published summary/marker body...
    assert "finding that must not vanish" in final, final
    # ...and its identity is still in the machine-readable findings list.
    state = w.marker_state(final)
    assert state.get("findings"), state
    assert any(f.get("severity") == "P1" for f in state["findings"]), state


def test_reviewer_is_told_which_changed_files_the_diff_omits():
    """The posted review always said so; the model did not (ErikBjare/bob#1723)."""
    lock = "diff --git a/x.min.js b/x.min.js\n--- a/x.min.js\n+++ b/x.min.js\n"
    lock += "@@ -1 +1 @@\n-old\n+new\n"
    io = _peer_io([])

    def run(cmd, **kw):
        out = DIFF + lock if cmd[:3] == ["gh", "pr", "diff"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    seen: dict = {}

    def llm_review_call(*a, **kw):
        seen.update(kw)
        raise ReviewError("stop after the prompt inputs are known")

    io.run = run
    io.review_key = lambda: "k"
    io.preload_files = lambda *a, **kw: (
        {},
        set(),
        {"files_in_diff": 1, "files_preloaded": 0, "files_truncated": 1},
    )
    io.llm_review_call = llm_review_call
    writer.bind_io(io).review_main(["alice/repo", "7", "--engine", "llm", "--dry-run"])
    assert "x.min.js" not in seen["diff"]
    assert "- x.min.js" in seen["note"]


def _moved_head_gh_json(io):
    """Serve the reviewed head once, then a newer one on the pre-publish re-read."""
    original = io.gh_json
    views = iter(["a" * 40])

    def gh_json(cmd, *a, **kw):
        pr = original(cmd, *a, **kw)
        if cmd[:2] == ["pr", "view"] and isinstance(pr, dict):
            pr["headRefOid"] = next(views, "b" * 40)
        return pr

    io.gh_json = gh_json


def test_e2e_moved_head_prints_the_superseded_marker(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    io = _e2e_io([], findings=[])
    _moved_head_gh_json(io)
    rc = writer.bind_io(io).review_main(["alice/repo", "7"])
    err = capsys.readouterr().err
    assert rc == 2
    assert outcome.is_superseded_review(err)
    # Hosts still on the substring form keep working.
    assert outcome.is_superseded_head(err)
    assert outcome.failure_reason(rc, "", err).startswith("error: head moved")


def _refuse_comment_reads(io, monkeypatch, refusals):
    """Refuse the comment reads that follow the model run; return the waits."""
    waits: list[float] = []
    monkeypatch.setattr("gptme_review.review_main.time.sleep", waits.append)
    left = [0]
    analyse, original = io.llm_review_call, io.gh_json

    def llm_review_call(*a, **kw):
        left[0] = refusals
        return analyse(*a, **kw)

    def gh_json(cmd, *a, **kw):
        if left[0] and "/comments" in str(cmd):
            left[0] -= 1
            return None
        return original(cmd, *a, **kw)

    io.llm_review_call = llm_review_call
    io.gh_json = gh_json
    return waits


def _posted(calls):
    return [c for c in calls if c[0] == "run" and "alice-ai-review {" in str(c[1])]


@pytest.mark.parametrize(
    ("refusals", "waited", "rc"),
    [(0, [], 0), (2, [30, 60], 0), (99, [30, 60, 120, 240], 2)],
)
def test_e2e_refused_read_after_the_model_run_is_waited_out(
    monkeypatch, capsys, tmp_path, refusals, waited, rc
):
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    io = _e2e_io(calls, findings=[])
    waits = _refuse_comment_reads(io, monkeypatch, refusals)

    assert writer.bind_io(io).review_main(["alice/repo", "7"]) == rc
    assert waits == waited
    assert bool(_posted(calls)) == (rc == 0), capsys.readouterr().err


def test_e2e_waiting_stops_at_the_run_deadline(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    io = _e2e_io(calls, findings=[])
    waits = _refuse_comment_reads(io, monkeypatch, 99)
    io.ReviewDeadline = lambda budget: ReviewDeadline(budget, clock=lambda: sum(waits))

    argv = ["alice/repo", "7", "--run-timeout", "100"]
    assert writer.bind_io(io).review_main(argv) == 2
    assert waits == [30, 60, 10]
    assert not _posted(calls)


def test_e2e_push_while_waiting_refuses_the_stale_verdict(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    io = _e2e_io(calls, findings=[])
    waits = _refuse_comment_reads(io, monkeypatch, 1)
    original = io.gh_json

    def gh_json(cmd, *a, **kw):
        pr = original(cmd, *a, **kw)
        if waits and cmd[:2] == ["pr", "view"]:
            pr["headRefOid"] = "b" * 40
        return pr

    io.gh_json = gh_json

    assert writer.bind_io(io).review_main(["alice/repo", "7"]) == 2
    assert waits == [30]
    assert outcome.is_superseded_review(capsys.readouterr().err)
    assert not _posted(calls)


def test_e2e_quota_error_prints_the_quota_marker(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    error = ReviewError("OpenRouter HTTP 429: slow down")
    io = _e2e_io([], findings=[], raise_error=error)
    rc = writer.bind_io(io).review_main(["alice/repo", "7"])
    err = capsys.readouterr().err
    assert rc == 1
    assert outcome.is_quota_limited_review(err)
    assert outcome.failure_reason(rc, "", err).endswith("HTTP 429: slow down")


def test_e2e_misquoted_finding_cannot_forge_a_marker(monkeypatch, capsys, tmp_path):
    """#2693: a dropped quote holding the marker, then a publish failure."""
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    quote = f"x\n{outcome.SUPERSEDED_MARKER}\n{outcome.QUOTA_MARKER}\n"
    finding = {
        "file": "app.py",
        "line": 2,
        "severity": "P1",
        "title": "wrong value",
        "body": "returns the wrong value",
        "quote": quote,
    }
    io = _e2e_io([], findings=[finding])
    original = io.run

    def run(cmd, **kw):
        if cmd[:3] == ["gh", "api", "repos/alice/repo/issues/7/comments"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 422")
        return original(cmd, **kw)

    io.run = run
    rc = writer.bind_io(io).review_main(["alice/repo", "7"])
    err = capsys.readouterr().err
    assert rc == 2
    assert outcome.SUPERSEDED_MARKER in err, "the misquote drop must be exercised"
    assert not outcome.is_superseded_review(err)
    assert not outcome.is_quota_limited_review(err)


# --- round cap: one adjudication review per blocking streak ------------------

_GREEN = {
    "mergeable": "MERGEABLE",
    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
}
_P1 = {"file": "app.py", "line": 3, "severity": "P1", "body": "returns the wrong value"}


def _blocking(sha, **extra):
    return {"sha": sha * 12, "score": 2, **extra}


def _capped_io(calls, history, monkeypatch, tmp_path, *, head="a" * 40):
    """A host whose marker already holds ``history``, with green, mergeable CI."""
    from gptme_review.round_cap import blocking_streak_entries

    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    monkeypatch.setattr("gptme_review.core.fetch_pr_mergeability", lambda r, n: _GREEN)
    io = _e2e_io(calls, findings=[_P1])
    state = {"sha": history[-1]["sha"], "score": 2, "history": history}
    io.find_marker_comment = lambda *a, **kw: {"id": 9, "body": "old"}
    io.marker_state = lambda body: dict(state)
    io.blocking_round_streak = lambda h, sha: [
        e["score"] for e in blocking_streak_entries(h, sha)
    ]
    io.REVIEW_ROUND_CAP = 4
    io.explicit_review_pending = lambda *a, **kw: False
    io.record_round_cap = lambda *a, **kw: calls.append(("cap", a[2])) or True
    return io


def _published_history(calls, w):
    bodies = [
        arg
        for c in calls
        if c[0] == "run"
        for arg in c[1]
        if isinstance(arg, str) and "alice-ai-review {" in arg
    ]
    return w.marker_state(bodies[-1])["history"]


def test_round_cap_is_lifted_once_and_the_review_is_marked(
    monkeypatch, capsys, tmp_path
):
    calls: list = []
    io = _capped_io(calls, [_blocking(c) for c in "bcde"], monkeypatch, tmp_path)
    w = writer.bind_io(io)
    assert w.review_main(["alice/repo", "7"]) == 0
    assert "round cap lifted once" in capsys.readouterr().out
    assert not [c for c in calls if c[0] == "cap"]
    history = _published_history(calls, w)
    assert history[-1]["sha"] == "a" * 12 and history[-1]["adjudicated"] is True


def test_round_cap_is_not_lifted_again_after_a_failed_adjudication(
    monkeypatch, capsys, tmp_path
):
    """Green CI on every new head must not buy another review ('push until it passes')."""
    calls: list = []
    history = [_blocking(c) for c in "bcd"] + [_blocking("e", adjudicated=True)]
    io = _capped_io(calls, history, monkeypatch, tmp_path)
    assert writer.bind_io(io).review_main(["alice/repo", "7"]) == 0
    assert "review_round_cap" in capsys.readouterr().out
    assert [c for c in calls if c[0] == "cap"] == [("cap", "a" * 12)]
    assert not [c for c in calls if c[0] == "run" and "pr" in c[1] and "diff" in c[1]]


def test_round_cap_is_not_lifted_for_a_forced_rerun_of_the_adjudicated_head(
    monkeypatch, capsys, tmp_path
):
    calls: list = []
    history = [_blocking(c) for c in "bcde"] + [_blocking("a", adjudicated=True)]
    # A "--force" rerun of the adjudicated head skips the already-reviewed check.
    io = _capped_io(calls, history, monkeypatch, tmp_path)
    assert writer.bind_io(io).review_main(["alice/repo", "7", "--force"]) == 0
    capsys.readouterr()
    assert [c for c in calls if c[0] == "cap"] == [("cap", "a" * 12)]


def test_adjudication_from_an_earlier_streak_does_not_count():
    from gptme_review.round_cap import adjudication_spent

    # A clean head (score 5) ended the streak the old adjudication belonged to.
    old = [_blocking("b", adjudicated=True), {"sha": "c" * 12, "score": 5}]
    assert not adjudication_spent(old + [_blocking("d"), _blocking("e")], "f" * 40)
    assert adjudication_spent(
        [_blocking("b", adjudicated=True), _blocking("e")], "f" * 40
    )


def test_adjudication_runs_full_consensus_whatever_the_caller_asked_for(
    monkeypatch, capsys, tmp_path
):
    """The sweep passes the same reviewer args to every PR; the verdict must still
    be consensus evidence, or the gate refuses the head it was stamped for."""
    calls: list = []
    io = _capped_io(calls, [_blocking(c) for c in "bcde"], monkeypatch, tmp_path)
    seen: list = []
    inner = io.llm_review_call

    def spy(args, *a, **kw):
        seen.append((args.passes, args.min_agreement, args.until_dry))
        return inner(args, *a, **kw)

    io.llm_review_call = spy
    w = writer.bind_io(io)
    assert w.review_main(["alice/repo", "7", "--passes", "1", "--until-dry"]) == 0
    capsys.readouterr()
    assert seen == [(3, 2, False)]
    assert _published_history(calls, w)[-1]["adjudicated"] is True


@pytest.mark.parametrize(
    "flags",
    [
        [
            *("--outage-single-pass", "--passes", "1"),
            *("--min-agreement", "1", "--engine", "subscription"),
        ],
        ["--engine", "agent"],
    ],
    ids=["one-pass-outage", "agent-engine"],
)
def test_adjudication_is_not_stamped_on_a_run_without_consensus(
    monkeypatch, capsys, tmp_path, flags
):
    calls: list = []
    io = _capped_io(calls, [_blocking(c) for c in "bcde"], monkeypatch, tmp_path)
    w = writer.bind_io(io)
    assert w.review_main(["alice/repo", "7", *flags]) == 0
    assert "review_round_cap" in capsys.readouterr().out
    assert [c for c in calls if c[0] == "cap"] == [("cap", "a" * 12)]


@pytest.mark.parametrize("already_retired", [False, True])
@pytest.mark.parametrize("resolved", [False, True])
def test_e2e_retirement_records_resolved_threads_without_resolving_again(
    monkeypatch, capsys, tmp_path, already_retired, resolved
):
    """A history-rewrite retirement needs bookkeeping, not a no-op mutation."""
    from gptme_review.core import suppression_entry

    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    calls: list = []
    io = _e2e_io(calls, findings=[])
    finding = {"file": "app.py", "line": 3, "severity": "P1", "body": "old defect"}
    entry = suppression_entry(finding)
    fp = entry["fp"]
    prior = {
        "sha": "b" * 12,
        "score": 5,
        "findings": [],
        "auto_resolved": [fp] if already_retired else [],
    }
    existing = {"id": 123, "body": f"<!-- alice-ai-review {json.dumps(prior)} -->"}
    io.find_marker_comment = lambda *a, **kw: existing
    io.fetch_review_threads = lambda *a, **kw: [
        {
            "id": "T_old",
            "isResolved": resolved,
            "isOutdated": True,
            "body": (
                "<!-- alice-ai-review-finding -->\n"
                f"<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
                "**P1** old defect"
            ),
        }
    ]
    additions = []
    resolutions = []

    def accumulate_retirements(previous, added):
        additions.extend(added)
        return writer.accumulate_auto_resolved(previous, added)

    def resolve(tid, repo):
        resolutions.append(tid)
        return True

    io.accumulate_auto_resolved = accumulate_retirements
    io.resolve_review_thread = resolve
    assert (
        writer.bind_io(io).review_main(["alice/repo", "7"]) == 0
    ), capsys.readouterr().out
    published = [
        arg[len("body=") :]
        for call in calls
        if call[0] == "run"
        for arg in call[1]
        if isinstance(arg, str)
        and arg.startswith("body=")
        and "alice-ai-review {" in arg
    ]
    assert published, "the real publisher did not complete"
    state = writer.bind_io(io).marker_state(published[-1])
    assert state["auto_resolved"] == [fp]
    assert additions == ([] if already_retired else [fp])
    # A deliberately reopened old hold must remain open and reported.
    assert resolutions == ([] if resolved or already_retired else ["T_old"])
    assert bool(state["findings"]) is (already_retired and not resolved)

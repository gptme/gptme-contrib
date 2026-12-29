"""``AI_REVIEW_CLAUDE_MODEL``: a peer review on the agent's own Claude login."""

from __future__ import annotations

import json
import subprocess

import pytest
from gptme_review import claude_host, panel, writer
from gptme_review import review as review_cli
from gptme_review.core import ReviewError, is_deterministic_content_failure
from gptme_review.sweep import sweep_identity
from gptme_review.sweep_outcome import (
    failure_reason,
    is_quota_limited_review,
)

DIFF = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,3 @@
 def f():
-    return 1
+    return 2
+# done
"""
FINDING = {
    "file": "app.py",
    "line": 2,
    "severity": "P1",
    "title": "f returns the wrong value",
    "body": "f() must return 1, callers index with it.",
}


def _answer(findings: list[dict]) -> str:
    summary = {"summary": "Changes f.", "files": []}
    body = json.dumps({"change_summary": summary, "findings": findings})
    return f"```json\n{body}\n```"


@pytest.fixture
def run_review(monkeypatch, tmp_path):
    """Run the CLI with GitHub and the ``claude`` transport replaced.

    Returns ``(rc, prompts)``. ``answers`` is one model output, or exception, per
    pass. No review key exists, so reaching OpenRouter fails the run.
    """
    monkeypatch.setenv("AI_REVIEW_LIFECYCLE_LEDGER", str(tmp_path / "lifecycle.jsonl"))
    monkeypatch.setenv(review_cli.LOGIN_ENV, "alice-agent")
    monkeypatch.setenv(review_cli.NAMESPACE_ENV, "alice-ai-review")
    monkeypatch.setenv(claude_host.MODEL_ENV, "claude-test")

    def gh_json(cmd, *a, **kw):
        if cmd[:2] == ["pr", "view"]:
            return {
                "headRefOid": "a" * 40,
                "state": "OPEN",
                "title": "fix: return 2",
                "body": "",
                "author": {"login": "alice-agent"},
            }
        return [] if cmd[1].endswith("/comments") else None

    def run(cmd, **kw):
        out = DIFF if cmd[:3] == ["gh", "pr", "diff"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    real_default_io = writer.default_io

    def default_io(identity):
        io = real_default_io(identity)
        io.gh_json = gh_json
        io.run = run
        io.gh_paginated_list = lambda cmd, *a, **kw: []
        io.preload_files = lambda args, pr, ranked: (
            {"app.py": "def f():\n    return 2\n# done\n"},
            {"app.py"},
            {"files_in_diff": 1, "files_preloaded": 1, "files_truncated": 0},
        )
        io.fetch_submodule_context = lambda *a, **kw: ""
        io.fetch_review_threads = lambda *a, **kw: []
        io.fetch_review_comments = lambda *a, **kw: []
        io.review_key = lambda: None
        return io

    monkeypatch.setattr(writer, "default_io", default_io)

    def go(answers, *extra):
        prompts: list[tuple[str, str]] = []
        by_key = {
            r.key: answer
            for r, answer in zip(
                claude_host.claude_samples("claude-test", len(answers)),
                answers,
                strict=True,
            )
        }

        def transport(reviewer, prompt, timeout):
            prompts.append((reviewer.model, prompt))
            answer = by_key[reviewer.key]
            if isinstance(answer, Exception):
                raise answer
            return answer, {}, 0.1

        monkeypatch.setitem(panel.TRANSPORTS, "claude", transport)
        rc = review_cli.main(["alice/repo", "7", "--dry-run", *extra])
        return rc, prompts

    return go


def test_review_runs_on_claude_without_an_openrouter_key(run_review, capsys):
    rc, prompts = run_review([_answer([FINDING]), _answer([FINDING]), _answer([])])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert [model for model, _ in prompts] == ["claude-test"] * 3
    assert all("return 2" in prompt for _, prompt in prompts)
    # Two samples of one model agree, so the 2-of-3 bar is met.
    assert "f returns the wrong value" in out or FINDING["body"] in out
    assert '"route": "subscription"' in out


def test_a_finding_of_one_pass_is_dropped(run_review, capsys):
    rc, _ = run_review([_answer([FINDING]), _answer([]), _answer([])])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "1 finding(s) rejected" in out
    assert "Confidence 5/5" in out


def test_a_refused_login_fails_the_review(run_review, capsys):
    rc, _ = run_review([ReviewError("claude -p rc=1: Please run /login")] * 3)
    captured = capsys.readouterr()
    assert rc != 0
    assert "Please run /login" in captured.err
    assert "AI code review" not in captured.out


def test_an_exhausted_login_is_a_quota_failure(run_review, capsys):
    """The sweep's quota breaker reads this marker and strikes no head for it."""
    refusal = "claude -p rc=1: You've hit your weekly limit · resets Dec 28, 6pm (UTC)"
    rc, _ = run_review([ReviewError(refusal)] * 3)
    err = capsys.readouterr().err
    assert rc != 0
    assert is_quota_limited_review(err)
    assert not is_deterministic_content_failure(failure_reason(rc, "", err))


def test_explicit_llm_engine_still_goes_to_openrouter(run_review, capsys):
    rc, prompts = run_review([_answer([])], "--engine", "llm")
    assert rc == 2
    assert prompts == []
    assert "OPENROUTER_API_KEY_REVIEW not found" in capsys.readouterr().err


def test_unset_variable_keeps_the_peer_default(run_review, monkeypatch, capsys):
    monkeypatch.setenv(claude_host.MODEL_ENV, "")
    rc, prompts = run_review([_answer([])])
    assert rc == 2
    assert prompts == []
    assert "OPENROUTER_API_KEY_REVIEW not found" in capsys.readouterr().err


def test_subscription_engine_refuses_another_model():
    with pytest.raises(ReviewError, match="drop --model"):
        claude_host.ClaudeRouting("claude-test").resolve_route(
            "alice/repo", engine="subscription", model="other", passes=3
        )


def test_use_claude_binds_every_hook():
    io = writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    bound = claude_host.use_claude(io, "claude-test")
    route = bound.routing.resolve_route("alice/repo", engine="subscription", passes=3)
    assert len({r.key for r in route.reviewers}) == 3
    assert bound.WRITER_HOST.route_override(None)[0] == "subscription"

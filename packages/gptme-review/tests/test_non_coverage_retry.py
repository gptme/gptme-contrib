"""A head whose review was discarded as unreadable gets exactly one more."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import CodeType, FunctionType

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from gptme_review import core, non_coverage, review_main, writer  # noqa: E402
from gptme_review.sweep import select_candidates  # noqa: E402
from test_marker_store import _Fork, _writer  # noqa: E402
from test_review_main_peer import _peer_io  # noqa: E402
from test_review_sweep import (  # noqa: E402
    NOW,
    FakeHost,
    _config,
    _marker_comment,
    _pr,
)


@pytest.mark.parametrize(
    "record, quarantined",
    [
        ({"reason": "summary_non_coverage"}, False),  # written before the count
        ({"reason": "summary_non_coverage", "attempts": 1}, False),
        ({"reason": "summary_non_coverage", "attempts": 2}, True),
        ({"reason": "summary_non_coverage", "attempts": "?"}, True),
        ({"reason": "diff_too_large", "attempts": 1}, True),
    ],
)
def test_sweep_retries_the_same_head_once(record: dict, quarantined: bool) -> None:
    marker = _marker_comment("", extra={"unreviewable": {"sha": "head-1", **record}})
    host = FakeHost([_pr(1, "head-1")], {1: [marker]})
    found = select_candidates("o/r", _config(), host, NOW, dry_run=True)
    assert found is not None and [pr["number"] for pr in found] == [1]
    assert ("unreviewable" in found[0]) is quarantined


def test_attempts_are_counted_per_head_and_explained(tmp_path):
    fork = _Fork()
    w = _writer(fork, tmp_path)

    def record(sha, reason="summary_non_coverage"):
        found = w.find_marker_comment("o/r", 7)
        state = w.marker_state(found["body"]) if found else {}
        assert w.record_unreviewable("o/r", 7, sha, found, state, "why", reason)
        body = w.find_marker_comment("o/r", 7)["body"]
        return body, w.marker_state(body)["unreviewable"]

    body, entry = record("a" * 12)
    assert entry["attempts"] == 1 and non_coverage.retry_due(entry)
    assert "one more review" in body and "split the PR" not in body

    body, entry = record("a" * 12)
    assert entry["attempts"] == 2 and not non_coverage.retry_due(entry)
    assert "will not be retried automatically" in body
    assert "one more review" not in body and "split the PR" not in body

    # A new head starts over, and a diff that is too large keeps its own advice.
    assert record("b" * 12)[1]["attempts"] == 1
    body, entry = record("b" * 12, "diff_too_large")
    assert "split the PR" in body and "attempts" not in entry
    assert not non_coverage.retry_due(entry)


def test_a_discarded_review_still_serves_the_request_it_answered(monkeypatch, tmp_path):
    """Otherwise the request stays pending and the sweep ignores the limit."""
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path))
    io = _peer_io([])
    io.review_key = lambda: "k"
    io.fetch_review_threads = lambda *a, **kw: []
    io.pick_model = lambda *a, **kw: ("openrouter/x", "test")
    answer = {"summary": "The supplied diff cannot be reviewed.", "files": []}
    usage = {"change_summary": answer, "completion_tokens": 1}
    monkeypatch.setattr(core, "openrouter_review", lambda *a, **kw: ([], dict(usage)))
    served = "2026-01-01T00:00:00Z"
    old = {"sha": "b" * 12, "score": 5, "served_through": served}
    io.find_marker_comment = lambda *a, **kw: {
        "id": 1,
        "body": f"old\n\n<!-- alice-ai-review {json.dumps(old)} -->",
    }
    bodies: list[str] = []
    inner = io.run

    def run(cmd, **kw):
        bodies.extend(a for a in cmd if "alice-ai-review {" in a)
        return inner(cmd, **kw)

    io.run = run
    bound = writer.bind_io(io)
    argv = ["alice/repo", "7", "--engine", "llm", "--no-preload", "--passes", "1"]
    assert bound.review_main(argv) == 2
    state = bound.marker_state(bodies[-1].removeprefix("body="))
    assert state["unreviewable"]["attempts"] == 1
    assert "sha" not in state and "score" not in state
    assert state["served_through"] > served


@pytest.mark.parametrize("gate", ["github_refuses", "size_gate"])
def test_a_too_large_diff_still_serves_the_request(monkeypatch, tmp_path, gate):
    """A standing request on an earlier reviewed PR must not loop every sweep."""
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path))
    io = _peer_io([])
    io.review_key = lambda: "k"
    requested = "2026-01-02T00:00:00Z"
    old = {"sha": "b" * 12, "score": 5, "served_through": "2026-01-01T00:00:00Z"}
    io.find_marker_comment = lambda *a, **kw: {
        "id": 1,
        "body": f"old\n\n<!-- alice-ai-review {json.dumps(old)} -->",
    }
    bodies: list[str] = []
    inner = io.run

    def run(cmd, **kw):
        bodies.extend(a for a in cmd if "alice-ai-review {" in a)
        if gate == "github_refuses" and cmd[:3] == ["gh", "pr", "diff"]:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 406: too_large")
        return inner(cmd, **kw)

    io.run = run
    io.fetch_pr_diff_via_files_api = lambda *a, **kw: ""
    if gate == "size_gate":
        io._MAX_REVIEWABLE_DIFF_BYTES = 1
    bound = writer.bind_io(io)
    argv = ["alice/repo", "7", "--engine", "llm", "--no-preload", "--passes", "1"]
    assert bound.review_main(argv) == 2
    state = bound.marker_state(bodies[-1].removeprefix("body="))
    assert state["unreviewable"]["reason"] == "diff_too_large"
    assert state["sha"] == old["sha"]  # the earlier verdict keeps its own head
    assert state["served_through"] > requested


def _names(code: CodeType) -> set[str]:
    nested = [c for c in code.co_consts if isinstance(c, CodeType)]
    return set(code.co_names).union(*map(_names, nested))


def test_every_global_review_main_uses_exists_in_writer():
    """``bind_io`` runs review_main's functions in writer's globals, so a name
    imported only in review_main is a NameError in production."""
    own = vars(review_main)
    used = {
        name
        for fn in own.values()
        if isinstance(fn, FunctionType) and fn.__module__ == review_main.__name__
        for name in _names(fn.__code__)
        if name in own and getattr(own[name], "__module__", "") != fn.__module__
    }
    assert "non_coverage" in used
    assert used - set(vars(writer)) == set()

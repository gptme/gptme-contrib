"""Repair baselines round-trip source text without breaking marker publication."""

import pytest
from gptme_review import writer
from gptme_review.sweep import marker_state as sweep_marker_state
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


@pytest.mark.parametrize("provisional", [False, True])
def test_baseline_marker_round_trips_html_comment_delimiters(alice_io, provisional):
    w = writer.bind_io(alice_io)
    state = {
        "sha": "abc",
        "suppressed": [{"fp": "dismissed"}],
        "repair_baseline": {
            "findings": [{"body": "Quote <!-- x --> and } --> plus <!-- nested"}],
        },
    }
    render = w.provisional_marker_body if provisional else w.marker_body
    body = render("review", state)
    assert body.count("-->") == 1
    assert body.count("<!--") == 1
    assert w.marker_state(body) == state
    comments = [{"body": body, "user": {"login": "alice-agent"}}]
    sha, _ = sweep_marker_state(
        comments, sweep_identity("alice-agent", "alice-ai-review")
    )
    assert sha == "abc"


@pytest.mark.parametrize("provisional", [False, True])
@pytest.mark.parametrize("summary", ["review", "x" * 50_000], ids=["short", "long"])
def test_optional_baseline_cannot_overflow_escaped_publication(
    alice_io, provisional, summary
):
    w = writer.bind_io(alice_io)
    state = {
        "sha": "abc",
        "suppressed": [{"fp": "dismissed"}],
        "repair_baseline": {"findings": [{"quote": "<" * 12_000}]},
    }
    render = w.provisional_marker_body if provisional else w.marker_body
    body = render(summary, state)
    assert len(body) < 60_000
    parsed = w.marker_state(body)
    assert parsed == {"sha": "abc", "suppressed": [{"fp": "dismissed"}]}
    assert "repair_baseline" in state  # rendering must not mutate caller state


def test_critical_escalation_replaces_weaker_thread_instead_of_downgrading(alice_io):
    import json

    from gptme_review.core import confidence_score, suppression_entry

    w = writer.bind_io(alice_io)
    finding = {
        "file": "app.py",
        "line": 3,
        "body": "The callee loses the result and corrupts the caller state.",
        "severity": "P0",
    }
    entry = suppression_entry(finding)
    thread = {
        "id": "prior-p1",
        "isResolved": False,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
            f"❌ **P1** — {finding['body']}"
        ),
    }
    kept, stale = w.reconcile_inline_threads([finding], [thread])
    assert kept == {}  # publication must create a P0 thread, not reuse the P1
    assert stale == ["prior-p1"]
    w.apply_kept_identities([finding], kept)
    assert finding["severity"] == "P0"
    assert confidence_score([finding]) == 1

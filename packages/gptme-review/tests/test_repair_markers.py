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


def test_reworded_prior_carry_reuses_original_thread(alice_io):
    import json

    from gptme_review import core, repair_delta

    w = writer.bind_io(alice_io)
    original = {
        "file": "app.py",
        "line": 3,
        "body": "The callee loses the result and corrupts the caller state.",
        "severity": "P1",
    }
    reworded = {**original, "body": str(original["body"]) + " on retries"}
    entry = core.suppression_entry(original)
    assert core.finding_fingerprint(reworded) != entry["fp"]
    thread = {
        "id": "original-thread",
        "isResolved": False,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- alice-ai-review-fp {json.dumps(entry)} -->\n"
            f"❌ **P1** — {original['body']}"
        ),
    }
    kept, stale = w.reconcile_inline_threads([reworded], [thread])
    assert kept[0]["fp"] == entry["fp"] and not stale
    w.apply_kept_identities([reworded], kept)
    # The published baseline retains the live thread identity, not merely the
    # latest model wording. Carry clears coordinates without losing that link.
    plan = repair_delta.ReviewPlan(
        "repair_delta", "repair", "b" * 40, "a" * 40, "", (reworded,)
    )
    carried, _, _ = repair_delta.reconcile(plan, [], [], {})
    assert carried[0]["line"] is None
    diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old()\n+new()\n"
    next_plan = repair_delta.plan_review(
        state={
            "sha": "b" * 12,
            "findings": [{"fp": entry["fp"], "severity": "P1"}],
            "repair_baseline": {
                "head": "b" * 40,
                "pr_base": "d" * 40,
                "paths": ["app.py"],
                "findings": [reworded],
            },
        },
        head="c" * 40,
        full_diff=diff + "# full context\n",
        delta_for=lambda old, new: diff,
        supported=True,
        pr_base="d" * 40,
    )
    assert next_plan.mode == "repair_delta"
    kept, stale = w.reconcile_inline_threads(carried, [thread])
    assert kept[0]["fp"] == entry["fp"]
    assert not stale

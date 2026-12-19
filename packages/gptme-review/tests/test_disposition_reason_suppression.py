"""A disposition stamp's ``reason`` decides suppression, not substrings of it."""

from __future__ import annotations

import json

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity

FP = "abc123def456"


@pytest.fixture
def w():
    return writer.bind_io(
        writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))
    )


def stamp(reason: str, fp: str = FP) -> str:
    payload = json.dumps({"fp": fp, "reason": reason})
    return f"<!-- alice-ai-review-disposition {payload} -->"


def thread(*replies: str) -> list[dict]:
    entry = json.dumps({"fp": FP, "file": "a.py", "line": 1})
    root = {"id": 1, "body": f"<!-- alice-ai-review-fp {entry} -->\nfinding"}
    return [root] + [
        {"id": i, "in_reply_to_id": 1, "body": body}
        for i, body in enumerate(replies, start=2)
    ]


@pytest.mark.parametrize("reason", ["rejected", "wontfix", "accepted-tradeoff"])
def test_deciding_reason_suppresses_without_a_rejection_phrase(w, reason):
    reply = f"Kept: the caller already bounds this.\n\n{stamp(reason)}"
    [entry] = w.rejected_findings(thread(reply))
    assert entry["fp"] == FP
    assert entry["why"] == "dismissed"


@pytest.mark.parametrize(
    "reply",
    [
        f"Fixed in abc1234; the old behaviour was not intentional.\n\n{stamp('fixed')}",
        f"Confirmed, this is not a false positive.\n\n{stamp('other')}",
    ],
)
def test_non_deciding_reason_overrides_matching_prose(w, reply):
    assert w.rejected_findings(thread(reply)) == []


def test_unstamped_prose_still_rejects(w):
    assert len(w.rejected_findings(thread("Not a bug."))) == 1


def test_person_arguing_back_after_a_stamp_counts(w):
    replies = (f"Fixed in abc1234.\n\n{stamp('fixed')}", "This is a false positive.")
    assert len(w.rejected_findings(thread(*replies))) == 1


def test_latest_stamp_wins(w):
    replies = (f"No.\n\n{stamp('rejected')}", f"Fixed after all.\n\n{stamp('fixed')}")
    assert w.rejected_findings(thread(*replies)) == []


def test_another_findings_stamp_json_is_not_phrase_matched(w):
    reply = f"See the sibling thread.\n\n{stamp('wontfix', fp='ffff00001111')}"
    assert w.rejected_findings(thread(reply)) == []

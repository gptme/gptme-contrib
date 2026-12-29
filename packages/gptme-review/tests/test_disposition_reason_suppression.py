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


def thread(*replies: str, association: str = "MEMBER") -> list[dict]:
    entry = json.dumps({"fp": FP, "file": "a.py", "line": 1})
    root = {
        "id": 1,
        "body": f"<!-- alice-ai-review-fp {entry} -->\n**P2** finding",
        "user": {"login": "alice-agent"},
    }
    return [root] + [
        {
            "id": i,
            "in_reply_to_id": 1,
            "body": body,
            "user": {"login": "somebody"},
            "author_association": association,
        }
        for i, body in enumerate(replies, start=2)
    ]


@pytest.mark.parametrize("reason", ["rejected", "wontfix"])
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
        f"Real, but kept: intentional for now.\n\n{stamp('accepted-tradeoff')}",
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


def test_stamp_from_an_untrusted_author_is_ignored(w):
    reply = f"No.\n\n{stamp('rejected')}"
    assert w.rejected_findings(thread(reply, association="CONTRIBUTOR")) == []


def test_pasted_stamp_followed_by_prose_decides_nothing(w):
    reply = f"You wrote {stamp('rejected')} before, but good catch, will fix."
    assert w.rejected_findings(thread(reply)) == []


@pytest.mark.parametrize(
    "marker",
    [
        "<!-- alice-ai-review-disposition {not json} -->",
        f'<!-- alice-ai-review-disposition {{"fp": "{FP}"}} -->',
        f'<!-- alice-ai-review-disposition {{"fp": "{FP}", "reason": ["rejected"]}} -->',
    ],
)
def test_unreadable_stamp_falls_back_to_the_prose(w, marker):
    assert w.rejected_findings(thread(f"Fixed.\n\n{marker}")) == []
    assert len(w.rejected_findings(thread(f"Not a bug.\n\n{marker}"))) == 1


def test_invisible_signature_after_the_stamp_still_counts(w):
    reply = f"No.\n\n{stamp('rejected')}\n\n<!-- signature -->"
    assert len(w.rejected_findings(thread(reply))) == 1


def test_reply_that_starts_with_the_stamp_is_not_read(w):
    """A body opening with our marker counts as machine output, not an answer."""
    assert w.rejected_findings(thread(stamp("rejected"))) == []


def test_real_reply():
    """gptme/gptme-contrib#3836, discussion r5049850085, with its author."""
    bob = writer.bind_io(
        writer.default_io(sweep_identity("TimeToBuildBob", "bob-ai-review"))
    )
    fp = "72e076388c36"
    entry = json.dumps({"fp": fp, "file": "a.py", "line": 1})
    root = {
        "id": 1,
        "body": f"<!-- bob-ai-review-fp {entry} -->\n**P2** finding",
        "user": {"login": "TimeToBuildBob"},
    }
    body = (
        "Not fixing this one. The check exists so that a lookup next to a "
        "create is not credited by accident, and nobody hides a git option "
        "in a variable by accident. It cannot stop deliberate faking anyway: "
        "any script named `safe-pr-create.sh` is credited. Refusing "
        'variables in git steps would drop `git push origin "$BRANCH"`, '
        "which is a normal step before a create.\n\n"
        f'<!-- bob-ai-review-disposition {{"fp": "{fp}", "reason": "rejected"}} -->'
    )
    reply = {
        "id": 2,
        "in_reply_to_id": 1,
        "user": {"login": "TimeToBuildBob"},
        "author_association": "MEMBER",
        "body": body,
    }
    assert not bob.is_rejection(body.split("<!--")[0])
    assert [e["fp"] for e in bob.rejected_findings([root, reply])] == [fp]


def test_other_stamp_keeps_an_earlier_rejection(w):
    """``other`` states no decision, so it does not reopen a rejected finding."""
    replies = ("This is a false positive.", f"Noted.\n\n{stamp('other')}")
    assert len(w.rejected_findings(thread(*replies))) == 1


def test_reply_closing_with_two_stamps_decides_each_finding(w):
    """One reply disposing two findings: the first stamp still counts for its fp."""
    reply = (
        f"Kept: the caller already bounds this.\n\n"
        f"{stamp('rejected')}\n{stamp('rejected', fp='other0000000')}"
    )
    [entry] = w.rejected_findings(thread(reply))
    assert entry["fp"] == FP


def test_stamp_followed_by_prose_then_another_stamp_is_pasted(w):
    reply = (
        f"{stamp('rejected')} but see below.\n\n{stamp('rejected', fp='other0000000')}"
    )
    assert w.rejected_findings(thread(reply)) == []

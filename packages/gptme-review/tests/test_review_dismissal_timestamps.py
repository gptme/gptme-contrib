"""Replayed dismissals carry the time they were said (gptme-contrib#3610).

`dismissed_findings` re-derives every historical rejecting thread on each sweep,
so `merge_suppressions` needs the reply's `created_at` to tell a replayed older
dismissal from a newer one whose thread is no longer readable.
"""

from __future__ import annotations

import json

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _finding_comment(cid, fp, *, in_reply_to_id=None, login="alice-agent"):
    return {
        "id": cid,
        "in_reply_to_id": in_reply_to_id,
        "user": {"login": login},
        "body": (
            "<!-- alice-ai-review-finding -->\n"
            f"<!-- alice-ai-review-fp {json.dumps({'fp': fp})} -->\n"
            "**P1** — something"
        ),
    }


def test_rejected_finding_records_when_the_dismissal_was_said(alice_io):
    w = writer.bind_io(alice_io)
    comments = [
        {
            **_finding_comment(10, "aaa111"),
            "original_commit_id": "a" * 40,
            "created_at": "2026-12-20T09:55:00Z",
        },
        {
            "id": 11,
            "in_reply_to_id": 10,
            "user": {"login": "erik"},
            "created_at": "2026-12-20T10:00:00Z",
            "body": "Dismissed: accepted tradeoff.",
        },
    ]
    entries = w.dismissed_findings("o/r", 7, threads=[], comments=comments)
    assert len(entries) == 1
    assert entries[0]["anchor_at"] == "2026-12-20T09:55:00Z"
    assert entries[0]["head"] == "a" * 40

"""Disposition rows: when a retired AI-review finding stops blocking (ErikBjare/bob#1810)."""

from __future__ import annotations

import json
from types import MappingProxyType

import pytest
from gptme_review import core, writer
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _disposition_thread(w, fp: str, *, outdated: bool | None) -> dict:
    """A resolved, unreplied P1 thread written by the bound reviewer."""
    marker = w.inline_finding_marker()
    prefix = marker.replace("-finding -->", "-fp ")
    body = (
        f"{marker}\n"
        f'{prefix}{{"fp": "{fp}", "file": "billing.py", "line": 42}} -->\n'
        "\U0001f6d1 **P1** — a cancel before the final usage chunk bills only visible output"
    )
    thread = {
        "id": f"PRRT_{fp}",
        "isResolved": True,
        "replyCount": 0,
        "body": body,
        "original_commit_id": "c" * 40,
    }
    if outdated is not None:
        thread["isOutdated"] = outdated
    return thread


@pytest.mark.parametrize(
    ("outdated", "superseded"), [(True, True), (False, False), (None, False)]
)
def test_retirement_supersedes_only_when_the_flagged_lines_changed(
    alice_io, outdated, superseded
):
    """ErikBjare/bob#1810 (gptme/gptme-cloud#1430): a later pass omitting a P1
    retires it into `auto_resolved`, but that alone is not a fix. Only an
    outdated thread (lines changed after posting) is superseded; otherwise the
    row blocks until a reply disposes it."""
    w = writer.bind_io(alice_io)
    fp = "cf0fa961d63c"
    rows = w.build_disposition_rows(
        [_disposition_thread(w, fp, outdated=outdated)], {}, [], auto_resolved={fp}
    )
    assert rows[0]["superseded"] is superseded
    assert rows[0]["blocking"] is (not superseded)
    if not superseded:
        assert "retired by the reviewer on unchanged lines" in rows[0]["shortfall"]


@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("fresh_finding", [False, True])
def test_p2_demotion_on_retired_thread_does_not_hide_reopened_hold(
    alice_io, resolved, fresh_finding
):
    w = writer.bind_io(alice_io)
    fp = "cf0fa961d63c"
    thread = _disposition_thread(w, fp, outdated=False)
    thread["body"] = thread["body"].replace("**P1**", "**P2**")
    thread["isResolved"] = resolved
    demotion = {"fp": fp, "severity": "P2", "non_blocking": True}
    rows = w.build_disposition_rows(
        [thread],
        {},
        [{"fp": fp, "severity": "P2"}] if fresh_finding else [],
        auto_resolved={fp},
        non_blocking_findings=[demotion],
    )
    assert rows[0]["blocking"] is (fresh_finding or not resolved)


@pytest.mark.parametrize("sequence", [list, tuple])
@pytest.mark.parametrize("mapping", [dict, MappingProxyType])
@pytest.mark.parametrize("non_blocking", [False, True])
def test_p2_demotion_accepts_sequences_of_mappings(sequence, mapping, non_blocking):
    finding = mapping({"fp": "finding", "severity": "P2", "non_blocking": non_blocking})
    demotion = mapping({"fp": "finding", "severity": "P2", "non_blocking": True})
    rows = writer.build_disposition_rows(
        [], {}, sequence([finding]), non_blocking_findings=sequence([demotion])
    )
    assert rows[0]["blocking"] is (not non_blocking)
    assert core.disposition_verdict(rows).startswith(
        "Safe" if non_blocking else "Not safe"
    )


def test_p2_reply_and_resolution_clear_without_a_stamp(alice_io):
    w = writer.bind_io(alice_io)
    thread = _disposition_thread(w, "cf0fa961d63c", outdated=False)
    thread["body"] = thread["body"].replace("**P1**", "**P2**")
    rows = w.build_disposition_rows([thread], {})
    assert rows[0]["blocking"]
    thread["replyCount"] = 1
    assert not w.build_disposition_rows([thread], {})[0]["blocking"]


@pytest.mark.parametrize(
    ("published_root", "replies", "covered"),
    [
        (4990253174, 1, True),
        (4990253174, 0, False),
        (1111, 1, False),
        (None, 1, False),
    ],
)
def test_marker_own_outdated_resolved_thread_covers_its_finding(
    alice_io, published_root, replies, covered
):
    """gptme/gptme-contrib#3485 (gptme/gptme#6548 at 00:31Z): the marker lists a
    P2 the author then fixed. The push made its thread outdated, and a
    disposition reply on that thread resolved it. That thread is the one this
    marker published (`finding_comment_ids`), so it still covers the finding.
    Before the fix the #3368 collision guard added an unanchored "not disposed"
    row and the PR read "Not safe to merge — 1 P2 open".

    Still not covered: a thread from an older pass that only collides on `fp`
    (gptme/gptme-cloud#1712), and the own thread resolved with no reply, which
    would otherwise borrow an older thread's fp-keyed stamp."""
    w = writer.bind_io(alice_io)
    fp = "36f8cde49e6e"
    thread = _disposition_thread(w, fp, outdated=True)
    thread["body"] = thread["body"].replace("**P1**", "**P2**")
    thread["root_comment_id"] = 4990253174
    thread["replyCount"] = replies
    dispositions = {
        fp: {
            "fp": fp,
            "reason": "fixed",
            "sha": "9091514c3da3",
            "root_comment_id": 4990253174,
            "created_at": "2026-12-20T01:00:00Z",
        }
    }
    rows = w.build_disposition_rows(
        [thread],
        dispositions,
        [{"fp": fp, "severity": "P2"}],
        finding_comment_ids=(
            {fp: published_root} if published_root is not None else {}
        ),
        completed_at="2026-12-20T00:00:00Z",
        verify_fix=lambda sha, reviewed: True,
    )
    unanchored = [r for r in rows if r.get("unanchored")]
    assert bool(unanchored) is (not covered)
    assert core.disposition_verdict(rows).startswith("Safe" if covered else "Not safe")


@pytest.mark.parametrize("stamp_root", [110, 4990253174, None])
def test_own_thread_requires_its_own_disposition_stamp(alice_io, stamp_root):
    """An ordinary reply cannot borrow a colliding older thread's stamp."""
    w = writer.bind_io(alice_io)
    fp = "36f8cde49e6e"
    own_root = 4990253174
    thread = _disposition_thread(w, fp, outdated=True)
    thread["root_comment_id"] = own_root
    thread["replyCount"] = 1  # e.g. "will fix later", not a disposition
    # REST review-comment input, including a misleading root id in the payload:
    # provenance must come from the reply's actual parent, never stamp content.
    comments = [
        {
            "in_reply_to_id": stamp_root,
            "author_association": "OWNER",
            "created_at": "2026-12-20T01:00:00Z",
            "body": "<!-- alice-ai-review-disposition "
            + json.dumps(
                {
                    "fp": fp,
                    "reason": "fixed",
                    "sha": "abcdef1",
                    "root_comment_id": own_root,
                }
            )
            + " -->",
        }
    ]
    dispositions = w.all_dispositions(comments)
    rows = w.build_disposition_rows(
        [thread],
        dispositions,
        [{"fp": fp, "severity": "P1"}],
        finding_comment_ids={fp: own_root},
        completed_at="2026-12-20T00:00:00Z",
        verify_fix=lambda sha, reviewed: True,
    )
    covered = stamp_root == own_root
    assert bool([row for row in rows if row.get("unanchored")]) is (not covered)
    assert core.disposition_verdict(rows).startswith("Safe" if covered else "Not safe")


@pytest.mark.parametrize("roots", [[110, 4990253174], [4990253174, 110]])
def test_own_disposition_survives_later_colliding_stamp(alice_io, roots):
    w = writer.bind_io(alice_io)
    fp = "36f8cde49e6e"
    thread = _disposition_thread(w, fp, outdated=True)
    thread.update(root_comment_id=4990253174, replyCount=1)
    comments = [
        {
            "in_reply_to_id": root,
            "author_association": "OWNER",
            "created_at": "2026-12-20T01:00:00Z",
            "body": "<!-- alice-ai-review-disposition "
            + json.dumps({"fp": fp, "reason": "fixed", "sha": str(root)})
            + " -->",
        }
        for root in roots
    ]
    rows = w.build_disposition_rows(
        [thread],
        w.all_dispositions(comments),
        [{"fp": fp, "severity": "P1"}],
        finding_comment_ids={fp: 4990253174},
        completed_at="2026-12-20T00:00:00Z",
        verify_fix=lambda sha, reviewed: True,
    )
    assert not any(row.get("unanchored") for row in rows)
    assert rows[0]["disposition"]["sha"] == "4990253174"
    assert core.disposition_verdict(rows).startswith("Safe")


def test_unresolved_own_thread_does_not_borrow_colliding_stamp(alice_io):
    """An open own thread with an ordinary reply stays undisposed when only a
    colliding older thread (a different root) carries the fp's stamp."""
    w = writer.bind_io(alice_io)
    fp = "36f8cde49e6e"
    own_root = 4990253174
    thread = _disposition_thread(w, fp, outdated=False)
    thread.update(root_comment_id=own_root, replyCount=1, isResolved=False)
    comments = [
        {
            "in_reply_to_id": 110,
            "author_association": "OWNER",
            "body": "<!-- alice-ai-review-disposition "
            + json.dumps({"fp": fp, "reason": "fixed"})
            + " -->",
        }
    ]
    rows = w.build_disposition_rows(
        [thread],
        w.all_dispositions(comments),
        [{"fp": fp, "severity": "P1"}],
        finding_comment_ids={fp: own_root},
    )
    assert rows[0]["disposition"] is None
    assert core.disposition_verdict(rows).startswith("Not safe")


@pytest.mark.parametrize(
    "reply_at,completed_at,covered",
    [
        ("2026-12-20T01:00:00Z", "2026-12-20T00:00:00Z", True),
        ("2026-12-19T23:00:00Z", "2026-12-20T00:00:00Z", False),
        ("2026-12-20T00:00:00Z", "2026-12-20T00:00:00Z", False),
        (None, "2026-12-20T00:00:00Z", False),
        ("invalid", "2026-12-20T00:00:00Z", False),
        ("2026-12-20T01:00:00", "2026-12-20T00:00:00Z", False),
        ("2026-12-20T01:00:00Z", None, False),
    ],
)
def test_own_outdated_thread_requires_post_marker_rest_timestamp(
    alice_io,
    reply_at,
    completed_at,
    covered,
):
    w = writer.bind_io(alice_io)
    thread = _disposition_thread(w, "abc123", outdated=True)
    thread.update(root_comment_id=11, replyCount=1)
    comments = [
        {
            "in_reply_to_id": 11,
            "author_association": "OWNER",
            "created_at": reply_at,
            # A payload timestamp cannot substitute for REST provenance.
            "body": '<!-- alice-ai-review-disposition {"fp":"abc123","reason":"fixed",'
            '"sha":"abcdef1","created_at":"2099-01-01T00:00:00Z"} -->',
        }
    ]
    rows = w.build_disposition_rows(
        [thread],
        w.all_dispositions(comments),
        [{"fp": "abc123", "severity": "P1"}],
        finding_comment_ids={"abc123": 11},
        completed_at=completed_at,
        verify_fix=lambda sha, reviewed: True,
    )
    assert bool([row for row in rows if row.get("unanchored")]) is (not covered)
    assert core.disposition_verdict(rows).startswith("Safe" if covered else "Not safe")


@pytest.mark.parametrize("severity", ["P0", "P1"])
def test_unanchored_fixed_claim_reports_missing_provenance_and_can_recover(
    alice_io, severity
):
    """No root means unknown evidence, not a silently accepted fixed claim."""
    w = writer.bind_io(alice_io)
    fp = "cf0fa961d63c"
    finding = {"fp": fp, "severity": severity}
    disposition = {fp: {"fp": fp, "reason": "fixed", "sha": "a" * 40}}
    calls = []

    def verify(sha, reviewed):
        calls.append((sha, reviewed))
        return True

    missing = w.build_disposition_rows([], disposition, [finding], verify_fix=verify)
    assert missing[0]["blocking"]
    assert calls == []
    assert "unverified: fixed disposition has no reviewed commit provenance" in (
        core.render_disposition_table(missing)
    )

    # Once the actual root is available, the same claim is verifiable. Never
    # invent the reviewed commit from the claim or a colliding historical row.
    root = _disposition_thread(w, fp, outdated=False)
    root["body"] = root["body"].replace("**P1**", f"**{severity}**")
    root["replyCount"] = 1
    recovered = w.build_disposition_rows(
        [root], disposition, [finding], verify_fix=verify
    )
    assert not recovered[0]["blocking"]
    assert calls == [("a" * 40, "c" * 40)]

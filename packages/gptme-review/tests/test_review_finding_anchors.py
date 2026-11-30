"""Anchoring published AI-review findings to inline comment ids.

Kept separate from ``test_review_writer.py`` (already at the file-size limit):
the anchor map is what lets the self-merge gate verify a disposition against an
identity the PR author cannot edit (Erik, 2026-11-30).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from gptme_review import finding_anchors, writer
from gptme_review.core import ReviewError
from gptme_review.sweep import sweep_identity


@pytest.fixture
def alice_io():
    return writer.default_io(sweep_identity("alice-agent", "alice-ai-review"))


def _bound_with(alice_io, **overrides):
    return writer.bind_io(SimpleNamespace(**{**vars(alice_io), **overrides}))


# --- finding identity anchor: fp -> root comment id (Erik, 2026-11-30) -------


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


def test_published_finding_comment_ids_omits_an_ambiguous_fingerprint(alice_io):
    """Several of our roots for one fp is ambiguous: omit it so the finding holds.

    Picking one (newest or at-head) is forgeable — the fallback's author filter
    compares against the login shared with the PR author, so a later root with a
    copied fp marker would win. Only create-response ids are trusted without the
    ambiguity check.
    """
    w = _bound_with(alice_io)
    comments = [
        _finding_comment(10, "aaa111"),
        _finding_comment(20, "bbb222"),
        _finding_comment(21, "bbb222"),  # re-posted root: ambiguous -> omitted
        _finding_comment(30, "ccc333", in_reply_to_id=10),  # a reply, not a root
    ]
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}, {"fp": "bbb222"}, {"fp": "ccc333"}, {"fp": "ddd444"}],
        fetch_comments=lambda: comments,
        classify=w._classify_review_comments,
        attempts=1,
    )
    assert ids == {"aaa111": 10}


def test_published_finding_comment_ids_omits_even_a_head_root_when_ambiguous(
    alice_io,
):
    """A root at the reviewed head does not disambiguate: the fp still omits."""
    w = _bound_with(alice_io)
    old = _finding_comment(20, "bbb222")
    old["original_commit_id"] = "old" * 4
    new = _finding_comment(21, "bbb222")
    new["original_commit_id"] = "new" * 4
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "bbb222"}],
        fetch_comments=lambda: [old, new],
        classify=w._classify_review_comments,
        attempts=1,
    )
    assert ids == {}


def test_published_finding_comment_ids_trusts_create_ids_without_ambiguity(alice_io):
    """Create-response ids are authoritative even when the fallback is ambiguous."""
    w = _bound_with(alice_io)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}],
        fetch_comments=lambda: [
            _finding_comment(20, "aaa111"),
            _finding_comment(21, "aaa111"),  # ambiguous fallback, never reached
        ],
        classify=w._classify_review_comments,
        created_ids={"aaa111": 10},
        attempts=1,
    )
    assert ids == {"aaa111": 10}


def test_published_finding_comment_ids_returns_none_when_created_read_failed(alice_io):
    """A refused created-comments read omits the whole map; no body re-read."""
    w = _bound_with(alice_io)

    def boom(repo, number):
        raise AssertionError("must not fall back to the body re-read")

    assert (
        finding_anchors.published_finding_comment_ids(
            [{"fp": "aaa111"}],
            fetch_comments=lambda: boom("o/r", 7),
            classify=w._classify_review_comments,
            created_read_failed=True,
            attempts=1,
        )
        is None
    )


def test_published_finding_comment_ids_returns_none_on_read_failure(alice_io):
    def boom(repo, number):
        raise ReviewError("unreadable")

    w = _bound_with(alice_io, fetch_review_comments=boom)
    assert (
        finding_anchors.published_finding_comment_ids(
            [{"fp": "aaa111"}],
            fetch_comments=lambda: boom("o/r", 7),
            classify=w._classify_review_comments,
            attempts=1,
        )
        is None
    )


def test_fetch_review_comments_strict_raises_on_a_refused_read(alice_io):
    """The anchor path must tell a refused read from an empty one."""
    w = _bound_with(
        alice_io,
        gh_json=lambda *a, **k: None,
        gh_paginated_list=lambda *a, **k: [],
    )
    with pytest.raises(ReviewError):
        w.fetch_review_comments_strict("o/r", 7)
    # The lenient fetch stays [] so the reply-derived signals do not crash.
    assert w.fetch_review_comments("o/r", 7) == []


def test_published_finding_comment_ids_retries_after_a_transient_refusal(alice_io):
    """A 502/rate-limit on the first read must not end anchoring immediately."""
    calls: list[int] = []

    def flaky(repo, number):
        calls.append(1)
        if len(calls) == 1:
            raise ReviewError("502")
        return [_finding_comment(10, "aaa111")]

    w = _bound_with(alice_io)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}],
        fetch_comments=lambda: flaky("o/r", 7),
        classify=w._classify_review_comments,
        attempts=2,
        delay_s=0,
    )
    assert ids == {"aaa111": 10}
    assert len(calls) == 2


def test_published_finding_comment_ids_skips_the_read_without_findings(alice_io):
    def boom(repo, number):
        raise AssertionError("must not read comments without findings")

    def classify(comments):
        raise AssertionError("must not classify without findings")

    assert (
        finding_anchors.published_finding_comment_ids(
            [], fetch_comments=lambda: boom("o/r", 7), classify=classify
        )
        == {}
    )
    assert (
        finding_anchors.published_finding_comment_ids(
            None, fetch_comments=lambda: boom("o/r", 7), classify=classify
        )
        == {}
    )


def test_published_finding_comment_ids_retries_until_anchored(alice_io):
    calls: list[int] = []

    def flaky(repo, number):
        calls.append(1)
        if len(calls) == 1:
            return []
        return [_finding_comment(10, "aaa111")]

    w = _bound_with(alice_io, fetch_review_comments=flaky)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}],
        fetch_comments=lambda: flaky("o/r", 7),
        classify=w._classify_review_comments,
        attempts=2,
        delay_s=0,
    )
    assert ids == {"aaa111": 10}
    assert len(calls) == 2


def test_published_finding_comment_ids_prefers_create_responses(alice_io):
    """Ids from the create responses beat a lagging list that shows a third party."""
    w = _bound_with(alice_io)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}, {"fp": "bbb222"}],
        fetch_comments=lambda: [
            # A third party posted a root with the same fp; the create-response
            # id is authoritative and must win.
            _finding_comment(99, "aaa111", login="attacker"),
        ],
        classify=w._classify_review_comments,
        created_comments=[_finding_comment(10, "aaa111")],
        created_ids={"bbb222": 20},
        attempts=1,
    )
    assert ids == {"aaa111": 10, "bbb222": 20}


def test_published_finding_comment_ids_ignores_third_party_roots_in_fallback(alice_io):
    w = _bound_with(alice_io)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}],
        fetch_comments=lambda: [
            _finding_comment(99, "aaa111", login="attacker"),
        ],
        classify=w._classify_review_comments,
        reviewer_login="alice-agent",
        attempts=1,
    )
    assert ids == {}


def test_published_finding_comment_ids_matches_the_reviewer_login_case_insensitively(
    alice_io,
):
    """GitHub logins are case-insensitive; an exact compare would drop our roots."""
    w = _bound_with(alice_io)
    ids = finding_anchors.published_finding_comment_ids(
        [{"fp": "aaa111"}],
        fetch_comments=lambda: [_finding_comment(10, "aaa111", login="Alice-Agent")],
        classify=w._classify_review_comments,
        reviewer_login="alice-agent",
        attempts=1,
    )
    assert ids == {"aaa111": 10}

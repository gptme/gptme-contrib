"""Anchoring published AI-review findings to inline comment ids.

Kept separate from ``test_review_writer.py`` (already at the file-size limit):
the anchor map is what lets the self-merge gate verify a disposition against an
identity the PR author cannot edit (Erik, 2026-11-30).
"""

from __future__ import annotations

import json
import re
import subprocess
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


# --- file-level re-post anchoring (issue #2698) -----------------------------


class _Lock:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _publish_io(alice_io, fake_run, *, current=None, **extra):
    lock = _Lock()
    w = _bound_with(
        alice_io,
        run=fake_run,
        find_marker_comment=lambda repo, number: current,
        _publication_lock=lambda repo, number: lock,
        **extra,
    )
    return w, lock


def _publish_kwargs(**over):
    base = dict(
        repo="o/r",
        number=7,
        full_sha="a" * 40,
        summary_body="## review",
        final_state={"sha": "a" * 12, "advisories": [{"title": "adv"}]},
        previous_state={},
        inline=[{"path": "x.py", "line": 1, "body": "finding"}],
        existing=None,
    )
    return {**base, **over}


def _file_level_comment(*, fp="abc123", path="x.py"):
    body = (
        "<!-- alice-ai-review-finding -->\n"
        f"<!-- alice-ai-review-fp {json.dumps({'fp': fp})} -->\n"
        "\u26a0\ufe0f **P1** \u2014 unanchored finding\n\n"
        "<sub>File-level thread \u2014 reported location `x.py:99`.</sub>"
    )
    return {"path": path, "body": body}


def _file_level_run(captured, *, file_level_code=0, existing="[[]]"):
    def fake_run(cmd, **kw):
        captured.setdefault("calls", []).append(cmd)
        if cmd[:3] == ["gh", "api", "repos/o/r/issues/7/comments"]:
            return subprocess.CompletedProcess(cmd, 0, "123\n", "")
        if cmd[:3] == ["gh", "api", "repos/o/r/pulls/7/reviews"]:
            captured["review"] = json.loads(kw["input"])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "api", "repos/o/r/pulls/7/comments"]:
            if "--paginate" in cmd:
                return subprocess.CompletedProcess(cmd, 0, existing, "")
            captured["file_level"] = json.loads(kw["input"])
            return subprocess.CompletedProcess(cmd, file_level_code, "", "422 boom")
        if cmd[:2] == ["gh", "api"] and "--method" in cmd:
            captured.setdefault("finalized", True)
            return subprocess.CompletedProcess(cmd, 0, "https://x/1\n", "")
        raise AssertionError(f"unexpected command {cmd}")

    return fake_run


def test_publish_review_anchors_a_reposted_finding_to_its_fresh_thread(alice_io):
    """A resolved same-head thread is re-posted; the marker names the new root."""
    captured: dict = {}
    prior = {"id": 11, "original_commit_id": "a" * 40}
    prior["body"] = _file_level_comment()["body"]
    base = _file_level_run(captured, existing=json.dumps([[prior]]))

    def run(cmd, **kw):
        result = base(cmd, **kw)
        if cmd[:3] == ["gh", "api", "repos/o/r/pulls/7/comments"] and (
            "--paginate" not in cmd
        ):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": 22}), "")
        if "--method" in cmd:
            captured["final"] = next(a for a in cmd if a.startswith("body="))
        return result

    w, _ = _publish_io(
        alice_io,
        run,
        fetch_review_threads=lambda repo, number: [
            {"id": "PRRT_11", "root_comment_id": 11, "isResolved": True}
        ],
    )
    state = {"sha": "a" * 12, "findings": [{"fp": "abc123", "severity": "P1"}]}
    kwargs = _publish_kwargs(inline=[_file_level_comment()], final_state=state)
    assert w.publish_review(**kwargs) is True
    assert re.search(r'"finding_comment_ids": ?\{"abc123": ?22\}', captured["final"])


def test_failed_repost_does_not_clear_reraised_finding_with_old_stamp(alice_io):
    """erbot #3539: failed file-level POST + fallback to the only old root."""
    captured: dict = {}
    prior = _finding_comment(11, "abc123")
    prior["original_commit_id"] = "b" * 40
    base = _file_level_run(captured, file_level_code=1, existing=json.dumps([[prior]]))

    def run(cmd, **kw):
        if "--method" in cmd:
            captured["final"] = next(a for a in cmd if a.startswith("body="))[5:]
        return base(cmd, **kw)

    thread = {
        "id": "PRRT_11",
        "root_comment_id": 11,
        "body": prior["body"],
        "isResolved": True,
        "isOutdated": True,
        "replyCount": 1,
    }
    w, _ = _publish_io(
        alice_io,
        run,
        fetch_review_threads=lambda repo, number: [thread],
        fetch_review_comments_strict=lambda repo, number: [prior],
    )
    state = {"sha": "a" * 12, "findings": [{"fp": "abc123", "severity": "P1"}]}
    assert (
        w.publish_review(
            **_publish_kwargs(
                inline=[_file_level_comment()],
                final_state=state,
            )
        )
        is True
    )
    marker = w.marker_state(captured["final"])
    assert marker["finding_comment_ids"] == {"abc123": 11}
    dispositions = w.all_dispositions(
        [
            {
                "in_reply_to_id": 11,
                "created_at": "2026-01-01T00:00:00Z",
                "body": '<!-- alice-ai-review-disposition {"fp":"abc123","reason":"fixed"} -->',
            }
        ]
    )
    rows = w.build_disposition_rows(
        [thread],
        dispositions,
        marker["findings"],
        finding_comment_ids=marker["finding_comment_ids"],
        completed_at=marker["completed_at"],
    )
    assert any(row.get("unanchored") for row in rows)
    from gptme_review.core import disposition_verdict

    assert disposition_verdict(rows).startswith("Not safe")

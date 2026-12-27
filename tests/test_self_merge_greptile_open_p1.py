"""An open Greptile P0/P1 thread holds a self-merge (gptme-agent-template#206)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from tests.test_self_merge_ai_review_gate import (  # noqa: F401
    _comment,
    _marker,
    evaluate,
    smc,
)


def test_greptile_stale_with_open_p1_thread_blocks_despite_clean_ai_review(
    evaluate: Any,  # noqa: F811
) -> None:
    """gptme-agent-template#206 merged with an open Greptile P1 on an earlier head.

    Greptile had reviewed 166100fc; the author pushed 4d160f4c. Our own reviewer
    scored the new head 5/5, but it only reads the threads of its own findings.
    """
    greptile = {
        "has_review": True,
        "unresolved": 0,
        "total": 0,
        "unresolved_blocking": 1,
    }
    result, _ = evaluate(greptile=greptile, comments=[_comment(_marker())])
    assert result.eligible is False
    assert any("unresolved Greptile P0/P1" in r for r in result.reasons)


def _greptile_thread(body: str, created: str, **kw: Any) -> dict[str, Any]:
    return {
        "isResolved": kw.get("resolved", False),
        "isOutdated": kw.get("outdated", False),
        "comments": {
            "nodes": [
                {
                    "author": {"login": "greptile-apps"},
                    "createdAt": created,
                    "body": body,
                }
            ]
        },
    }


P1_BODY = '<a href=""><img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9"></a> **Pipelines hide failed launches**'
P2_BODY = P1_BODY.replace("p1.svg", "p2.svg").replace('alt="P1"', 'alt="P2"')


def test_greptile_threads_posted_just_before_the_review_submit_count() -> None:
    """Real timestamps of gptme-agent-template#206: thread 11:30:45Z, review 11:30:46Z.

    Greptile posts the inline comments before it submits the review, so a filter
    that drops threads older than `submittedAt` drops the latest cycle's own.
    """
    reviews = [
        {"author": {"login": "greptile-apps"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    threads = [_greptile_thread(P1_BODY, "2026-12-27T11:30:45Z")]
    status = smc.fetch_greptile_status("o/r", 1, review_data=(reviews, threads))
    assert status["unresolved"] == 1
    assert status["total"] == 1
    assert status["unresolved_blocking"] == 1


def test_greptile_blocking_count_ignores_p2_and_resolved_but_not_outdated_threads() -> (
    None
):
    reviews = [
        {"author": {"login": "greptile-apps"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    threads = [
        _greptile_thread(P2_BODY, "2026-12-27T11:30:45Z"),
        _greptile_thread(P1_BODY, "2026-12-27T11:30:45Z", resolved=True),
    ]
    status = smc.fetch_greptile_status("o/r", 1, review_data=(reviews, threads))
    assert status["unresolved_blocking"] == 0


def test_greptile_open_p1_thread_still_blocks_when_outdated() -> None:
    """An unrelated edit or a rebase outdates a thread; only resolving it releases it."""
    reviews = [
        {"author": {"login": "greptile-apps"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    threads = [_greptile_thread(P1_BODY, "2026-12-27T11:30:45Z", outdated=True)]
    status = smc.fetch_greptile_status("o/r", 1, review_data=(reviews, threads))
    assert status["unresolved_blocking"] == 1


def test_greptile_p1_is_recognized_by_alt_text_when_the_badge_address_changes() -> None:
    reviews = [
        {"author": {"login": "greptile-apps"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    body = '<img alt="P1" src="https://example.invalid/new/severity-high.png"> **x**'
    threads = [_greptile_thread(body, "2026-12-27T11:30:45Z")]
    status = smc.fetch_greptile_status("o/r", 1, review_data=(reviews, threads))
    assert status["unresolved_blocking"] == 1


def test_greptile_threads_of_an_older_cycle_stay_out_of_the_cycle_count() -> None:
    reviews = [
        {"author": {"login": "greptile-apps"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    threads = [_greptile_thread(P2_BODY, "2026-12-26T22:23:00Z")]
    status = smc.fetch_greptile_status("o/r", 1, review_data=(reviews, threads))
    assert status["total"] == 0
    assert status["unresolved"] == 0


def test_open_p1_thread_counts_when_greptile_review_is_out_of_the_review_window() -> (
    None
):
    """`reviews(last:50)` can miss Greptile's review while its P1 thread is open.

    With no Greptile review in the window, the summary comment is all that is
    left; the P1 must still be counted from the threads (the same failure as
    gptme-agent-template#206).
    """
    other_reviews = [
        {"author": {"login": "someone"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ] * 50
    threads = [_greptile_thread(P1_BODY, "2026-12-27T11:30:45Z", outdated=True)]
    with patch.object(smc, "run_gh_checked", return_value="5066122316\n"):
        status = smc.fetch_greptile_status(
            "o/r", 1, review_data=(other_reviews, threads)
        )
    assert status == {
        "has_review": True,
        "unresolved": 0,
        "total": 0,
        "unresolved_blocking": 1,
    }


def test_open_p1_thread_is_kept_when_the_summary_comment_lookup_fails() -> None:
    """The unknown result must not drop the P0/P1 count the thread snapshot gave."""
    other_reviews = [
        {"author": {"login": "someone"}, "submittedAt": "2026-12-27T11:30:46Z"}
    ]
    threads = [_greptile_thread(P1_BODY, "2026-12-27T11:30:45Z")]
    with patch.object(smc, "run_gh_checked", return_value=None):
        status = smc.fetch_greptile_status(
            "o/r", 1, review_data=(other_reviews, threads)
        )
    assert status["unknown"] is True
    assert status["unresolved_blocking"] == 1


def test_unknown_greptile_with_open_p1_thread_blocks_despite_clean_ai_review(
    evaluate: Any,  # noqa: F811
) -> None:
    greptile = {
        "has_review": False,
        "unresolved": 0,
        "total": 0,
        "unknown": True,
        "unresolved_blocking": 1,
    }
    result, _ = evaluate(greptile=greptile, comments=[_comment(_marker())])
    assert result.eligible is False
    assert any("unresolved Greptile P0/P1" in r for r in result.reasons)

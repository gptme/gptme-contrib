"""One more review for a head whose answer was discarded as unreadable.

``summary_disclaims_coverage`` discards a review whose own summary says it could
not read the diff. It sometimes hits a summary that only describes the change
("skips the build when the diff is empty"). The matcher stays cautious, because
a missed disclaimer would score 5/5; the head gets a second review instead.
"""

from __future__ import annotations

from collections.abc import Mapping

NON_COVERAGE_REASON = "summary_non_coverage"
#: Reviews one head gets before the discarded answer stands.
MAX_ATTEMPTS = 2


def _attempts(record: Mapping[str, object]) -> int:
    """Attempts in *record*: 1 if it has no count, spent if it is unreadable."""
    attempts = record.get("attempts", 1)
    return attempts if isinstance(attempts, int) else MAX_ATTEMPTS


def retry_due(unreviewable: Mapping[str, object]) -> bool:
    """Whether the head recorded in *unreviewable* still gets another review.

    A diff that is too large stays too large, so only ``summary_non_coverage``
    qualifies.
    """
    return (
        unreviewable.get("reason") == NON_COVERAGE_REASON
        and _attempts(unreviewable) < MAX_ATTEMPTS
    )


def count_attempt(record: dict[str, object], previous: object) -> dict[str, object]:
    """*record* with its attempt number, given the marker's *previous* record."""
    if record["reason"] != NON_COVERAGE_REASON:
        return record
    attempts = 1
    if isinstance(previous, Mapping) and all(
        previous.get(key) == record[key] for key in ("reason", "sha")
    ):
        attempts += _attempts(previous)
    return {**record, "attempts": attempts}


def advice(reason: str, *, retry: bool) -> str:
    """What the public notice tells the author to do."""
    if reason != NON_COVERAGE_REASON:
        return (
            "GitHub will not serve a diff this large over the API, so the reviewer "
            "has nothing to read. This head will not be retried; **push a smaller "
            "head, or split the PR, and the next sweep will pick it up "
            "automatically.**"
        )
    discarded = (
        "The size of this PR is not the problem: the reviewer's answer was discarded. "
    )
    if retry:
        # Not a promise: the sweep skips some authors' PRs and drafts.
        return discarded + (
            "If this PR is reviewed automatically, this head gets one more review; "
            "otherwise **request a review to try again.**"
        )
    return discarded + (
        "This head will not be retried automatically; **a new push or a requested "
        "review starts a fresh one.**"
    )

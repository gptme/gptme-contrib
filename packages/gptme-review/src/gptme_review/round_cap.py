"""Once-per-streak bookkeeping for the round-cap adjudication review.

A round-capped head (``REVIEW_ROUND_CAP`` consecutive heads with an open
P0/P1) whose CI is green and which is mergeable gets ONE adjudication review
instead of waiting for a maintainer. The review is recorded in the marker
history (``adjudicated: true``); any later head of the same blocking streak
finds that entry and stays capped, so "push until it passes" is not a way
around the cap and a failed adjudication escalates to a human.
"""

from __future__ import annotations

from collections.abc import Sequence

#: History key stamped on the entry of the one adjudication review.
ADJUDICATED_KEY = "adjudicated"


def blocking_streak_entries(history: Sequence[dict], head_sha: str) -> list[dict]:
    """History entries of the current blocking streak, newest first.

    Same walk as the host's ``blocking_round_streak`` (one entry per distinct
    head, the current head excluded, a score above 3 or no score ends it),
    returning the entries so their flags can be read.
    """
    seen: set[str] = set()
    entries: list[dict] = []
    for entry in reversed(history):
        sha = str(entry.get("sha") or "")
        if (
            not sha
            or sha in seen
            or head_sha.startswith(sha)
            or sha.startswith(head_sha)
        ):
            continue
        seen.add(sha)
        score = entry.get("score")
        if not isinstance(score, int) or isinstance(score, bool) or score > 3:
            break
        entries.append(entry)
    return entries


def adjudication_spent(history: Sequence[dict], head_sha: str) -> bool:
    """True when this streak, or this very head, already had its adjudication.

    The head check matters under ``--force``: a re-run of the adjudicated head
    must not buy a second review.
    """
    if any(
        entry.get(ADJUDICATED_KEY)
        and head_sha
        and str(entry.get("sha") or "")
        and (
            head_sha.startswith(str(entry["sha"]))
            or str(entry["sha"]).startswith(head_sha)
        )
        for entry in history
    ):
        return True
    return any(
        entry.get(ADJUDICATED_KEY)
        for entry in blocking_streak_entries(history, head_sha)
    )


def p2_rounds_spent(history: Sequence[dict], head_sha: str) -> int:
    """Earlier heads in a row, newest first, whose review found nothing above P2.

    Counts only the heads that had a P2 (score 4): each is a round in which the
    P2s could have been fixed. A clean head (5) neither counts nor ends the run;
    an open P0/P1 or an unscored head ends it.
    """
    seen: set[str] = set()
    rounds = 0
    for entry in reversed(history):
        sha = str(entry.get("sha") or "")
        if (
            not sha
            or sha in seen
            or head_sha.startswith(sha)
            or sha.startswith(head_sha)
        ):
            continue
        seen.add(sha)
        score = entry.get("score")
        if not isinstance(score, int) or isinstance(score, bool) or score < 4:
            break
        rounds += score == 4
    return rounds

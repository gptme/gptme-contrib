"""Fetch a review-thread list, never mistaking "unknown" for "empty".

GitHub's thread list is read by `writer.fetch_review_threads`, whose callers
treat the result as authoritative: reconciliation, suppression memory and
dismissals all read it. Returning `[]` for a page that could not be read makes
a transient 502 look like "no threads", so this module owns the retry policy in
one place (gptme-contrib#3575).
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable

Threads = list[dict]


class ThreadListUnreadable(RuntimeError):
    """No attempt could read the first page of the review-thread list."""


def fetch_thread_list(
    fetch_once: Callable[[], tuple[Threads, int | None, bool]],
    *,
    label: str,
    subject: str,
    max_retries: int = 3,
    retry_delay: float = 5.0,
) -> tuple[Threads, int | None]:
    """Return `(threads, declared_total)` for the first readable attempt.

    `fetch_once` returns `(threads, declared_total, readable)`. An unreadable
    first page is retried, then raises `ThreadListUnreadable` — never an empty
    list. A later unreadable attempt falls back to the last readable result
    instead of discarding it: right after publish, lag and retries coincide, so
    one failed retry must not refuse a run that already has a usable list.
    """
    fallback: tuple[Threads, int | None] | None = None
    for attempt in range(max_retries):
        threads, declared_total, readable = fetch_once()
        if readable:
            fallback = (threads, declared_total)
            if declared_total is None or declared_total <= len(threads):
                return fallback
            reason = (
                f"fetched {len(threads)}/{declared_total} threads — GitHub "
                "eventual-consistency lag (both first: and last: queries missed "
                "a recently-published thread)"
            )
        elif fallback is not None:
            break
        else:
            reason = "the review thread list could not be read"
        if attempt < max_retries - 1:
            print(
                f"WARNING: {label}: {reason}. Retrying in {retry_delay:.0f}s "
                f"(attempt {attempt + 1}/{max_retries}).",
                file=sys.stderr,
            )
            time.sleep(retry_delay)

    if fallback is not None:
        print(
            f"WARNING: {label}: the last attempt could not read the review "
            f"thread list; using the earlier readable result "
            f"({len(fallback[0])} thread(s)).",
            file=sys.stderr,
        )
        return fallback
    raise ThreadListUnreadable(
        f"cannot read review threads for {subject} after {max_retries} "
        "attempt(s); refusing to treat an unreadable thread list as empty"
    )

"""Wait out a refused GitHub read when the verdict in hand cost a model run."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

from gptme_review.core import ReviewError

#: Waits between attempts to re-read the PR before publishing. A refused read is
#: usually the REST quota breaker, which reopens at the end of its window.
POST_ANALYSIS_READ_DELAYS = (30.0, 60.0, 120.0, 240.0)

_T = TypeVar("_T")


def read_before_publish(read: Callable[[], _T], delays: Sequence[float]) -> _T:
    """Return ``read()``, retrying a ``ReviewError`` after each of *delays*."""
    for delay in delays:
        try:
            return read()
        except ReviewError as exc:
            print(
                f"warning: {exc}; keeping the finished review, "
                f"retrying in {delay:.0f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    return read()

"""Recognise a summary-marker change made only by a disposition re-render.

``ai-review-dispose.py`` re-renders the summary after every disposition and
changes nothing but ``dispositions`` (plus the visible note). A review whose
inference straddled that write used to abort at publish with "review marker
changed without completing this run", discarding a finished current-head
review. ``publish_review`` uses this predicate to rebase onto the newer map
instead; any other state change keeps the abort.
"""

from __future__ import annotations

from collections.abc import Mapping


def dispositions_only_change(
    before: Mapping[str, object], after: Mapping[str, object]
) -> bool:
    """True when two parsed marker states differ only in ``dispositions``."""
    if not before or not after:
        return False
    if before.get("dispositions") == after.get("dispositions"):
        return False
    strip = "dispositions"
    return {k: v for k, v in before.items() if k != strip} == {
        k: v for k, v in after.items() if k != strip
    }

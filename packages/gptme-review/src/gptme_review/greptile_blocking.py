"""Count the open Greptile P0/P1 review threads of a PR.

An open P0/P1 holds a merge whichever review cycle or head it was posted on.
An outdated thread (its lines changed, also by an unrelated edit or a rebase)
still counts until someone resolves it.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# Greptile's severity badge, e.g. `badges/p1.svg`, or its alt text `alt="P1"` (so a
# new image address does not switch the rule off). Only P0/P1 hold a merge.
_BLOCKING_BADGE_RE = re.compile(r"badges/p[01]\.svg|alt=[\"']P[01][\"']", re.IGNORECASE)


def count_open_blocking_threads(threads: Iterable[dict[str, Any]]) -> int:
    """Count unresolved threads opened by Greptile with a P0/P1 badge."""
    count = 0
    for thread in threads:
        if thread.get("isResolved", False):
            continue
        comments = (thread.get("comments") or {}).get("nodes") or []
        if not comments:
            continue
        author = (comments[0].get("author") or {}).get("login") or ""
        if "greptile" in author.lower() and _BLOCKING_BADGE_RE.search(
            comments[0].get("body") or ""
        ):
            count += 1
    return count

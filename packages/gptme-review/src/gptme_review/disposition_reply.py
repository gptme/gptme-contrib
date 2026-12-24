"""Whether the replies on a finding thread reject the finding."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence

#: Stamp reasons that reject a finding. ``accepted-tradeoff`` admits the defect,
#: ``fixed`` is a claim (a working fix stops reproducing on its own) and
#: ``other`` states no decision: the finding stays visible for all three.
#: Tuples, so that an unhashable JSON ``reason`` compares instead of raising.
_SUPPRESSING_REASONS = ("rejected", "wontfix")
_DISPOSITION_REASONS = (*_SUPPRESSING_REASONS, "accepted-tradeoff", "fixed", "other")


def _closing_stamp(body: str, stamp_re: re.Pattern[str]) -> dict:
    """The disposition stamp a reply *ends* with, or ``{}``.

    The disposing tool appends its stamp after the prose. A stamp with prose
    after it was pasted or quoted from elsewhere and decides nothing.
    """
    matches = list(stamp_re.finditer(body))
    if not matches:
        return {}
    # Trailing HTML comments are invisible (a host may sign comments with one).
    if re.sub(r"<!--.*?-->", "", body[matches[-1].end() :], flags=re.DOTALL).strip():
        return {}
    try:
        parsed = json.loads(matches[-1].group(1))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def thread_rejects_finding(
    replies: Sequence[str],
    fp: str,
    *,
    stamp_re: re.Pattern[str],
    is_rejection: Callable[[str], bool],
) -> bool:
    """Whether a finding thread's replies, oldest first, leave it rejected.

    *replies* come from trusted authors only (``trusted_reply_bodies``). A reply
    that ends with a stamp for this finding is decided by the stamp ``reason``
    alone. Every other reply keeps the phrase path, so arguing back after a
    stamp counts.
    """
    rejected = False
    for body in replies:
        stamp = _closing_stamp(body, stamp_re)
        reason = stamp.get("reason")
        if str(stamp.get("fp")) == fp and reason in _DISPOSITION_REASONS:
            if reason != "other":  # no decision: keep what was decided before
                rejected = reason in _SUPPRESSING_REASONS
        elif is_rejection(stamp_re.sub("", body)):
            rejected = True
    return rejected

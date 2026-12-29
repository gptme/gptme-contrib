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


def _closing_stamp(body: str, stamp_re: re.Pattern[str], fp: str) -> dict:
    """The stamp for *fp* that a reply *ends* with, or ``{}``.

    The disposing tool appends its stamp after the prose. A stamp with prose
    after it was pasted or quoted from elsewhere and decides nothing. A reply
    may close with several stamps (one per finding), so each is checked on its
    own: the one for *fp* counts even when another stamp follows it.
    """
    for match in reversed(list(stamp_re.finditer(body))):
        # Trailing HTML comments (later stamps, a host signature) are invisible.
        if re.sub(r"<!--.*?-->", "", body[match.end() :], flags=re.DOTALL).strip():
            continue
        try:
            parsed = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and str(parsed.get("fp")) == fp:
            return parsed
    return {}


def thread_rejects_finding(
    replies: Sequence[str],
    fp: str,
    *,
    stamp_re: re.Pattern[str],
    is_rejection: Callable[[str], bool],
    severity: str | None = "P2",
) -> bool:
    """Whether a finding thread's replies, oldest first, leave it rejected.

    *replies* come from trusted authors only (``trusted_reply_bodies``). A reply
    that ends with a stamp for this finding is decided by the stamp ``reason``
    alone. Every other reply keeps the phrase path, so arguing back after a
    stamp counts.
    """
    rejected = False
    for body in replies:
        stamp = _closing_stamp(body, stamp_re, fp)
        reason = stamp.get("reason")
        if reason in _DISPOSITION_REASONS:
            if reason != "other":  # no decision: keep what was decided before
                rejected = reason in _SUPPRESSING_REASONS and not (
                    reason == "rejected" and severity in (None, "P0", "P1")
                )
        elif severity not in (None, "P0", "P1") and is_rejection(
            stamp_re.sub("", body)
        ):
            rejected = True
    return rejected

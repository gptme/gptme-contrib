"""Suppression-ledger bookkeeping: which entry decides a finding.

Split out of :mod:`gptme_review.core` to keep that module from growing past the
file-size ratchet. The rules here are the #3573 fix: an explicit dismissal must
beat an earlier ``why="resolved"`` entry, and both the muting decision and the
diff guard must select through the same function.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from gptme_review.core import matches_entry


def merge_suppressions(
    suppressed: Sequence[dict], new_entries: Iterable[dict]
) -> tuple[list[dict], list[dict]]:
    """Add *new_entries* to the ledger, one per fingerprint; return (ledger, added).

    A known fingerprint is skipped, except that an explicit dismissal replaces
    an earlier ``why="resolved"`` entry (#3573), and a *stamped* re-dismissal
    refreshes the anchor of a standing one — otherwise a human re-dismissing
    the same finding at a newer head could never stop the diff guard from
    reviving it. An unstamped re-dismissal only loses information, so it is
    skipped, and a re-dismissal stamped at the *same* head the ledger already
    holds is a no-op: the callers re-derive one stamped dismissal per rejected
    thread on every sweep, so re-persisting it would report and reorder every
    long-settled dismissal each round.

    ``added`` mirrors ``merged``: an entry replaced later in the same batch is
    dropped from both, so callers never log a suppression that was not
    persisted.
    """
    merged = list(suppressed)
    added: list[dict] = []
    for entry in new_entries:
        fp = entry.get("fp")
        existing = [e for e in merged if e.get("fp") == fp]
        if existing:
            if entry.get("why") == "resolved":
                continue
            standing = any(e.get("why") != "resolved" for e in existing)
            if standing and not entry.get("head"):
                continue
            if any(
                e.get("why") != "resolved"
                and e.get("head")
                and e.get("head") == entry.get("head")
                and (e.get("why") or "dismissed") == (entry.get("why") or "dismissed")
                for e in existing
            ):
                continue
            merged = [e for e in merged if e.get("fp") != fp]
            added = [e for e in added if e.get("fp") != fp]
        merged.append(entry)
        added.append(entry)
    return merged, added


def select_suppression(
    finding: Mapping[str, object],
    suppressed: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    """Pick the entry that decides *finding*, or None if nothing matches.

    The strongest match wins: an explicit dismissal must not be shadowed by an
    earlier ``why="resolved"`` entry for the same finding (#3573). Among several
    non-resolved entries the last one wins, so the diff guard anchors on the
    dismissal a human made most recently rather than an older, superseded one.

    Both the muting decision (``filter_suppressed``) and the diff guard
    (``guarded_filter_suppressed``) must select through this helper: if they
    disagree, the guard checks an anchor the suppression never used.
    """
    chosen: Mapping[str, object] | None = None
    fallback: Mapping[str, object] | None = None
    for entry in suppressed:
        if not matches_entry(finding, entry):
            continue
        if entry.get("why") == "resolved":
            if fallback is None:
                fallback = entry
            continue
        chosen = entry
    return chosen if chosen is not None else fallback

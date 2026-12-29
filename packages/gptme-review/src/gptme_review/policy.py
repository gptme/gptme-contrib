"""Shared policy for deciding which AI-review findings block a merge."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TypedDict

FindingRow = Mapping[str, object]


class Shortfall(TypedDict):
    """One finding that prevents the AI-review gate from accepting the head."""

    fp: str
    severity: str | None
    reason: str


def blocking_shortfall(
    rows: Sequence[FindingRow], *, block_p2: bool = False
) -> list[Shortfall]:
    """Return every finding that remains blocking under the shared policy.

    Producers normalize transport-specific GitHub payloads into rows. This
    function owns the policy: unreadable severity fails closed, and a blocking
    finding stays blocking until explicitly disposed, superseded by the latest
    review, or both replied to and resolved. ``block_p2`` selects whether
    readable P2+ findings are among the blocking ones.

    ``superseded`` means the latest review omitted the finding AND its flagged
    lines changed. A row the reviewer retired on unchanged lines carries
    ``retired_unchanged`` instead, which only sharpens the refusal reason:
    omission by a later pass is not a disposition (ErikBjare/bob#1810).

    Production consumers (self-merge, reviewer verdict/finalization, writer
    rows and sweep) pass ``block_p2=True`` (operator decision 2026-12-07,
    the P2 half of ``clean-is-no-literal-5of5``): an undisposed finding of
    any severity blocks. Rows the reviewer marked ``non_blocking`` (round
    cap, round-2+ test-file demotion) stay exempt, unless a retired thread
    was reopened to restore its hold. The default retains the historical
    P0/P1-only predicate, which skips readable P2+ rows, for callers
    explicitly using that narrower policy.
    """
    shortfalls: list[Shortfall] = []
    for row in rows:
        severity_value = row.get("severity")
        severity = str(severity_value) if severity_value is not None else None
        if (
            severity is not None
            and severity.startswith("P")
            and severity[1:].isdigit()
            and int(severity[1:]) >= 2
            and (
                not block_p2
                or (
                    row.get("non_blocking")
                    and not (row.get("retired_unchanged") and not row.get("isResolved"))
                )
            )
        ):
            continue
        if row.get("superseded"):
            continue
        if row.get("disposition_error"):
            shortfalls.append(
                {
                    "fp": str(row.get("fp") or ""),
                    "severity": severity,
                    "reason": str(row["disposition_error"]),
                }
            )
            continue
        if row.get("disposition"):
            continue
        if (
            severity not in (None, "P0", "P1")
            and row.get("isResolved")
            and bool(row.get("replied"))
        ):
            continue
        label = (
            f"{severity} finding" if severity else "finding with unreadable severity"
        )
        if (
            row.get("isResolved")
            and row.get("replied")
            and severity in (None, "P0", "P1")
        ):
            reason = f"{label} has no verified disposition"
        elif not row.get("isResolved"):
            reason = f"{label} is not resolved"
        elif row.get("retired_unchanged"):
            reason = (
                f"{label} retired by the reviewer on unchanged lines (not "
                "disposed: reply with the fix or the counter-evidence)"
            )
        else:
            reason = f"{label} resolved without a reply (not disposed)"
        shortfalls.append(
            {"fp": str(row.get("fp") or ""), "severity": severity, "reason": reason}
        )
    return shortfalls


def non_blocking_finding_fps(
    marker: Mapping[str, object], *, review_current: bool
) -> set[str]:
    """Explicit P2 demotions from a review validated for the head's diff.

    Currency is supplied by the gate's existing exact-head/equivalent-diff
    predicate, never inferred from an arbitrary older marker. A fresh blocking
    finding overrides historical demotions, just as it does in the writer.
    Reopening a retired thread restores its hold in ``blocking_shortfall``.
    """
    if not review_current:
        return set()
    return {str(entry["fp"]) for entry in carried_non_blocking_findings({}, marker, "")}


def carried_non_blocking_findings(
    previous: Mapping[str, object], final: Mapping[str, object], full_sha: str
) -> list[dict[str, object]]:
    """Retain explicit P2 demotions across omissions, but only on the same head."""
    previous_sha = str(previous.get("sha") or previous.get("publishing_sha") or "")
    sources = [final]
    if len(previous_sha) >= 7 and full_sha.startswith(previous_sha):
        sources.insert(0, previous)
    demotions: dict[str, dict[str, object]] = {}
    for source in sources:
        for key in ("findings", "advisories", "non_blocking_findings"):
            entries = source.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("fp"), str)
                    and entry["fp"]
                    and entry.get("severity") == "P2"
                    and entry.get("non_blocking") is True
                ):
                    demotions[entry["fp"]] = {
                        "fp": entry["fp"],
                        "severity": "P2",
                        "non_blocking": True,
                    }
    # A fresh blocking entry (including a deliberately reopened hold) wins
    # over historical demotion evidence, even when the head has not moved.
    current = final.get("findings")
    if isinstance(current, list):
        for entry in current:
            if isinstance(entry, dict) and not entry.get("non_blocking"):
                demotions.pop(str(entry.get("fp") or ""), None)
    return list(demotions.values())

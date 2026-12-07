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
    function owns the policy: readable P2+ findings never block; unreadable
    severity fails closed; and P0/P1 findings block until explicitly disposed,
    superseded by the latest review, or both replied to and resolved.

    ``superseded`` means the latest review omitted the finding AND its flagged
    lines changed. A row the reviewer retired on unchanged lines carries
    ``retired_unchanged`` instead, which only sharpens the refusal reason:
    omission by a later pass is not a disposition (ErikBjare/bob#1810).

    ``block_p2=True`` is the self-merge gate's rule (operator decision
    2026-12-07, the P2 half of ``clean-is-no-literal-5of5``): an undisposed
    finding of any severity blocks. Rows the reviewer marked ``non_blocking``
    (round cap, round-2+ test-file demotion) stay exempt because they have no
    thread to dispose. The reviewer's own verdict and the sweep keep the
    P0/P1-only rule until they are aligned separately.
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
            and (not block_p2 or row.get("non_blocking"))
        ):
            continue
        if row.get("disposition") or row.get("superseded"):
            continue
        if row.get("isResolved") and bool(row.get("replied")):
            continue
        label = (
            f"{severity} finding" if severity else "finding with unreadable severity"
        )
        if not row.get("isResolved"):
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

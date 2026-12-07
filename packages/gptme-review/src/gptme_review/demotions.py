"""Bind summary-only P2 demotions to the existing threads they retire."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from gptme_review.core import matches_entry


def demoted_thread_identities(
    marker: Mapping[str, object], threads: Sequence[Mapping[str, object]]
) -> list[dict[str, object]]:
    """Retain old fingerprints when a demoted advisory rewords the same defect.

    ``threads`` is the writer's parsed open-finding set. Advisory entries retain
    claim tokens and file/line identity, so use the same matching contract as
    inline reconciliation. Never demote an unreadable or higher-severity thread.
    A published blocking finding takes precedence in the shared policy selector.
    """
    advisories = marker.get("advisories")
    if not isinstance(advisories, list):
        return []
    aliases: dict[str, dict[str, object]] = {}
    for advisory in advisories:
        if (
            not isinstance(advisory, dict)
            or advisory.get("severity") != "P2"
            or advisory.get("non_blocking") is not True
            or not isinstance(advisory.get("tokens"), list)
        ):
            continue
        finding = {**advisory, "body": " ".join(advisory["tokens"])}
        for thread in threads:
            entry = thread.get("entry")
            if (
                thread.get("severity") == "P2"
                and isinstance(entry, Mapping)
                and entry.get("fp")
                and matches_entry(finding, entry)
            ):
                fp = str(entry["fp"])
                aliases[fp] = {"fp": fp, "severity": "P2", "non_blocking": True}
    return list(aliases.values())

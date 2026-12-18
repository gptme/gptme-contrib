"""Bind summary-only P2 demotions to the existing threads they retire."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from gptme_review.core import matches_entry
from gptme_review.logins import login_matches


def demoted_thread_identities(
    marker: Mapping[str, object],
    threads: Sequence[Mapping[str, object]],
    *,
    reviewer_login: str,
    marker_namespace: str,
) -> list[dict[str, object]]:
    """Retain old fingerprints when a demoted advisory rewords the same defect.

    ``threads`` includes resolved threads and their root authors. Advisory entries retain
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
            if not login_matches(
                thread.get("author"),
                reviewer_login,
                author_type=thread.get("author_type"),
            ):
                continue
            body = str(thread.get("body") or "")
            if f"<!-- {marker_namespace}-finding -->" not in body:
                continue
            match = re.search(
                r"<!-- " + re.escape(marker_namespace) + r"-fp (.*?) -->", body
            )
            if not match or not re.search(r"\*\*P2\*\*", body):
                continue
            try:
                entry = json.loads(match.group(1))
            except (ValueError, TypeError):
                continue
            if (
                isinstance(entry, Mapping)
                and entry.get("fp")
                and matches_entry(finding, entry)
            ):
                fp = str(entry["fp"])
                aliases[fp] = {"fp": fp, "severity": "P2", "non_blocking": True}
    return list(aliases.values())

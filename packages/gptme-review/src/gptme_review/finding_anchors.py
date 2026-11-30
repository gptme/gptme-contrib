"""Anchor published AI-review findings to their inline comment ids.

The self-merge gate must verify a disposition's reply against an identity the
PR author cannot edit. The reviewer and the PR author post under the same
GitHub login, so a finding root's authorship proves nothing; the review marker,
written by this pipeline, does (Erik, 2026-11-30).

This module is separate from :mod:`gptme_review.writer` only to keep that
already-oversized file from growing past its pre-commit size budget. It takes
the comment fetch and the classifier as callables so it has no import cycle.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence


def published_finding_comment_ids(
    findings: object,
    *,
    fetch_comments: Callable[[], Sequence[Mapping[str, object]]],
    classify: Callable[
        [Sequence[Mapping[str, object]]],
        tuple[dict[int, dict], dict[int, list[str]]],
    ],
    attempts: int = 3,
    delay_s: float = 2.0,
) -> dict[str, int] | None:
    """``fp -> finding root comment id`` for the fingerprints the marker publishes.

    Fail-closed: ``None`` means the comments could not be read at all and the
    caller omits the key, so every finding holds. A fingerprint with zero or
    more than one root is omitted from the map (that finding holds). New inline
    comments can lag the list endpoint briefly, so the read is retried while
    fingerprints are still missing.
    """
    if not isinstance(findings, list):
        return {}
    fps = {
        str(f.get("fp"))
        for f in findings
        if isinstance(f, Mapping) and isinstance(f.get("fp"), str) and f.get("fp")
    }
    if not fps:
        return {}
    anchored: dict[str, int] = {}
    for attempt in range(max(1, attempts)):
        try:
            comments = fetch_comments()
        except Exception:  # noqa: BLE001 - an unreadable read must not anchor
            return None
        ours, _ = classify(comments)
        by_fp: dict[str, list[int]] = {}
        for cid, entry in ours.items():
            fp = str(entry.get("fp") or "")
            if fp in fps:
                by_fp.setdefault(fp, []).append(cid)
        anchored = {fp: ids[0] for fp, ids in by_fp.items() if len(ids) == 1}
        if len(anchored) >= len(fps) or attempt == max(1, attempts) - 1:
            break
        time.sleep(delay_s)
    return anchored

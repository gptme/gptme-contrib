"""Anchor published AI-review findings to their inline comment ids.

The self-merge gate must verify a disposition's reply against an identity the
PR author cannot edit. The reviewer and the PR author post under the same
GitHub login, so a finding root's authorship proves nothing; the review marker,
written by this pipeline, does (Erik, 2026-11-30).

Anchors come from the *create responses* first: the ids GitHub returns when the
review and its file-level comments are posted. Those ids cannot be forged and
do not lag the list endpoint, so a third party posting a root with the same
fingerprint cannot displace them. Only fingerprints the create responses did
not cover fall back to a re-read of the PR's inline comments, and that fallback
keeps only roots authored by the reviewer identity.

This module is separate from :mod:`gptme_review.writer` only to keep that
already-oversized file from growing past its pre-commit size budget. It takes
the comment fetch and the classifier as callables so it has no import cycle.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence


def review_id_from_create_response(stdout: str) -> int | None:
    """The review id from a ``POST /pulls/{n}/reviews`` response, or ``None``.

    ``None`` means the response could not be parsed; anchoring then falls back
    to re-reading the PR's inline comments.
    """
    try:
        payload = json.loads(stdout or "{}")
    except (ValueError, TypeError):
        return None
    rid = payload.get("id") if isinstance(payload, dict) else None
    return rid if isinstance(rid, int) and rid > 0 else None


def _unique_roots(
    ours: Mapping[int, Mapping[str, object]],
    fps: set[str],
) -> dict[str, int]:
    """``fp -> root id`` for fingerprints that hold exactly one of our roots.

    A fingerprint can carry more than one of our roots: the publisher re-posts a
    finding whose thread is no longer live (a file-level finding whose thread
    sits at an older head, or one whose thread was auto-resolved and then
    regressed). Picking one of several roots is forgeable — the fallback's
    author filter compares against the login shared with the PR author, so a
    later root carrying a copied fingerprint marker would win. An ambiguous
    fingerprint therefore gets **no** anchor and the finding holds (Erik,
    2026-11-30). Only create-response ids are trusted without this check.
    """
    by_fp: dict[str, list[int]] = {}
    for cid, entry in ours.items():
        fp = str(entry.get("fp") or "")
        if fp in fps:
            by_fp.setdefault(fp, []).append(cid)
    return {fp: ids[0] for fp, ids in by_fp.items() if len(ids) == 1}


def _reviewer_root_ids(
    comments: Sequence[Mapping[str, object]],
    classify: Callable[
        [Sequence[Mapping[str, object]]],
        tuple[dict[int, dict], dict[int, list[str]]],
    ],
    reviewer_login: str | None,
) -> dict[int, Mapping[str, object]]:
    """Our finding roots, restricted to *reviewer_login* when it is known.

    The login is shared by every agent on this account, so it cannot separate
    our reviewer from Bob's own comments — but it does exclude a third party
    who posts a root carrying the same fingerprint.
    """
    ours: dict[int, Mapping[str, object]] = {
        cid: entry for cid, entry in classify(comments)[0].items()
    }
    if not reviewer_login:
        return ours
    authors: dict[object, object] = {}
    for comment in comments:
        user = comment.get("user")
        if isinstance(user, Mapping):
            login = user.get("login")
            # GitHub logins compare case-insensitively.
            authors[comment.get("id")] = (
                login.casefold() if isinstance(login, str) else login
            )
    want = reviewer_login.casefold()
    return {cid: entry for cid, entry in ours.items() if authors.get(cid) == want}


def published_finding_comment_ids(
    findings: object,
    *,
    fetch_comments: Callable[[], Sequence[Mapping[str, object]]],
    classify: Callable[
        [Sequence[Mapping[str, object]]],
        tuple[dict[int, dict], dict[int, list[str]]],
    ],
    created_comments: Sequence[Mapping[str, object]] | None = None,
    created_ids: Mapping[str, int] | None = None,
    created_read_failed: bool = False,
    reviewer_login: str | None = None,
    attempts: int = 3,
    delay_s: float = 2.0,
) -> dict[str, int] | None:
    """``fp -> finding root comment id`` for the fingerprints the marker publishes.

    ``created_comments`` is the set of comments GitHub returned for the review
    just posted (``GET pulls/{n}/reviews/{id}/comments``); ``created_ids`` is
    the ``fp -> id`` map parsed from the file-level POST responses. Both are
    authoritative and take precedence over the re-read fallback.

    Fail-closed: ``None`` means nothing could be anchored at all and the caller
    omits the key, so every finding holds. ``created_read_failed`` marks a
    refused created-comments read: the whole map is omitted rather than falling
    back to the body re-read, which is forgeable because the reviewer shares the
    PR author's login. A fingerprint with zero roots is omitted (that finding
    holds). A fingerprint with several of our roots (re-posted after a resolved
    thread or an older-head file-level post) is ambiguous and also omitted — it
    holds — except that create-response ids are trusted without the ambiguity
    check (Erik, 2026-11-30). New inline comments can lag the list endpoint
    briefly, so the read is retried while fingerprints are still missing.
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
    if created_read_failed:
        return None

    anchored: dict[str, int] = {}
    # Create-response ids come straight from the POST that published the
    # finding, so they are trusted without an ambiguity check.
    for fp, cid in (created_ids or {}).items():
        if fp in fps and isinstance(cid, int):
            anchored[fp] = cid
    if created_comments:
        for fp, cid in _unique_roots(
            classify(created_comments)[0], fps - set(anchored)
        ).items():
            anchored.setdefault(fp, cid)
    if len(anchored) >= len(fps):
        return anchored

    comments: Sequence[Mapping[str, object]] | None = None
    for attempt in range(max(1, attempts)):
        try:
            comments = fetch_comments()
        except Exception:  # noqa: BLE001 - an unreadable read must not anchor
            # A transient refusal (rate limit, 5xx, timeout) is exactly the
            # kind of lag the retry exists for; retry, then fail closed.
            comments = None
        if comments is not None:
            ours = _reviewer_root_ids(comments, classify, reviewer_login)
            for fp, cid in _unique_roots(ours, fps - set(anchored)).items():
                anchored.setdefault(fp, cid)
            if len(anchored) >= len(fps):
                break
        if attempt == max(1, attempts) - 1:
            break
        time.sleep(delay_s)
    # Nothing anchored and the last read was unreadable: omit the key entirely
    # so the consumer holds every finding rather than reading an empty map.
    if not anchored and comments is None:
        return None
    return anchored

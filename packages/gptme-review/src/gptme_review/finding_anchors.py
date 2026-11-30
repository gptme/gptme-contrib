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


def _pick_roots(
    ours: Mapping[int, Mapping[str, object]],
    fps: set[str],
    *,
    raw_by_id: Mapping[int, Mapping[str, object]] | None = None,
    head_sha: str | None = None,
) -> dict[str, int]:
    """``fp -> root id``, choosing deterministically when we hold several roots.

    A fingerprint can legitimately carry more than one of our roots: the
    publisher re-posts a finding whose thread is no longer live (a file-level
    finding whose thread sits at an older head, or one whose thread was
    auto-resolved and then regressed). Dropping every such fingerprint would
    hold the finding forever — the deadlock this map exists to prevent. Prefer
    the root posted against *head_sha*; otherwise take the newest root.
    """
    by_fp: dict[str, list[int]] = {}
    for cid, entry in ours.items():
        fp = str(entry.get("fp") or "")
        if fp in fps:
            by_fp.setdefault(fp, []).append(cid)
    picked: dict[str, int] = {}
    for fp, ids in by_fp.items():
        if len(ids) == 1:
            picked[fp] = ids[0]
            continue
        if head_sha and raw_by_id:
            at_head = [
                cid
                for cid in ids
                if str((raw_by_id.get(cid) or {}).get("original_commit_id") or "")
                == head_sha
            ]
            if len(at_head) == 1:
                picked[fp] = at_head[0]
                continue
        if raw_by_id:
            picked[fp] = max(
                ids,
                key=lambda cid: (
                    str((raw_by_id.get(cid) or {}).get("created_at") or ""),
                    cid,
                ),
            )
        else:
            picked[fp] = max(ids)
    return picked


def _by_id(
    comments: Sequence[Mapping[str, object]],
) -> dict[int, Mapping[str, object]]:
    """The comments keyed by their integer id (entries without one dropped)."""
    out: dict[int, Mapping[str, object]] = {}
    for comment in comments:
        cid = comment.get("id")
        if isinstance(cid, int):
            out[cid] = comment
    return out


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
    reviewer_login: str | None = None,
    head_sha: str | None = None,
    attempts: int = 3,
    delay_s: float = 2.0,
) -> dict[str, int] | None:
    """``fp -> finding root comment id`` for the fingerprints the marker publishes.

    ``created_comments`` is the set of comments GitHub returned for the review
    just posted (``GET pulls/{n}/reviews/{id}/comments``); ``created_ids`` is
    the ``fp -> id`` map parsed from the file-level POST responses. Both are
    authoritative and take precedence over the re-read fallback.

    Fail-closed: ``None`` means nothing could be anchored at all and the caller
    omits the key, so every finding holds. A fingerprint with zero roots is
    omitted (that finding holds). A fingerprint with several of our roots
    (re-posted after a resolved thread or an older-head file-level post) is
    anchored to the root at *head_sha*, else the newest, never dropped — a
    dropped anchor is a finding the consumer can never release. New inline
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
    if created_comments:
        for fp, cid in _pick_roots(
            classify(created_comments)[0],
            fps,
            raw_by_id=_by_id(created_comments),
            head_sha=head_sha,
        ).items():
            anchored.setdefault(fp, cid)
    for fp, cid in (created_ids or {}).items():
        if fp in fps and isinstance(cid, int):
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
            for fp, cid in _pick_roots(
                ours,
                fps - set(anchored),
                raw_by_id=_by_id(comments),
                head_sha=head_sha,
            ).items():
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

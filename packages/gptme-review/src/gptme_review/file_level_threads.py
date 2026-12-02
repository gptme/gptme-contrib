"""File-level review threads for findings GitHub will not anchor to a line.

``POST /pulls/{n}/reviews`` rejects a comment object without ``line`` or
``position`` (HTTP 422), which would fail the whole publication — losing the
line-anchored threads and the summary along with it. The single-comment
endpoint accepts ``subject_type=file``, which still creates a resolvable review
thread the disposition step can reply to and resolve.

The bound writer host supplies ``run`` and ``thread_entry`` so these helpers
stay free of module-level I/O state.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

#: Logins whose reply can settle a finding as accepted. Identity, not
#: ``author_association``: the PR author (``TimeToBuildBob``) is also a ``member``,
#: so an association test would let the author wave through its own findings.
#: ``ErikBjare`` is the maintainer account erbot replies from ("erbot review: ...").
TRUSTED_DISPOSITION_LOGINS = frozenset({"ErikBjare"})

#: Phrases in a trusted reply that accept a finding without requiring a fix.
DISPOSITION_PHRASES = (
    "not blocking",
    "non-blocking",
    "accepted as follow-up",
    "accepted as a follow-up",
    "accepted as followup",
    "follow-up owed",
    "won't fix",
    "wontfix",
    "wont fix",
)


def is_trusted_disposition(comment: Mapping[str, object]) -> bool:
    """Whether a reply is a trusted reviewer's acceptance of the finding it answers.

    Bound to the comment author's login, never to the body alone: the same text
    from the PR author must not settle a finding.
    """
    user = comment.get("user")
    login = user.get("login") if isinstance(user, Mapping) else None
    if login not in TRUSTED_DISPOSITION_LOGINS:
        return False
    lowered = str(comment.get("body") or "").lower()
    return any(p in lowered for p in DISPOSITION_PHRASES)


def existing_finding_roots(
    run: Callable[..., Any],
    repo: str,
    number: int,
    full_sha: str,
    thread_entry: Callable[[str], dict | None],
    error: type[Exception],
) -> tuple[dict[str, set[int | None]], set[int]]:
    """``(fp -> thread root ids, dispositioned root ids)`` at ``full_sha``.

    The second element holds the thread roots carrying a reply from a trusted
    reviewer identity that accepts the finding (:func:`is_trusted_disposition`).

    Scoped to the current head on purpose. A fingerprint from an older commit
    must not suppress re-posting: a still-reproducing finding whose earlier
    thread was resolved (without a rejecting reply) has no live thread to
    dispose, and skipping it would hide an unfixed defect behind a stale
    resolution. Re-posting at a new head creates a fresh thread the disposition
    step can act on, matching how line-anchored findings behave.

    Within one head the roots still dedupe a retry of a partially published
    review, except where :func:`live_finding_fps` finds every one resolved. A
    root id of ``None`` is a comment without a readable id; its thread can never
    be shown resolved, so it keeps deduping.

    Read strictly: an unreadable list raises ``error`` rather than returning an
    empty set, because "could not read" must not become permission to post a
    duplicate file-level thread.
    """
    result = run(
        [
            "gh",
            "api",
            f"repos/{repo}/pulls/{number}/comments",
            "--paginate",
            "--slurp",
        ]
    )
    if result.returncode != 0:
        raise error(f"cannot read prior review comments: {result.stderr[-300:]}")
    try:
        pages = json.loads(result.stdout or "[]")
    except (ValueError, TypeError) as exc:
        raise error("cannot decode prior review comments") from exc
    if not isinstance(pages, list):
        raise error("unexpected prior review comments response")
    # ``--slurp`` yields a list of pages; also accept a flat comment list so a
    # host that returns one page unwrapped still works.
    if pages and all(isinstance(c, dict) for c in pages):
        comments = pages
    else:
        comments = [c for page in pages if isinstance(page, list) for c in page]
    # ``in_reply_to_id`` names the comment being replied to, which for a reply
    # to a reply is an intermediate comment, not the thread root. Walk the
    # chain so a nested reply still resolves to the id GraphQL reports as
    # ``root_comment_id``.
    parent_of: dict[int, int | None] = {
        c["id"]: c.get("in_reply_to_id")
        for c in comments
        if isinstance(c.get("id"), int)
    }
    by_id: dict[int, Mapping[str, object]] = {
        c["id"]: c for c in comments if isinstance(c.get("id"), int)
    }
    roots: dict[str, set[int | None]] = {}
    dispositioned: set[int] = set()
    for comment in comments:
        if comment.get("in_reply_to_id") is not None and is_trusted_disposition(
            comment
        ):
            reply_root = _thread_root(comment, parent_of)
            if reply_root is not None:
                dispositioned.add(reply_root)
        entry = thread_entry(str(comment.get("body") or ""))
        if not (entry and entry.get("fp")):
            continue
        # A reply belongs to its root's thread; only roots have one.
        root = _thread_root(comment, parent_of)
        # Head provenance comes from the thread ROOT, never from the reply.
        # GitHub stamps a reply with the head current when the reply was
        # written, so a reply to an older thread would otherwise be attributed
        # to this head and suppress re-posting a still-reproducing finding.
        source = by_id.get(root) if root is not None else None
        if comment.get("in_reply_to_id") is not None:
            # A reply is evidence about THIS finding's thread only when its root
            # carries the same fingerprint. Otherwise it is a quote of our
            # marker on an unrelated (possibly human) thread, and attributing
            # the fingerprint to that root would suppress or spuriously re-post
            # the finding based on a thread that is not its own.
            root_entry = thread_entry(str(source.get("body") or "")) if source else None
            # A root absent from the fetched pages yields no entry, so a reply
            # to an unprovable ancestor is dropped here too.
            if not (root_entry and str(root_entry.get("fp")) == str(entry["fp"])):
                continue
        source = source or comment
        # GitHub moves ``commit_id`` forward as the PR head moves; only
        # ``original_commit_id`` is immutable provenance for the head the
        # thread was posted against (see writer._comment_posting_heads).
        posted_head = str(
            source.get("original_commit_id") or source.get("commit_id") or ""
        )
        if posted_head != full_sha:
            continue
        roots.setdefault(str(entry["fp"]), set()).add(root)
    return roots, dispositioned


def _thread_root(
    comment: Mapping[str, object], parent_of: Mapping[int, int | None]
) -> int | None:
    """The thread's root comment id, walking nested replies to the top.

    ``None`` is a comment without a readable id. A parent missing from
    ``parent_of`` (for example a root older than the fetched pages) is treated
    as the root: it is the closest ancestor we can prove.
    """
    parent = comment.get("in_reply_to_id")
    root = comment.get("id")
    seen: set[int] = set()
    while isinstance(parent, int) and parent not in seen:
        seen.add(parent)
        root = parent
        parent = parent_of.get(parent)
    return root if isinstance(root, int) else None


def live_finding_fps(
    roots: Mapping[str, Collection[int | None]],
    wanted: Collection[str],
    fetch_threads: Callable[[], Sequence[Mapping[str, object]]],
    dispositioned: Collection[int] = (),
) -> set[str]:
    """Fingerprints in *wanted* that are already posted and must not be re-posted.

    A fingerprint is dropped only when EVERY thread carrying it at this head is
    positively resolved: a finding that still reproduces then has no live thread
    for the disposition step, so it needs a fresh one. A settled argument never
    gets this far, because a rejecting reply mutes the finding upstream
    (``filter_suppressed``). Resolution alone does not settle it.

    Threads are read only when a *wanted* fingerprint is already posted, so an
    ordinary publication costs no extra GraphQL call. They are read at publish
    time rather than reused from the start of the review, which can be tens of
    minutes older.

    A fingerprint with a thread in *dispositioned* (a trusted reviewer accepted
    it) is never re-posted, resolved or not: re-raising it would turn a finding
    the reviewer already accepted as a follow-up back into a merge blocker.

    A thread whose state cannot be read counts as live: "could not read" must
    not become permission to stack a duplicate thread.
    """
    relevant = set(roots) & set(wanted)
    colliding = {
        fp
        for fp in wanted
        if fp in roots and not any(r in dispositioned for r in roots[fp])
    }
    if not colliding:
        return relevant
    try:
        threads = fetch_threads()
    except Exception as exc:  # noqa: BLE001 - must not abort a publication
        print(f"warning: cannot read review threads: {exc}", file=sys.stderr)
        threads = []
    resolved = {
        t.get("root_comment_id"): bool(t.get("isResolved"))
        for t in threads
        if t.get("root_comment_id") is not None
    }
    unknown = {fp for fp in colliding if any(r not in resolved for r in roots[fp])}
    if unknown:
        print(
            f"warning: cannot read thread state for {len(unknown)} file-level "
            "finding(s) already posted at this head; not re-posting them",
            file=sys.stderr,
        )
    reposting = {
        fp for fp in colliding if all(resolved.get(root, False) for root in roots[fp])
    }
    return relevant - reposting


def post_file_level_comments(
    run: Callable[..., Any],
    repo: str,
    number: int,
    full_sha: str,
    comments: Sequence[Mapping[str, object]],
    thread_entry: Callable[[str], dict | None],
    error: type[Exception],
    fetch_threads: Callable[[], Sequence[Mapping[str, object]]] | None = None,
) -> tuple[int, int, dict[str, int]]:
    """Post unanchored findings as file-level review comments.

    ``fetch_threads`` is optional so a host that does not need live-thread
    resolution keeps calling this with the older signature; without it every
    colliding fingerprint counts as unreadable and keeps deduping (fail-closed).

    A finding with a live thread at this head is skipped; one whose same-head
    threads are all resolved gets a fresh thread (see :func:`live_finding_fps`).

    Returns ``(posted, failed, created_ids)`` where ``created_ids`` maps each
    successfully posted fingerprint to the comment id GitHub returned in the
    create response. Those ids are authoritative anchors for the review marker
    (a third party cannot forge a create response); failures are counted, never
    raised, so one bad comment cannot discard the whole publication.
    """
    try:
        roots, dispositioned = existing_finding_roots(
            run, repo, number, full_sha, thread_entry, error
        )
    except error as exc:
        print(
            f"warning: {exc}; leaving {len(comments)} file-level finding(s) in "
            "the summary only",
            file=sys.stderr,
        )
        return 0, len(comments), {}
    entries = [thread_entry(str(comment.get("body") or "")) for comment in comments]
    wanted = {str(e["fp"]) for e in entries if e and e.get("fp")}
    already = live_finding_fps(
        roots, wanted, fetch_threads or (lambda: []), dispositioned
    )
    posted = failed = 0
    created_ids: dict[str, int] = {}
    for comment, entry in zip(comments, entries):
        body = str(comment.get("body") or "")
        fp = str(entry["fp"]) if entry and entry.get("fp") else None
        if fp and fp in already:
            continue
        payload = {
            "subject_type": "file",
            "path": str(comment.get("path") or ""),
            "commit_id": full_sha,
            "body": body,
        }
        result = run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/comments",
                "--input",
                "-",
            ],
            input=json.dumps(payload),
        )
        if result.returncode != 0:
            failed += 1
            print(
                f"error posting file-level finding thread: {result.stderr[-300:]}",
                file=sys.stderr,
            )
        else:
            posted += 1
            if fp:
                already.add(fp)
                cid = _created_comment_id(result)
                if cid is not None:
                    created_ids[fp] = cid
    return posted, failed, created_ids


def _created_comment_id(result: Any) -> int | None:
    """The comment id from a successful create response, or ``None``.

    ``None`` means the response could not be parsed, so that fingerprint has no
    authoritative anchor and the caller falls back to the re-read path.
    """
    try:
        payload = json.loads(result.stdout or "{}")
    except (ValueError, TypeError):
        return None
    cid = payload.get("id") if isinstance(payload, dict) else None
    return cid if isinstance(cid, int) and cid > 0 else None

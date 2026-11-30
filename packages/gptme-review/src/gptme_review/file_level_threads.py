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
from collections.abc import Callable, Mapping, Sequence
from typing import Any


def existing_finding_fps(
    run: Callable[..., Any],
    repo: str,
    number: int,
    full_sha: str,
    thread_entry: Callable[[str], dict | None],
    error: type[Exception],
) -> set[str]:
    """Fingerprints already present on a review thread at ``full_sha``.

    Scoped to the current head on purpose. A fingerprint from an older commit
    must not suppress re-posting: a still-reproducing finding whose earlier
    thread was resolved (without a rejecting reply) has no live thread to
    dispose, and skipping it would hide an unfixed defect behind a stale
    resolution. Re-posting at a new head creates a fresh thread the disposition
    step can act on, matching how line-anchored findings behave.

    Within one head the dedupe still holds, so a partially published review can
    be retried without stacking duplicate file-level threads.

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
    fps: set[str] = set()
    for comment in comments:
        # GitHub moves ``commit_id`` forward as the PR head moves; only
        # ``original_commit_id`` is immutable provenance for the head the
        # thread was posted against (see writer._comment_posting_heads).
        posted_head = str(
            comment.get("original_commit_id") or comment.get("commit_id") or ""
        )
        if posted_head != full_sha:
            continue
        entry = thread_entry(str(comment.get("body") or ""))
        if entry and entry.get("fp"):
            fps.add(str(entry["fp"]))
    return fps


def post_file_level_comments(
    run: Callable[..., Any],
    repo: str,
    number: int,
    full_sha: str,
    comments: Sequence[Mapping[str, object]],
    thread_entry: Callable[[str], dict | None],
    error: type[Exception],
) -> tuple[int, int]:
    """Post unanchored findings as file-level review comments.

    Returns ``(posted, failed)``; failures are counted, never raised, so one
    bad comment cannot discard the whole publication.
    """
    try:
        already = existing_finding_fps(run, repo, number, full_sha, thread_entry, error)
    except error as exc:
        print(
            f"warning: {exc}; leaving {len(comments)} file-level finding(s) in "
            "the summary only",
            file=sys.stderr,
        )
        return 0, len(comments)
    posted = failed = 0
    for comment in comments:
        body = str(comment.get("body") or "")
        entry = thread_entry(body)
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
    return posted, failed

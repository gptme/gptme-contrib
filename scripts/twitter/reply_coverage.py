"""Recognise replies that already answer a tweet as part of a longer message."""

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any


def same_author_run(thread: list[dict], tweet_id: str) -> set[str]:
    """Return ``tweet_id`` plus the self-replies it is chained to in ``thread``.

    Consecutive tweets by one author are one message split over several ids.
    """
    authors: dict[str, str] = {}
    for tweet in thread:
        author = str(tweet.get("author") or "").lower()
        if tweet.get("id") is not None and author not in ("", "unknown"):
            authors[str(tweet["id"])] = author
    children: dict[str, set[str]] = {}
    for tweet in thread:
        child, parent = str(tweet.get("id")), str(tweet.get("replied_to_id"))
        if child in authors and authors.get(child) == authors.get(parent):
            children.setdefault(parent, set()).add(child)
    links: dict[str, set[str]] = {}
    for parent, replies in children.items():
        # A fork does not establish which reply continues the parent's message.
        # Keep each branch separate rather than suppressing sibling messages.
        if len(replies) == 1:
            child = next(iter(replies))
            links.setdefault(child, set()).add(parent)
            links.setdefault(parent, set()).add(child)

    run = {tweet_id}
    pending = [tweet_id]
    while pending:
        for linked in links.get(pending.pop(), set()) - run:
            run.add(linked)
            pending.append(linked)
    return run


def message_key(draft: Any) -> str | None:
    """Name the message a reply answers, shared by every tweet of its run.

    The key is the earliest tweet of the self-reply run, so concurrent workers
    answering different halves of one message agree on it. ``None`` for drafts
    that are not replies.
    """
    if draft.in_reply_to is None:
        return None
    original = (draft.context or {}).get("original_tweet") or {}
    thread = original.get("thread_context") or []
    run = same_author_run(thread, str(draft.in_reply_to))
    return min(run, key=lambda tweet_id: (len(tweet_id), tweet_id))


def find_replies_covering_message(
    tweets_dir: Path,
    tweet_id: str,
    list_files: Callable[[Path], Iterable[Path]],
    load: Callable[[Path], Any],
    statuses: Iterable[str] = ("posted", "approved", "new", "review"),
) -> dict[str, list[Path]]:
    """Find replies to another part of the same message as ``tweet_id``.

    A reply covers ``tweet_id`` only if the thread context it was written from
    already showed it in the same self-reply run as the tweet it answered, so a
    follow-up posted afterwards stays answerable. Context backfilled onto an
    older cached reply is not what that reply saw and never counts. Rejected drafts answered
    nothing and are ignored. ``statuses`` limits which draft folders count.
    Returns ``{status: [draft paths]}``.
    """
    covering: dict[str, list[Path]] = {}
    for status in statuses:
        status_dir = tweets_dir / status
        if not status_dir.exists():
            continue
        for draft_path in list_files(status_dir):
            try:
                draft = load(draft_path)
                if draft.in_reply_to is None or str(draft.in_reply_to) == tweet_id:
                    continue
                original = (draft.context or {}).get("original_tweet") or {}
                if original.get("thread_context_backfilled"):
                    # Context fetched after the reply was written says nothing
                    # about what the reply saw, so it cannot show coverage.
                    continue
                thread = original.get("thread_context") or []
                if tweet_id in same_author_run(thread, str(draft.in_reply_to)):
                    covering.setdefault(status, []).append(draft_path)
            except Exception:
                continue
    return covering

"""Persist editorial evidence without discarding earlier draft decisions."""

from datetime import datetime


def review_record(draft, review_result, digest: str) -> dict:
    """Snapshot exactly what the editor saw and decided."""
    return {
        "reviewed_at": datetime.now().isoformat(),
        "content_digest": digest,
        "text": draft.text,
        "thread": list(draft.thread),
        "editorial_decision": getattr(review_result, "editorial_decision", "rework"),
        "recommendation": review_result.recommendation,
        "reasoning": getattr(review_result, "reasoning", ""),
        "improvements": review_result.improvements,
        "criteria_results": {
            key: {"passed": result.passed, "notes": result.notes}
            for key, result in review_result.criteria_results.items()
        },
    }


def draft_content_digest(
    text: str, thread: list[str] | None = None, draft_type: str = "tweet"
) -> str:
    """Bind approval to authored text/thread, publication type and policy.

    Hand edits must not reuse a score for different text or a reply converted
    into an original. Old policy digests intentionally require a fresh review.
    """
    import hashlib

    payload = (
        "editorial-v3\x00"
        + draft_type
        + "\x00"
        + text
        + "\x00"
        + "\x00".join(thread or [])
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

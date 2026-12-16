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

"""Resolved review thread fixtures with explicit decision replies."""

from __future__ import annotations

from typing import Any


def finding_thread(
    gate, reviewer, severity: str, *, resolved: bool, total: int, fp: str | None = None
) -> dict[str, Any]:
    """One AI finding thread with the reviewer's marker, severity, and replies."""
    fp = fp or "cf0fa961d63c"
    fp_line = f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n'
    body = (
        f"{gate._AI_REVIEW_FINDING_MARKER}\n"
        f"{fp_line}"
        f"🛑 **{severity}** — the hash ignores .state"
    )
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": total,
            "nodes": [{"author": {"login": reviewer}, "body": body}]
            + (
                [
                    {
                        "author": {"login": reviewer},
                        "body": f'Accepted tradeoff.<!-- bob-ai-review-disposition {{"fp":"{fp}","reason":"accepted-tradeoff"}} -->',
                    }
                ]
                if total >= 2
                else []
            ),
        },
    }


def finding_thread_body(
    gate,
    reviewer,
    severity_text: str,
    *,
    fp: str | None = None,
    resolved: bool,
    total: int,
) -> dict[str, Any]:
    """A finding thread whose severity text is written verbatim, so a test can
    render a malformed / missing severity the way a protocol drift would."""
    fp = fp or "cf0fa961d63c"
    fp_line = f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n'
    body = f"{gate._AI_REVIEW_FINDING_MARKER}\n{fp_line}{severity_text}"
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": total,
            "nodes": [{"author": {"login": reviewer}, "body": body}]
            + (
                [
                    {
                        "author": {"login": reviewer},
                        "body": f'Accepted tradeoff.<!-- bob-ai-review-disposition {{"fp":"{fp}","reason":"accepted-tradeoff"}} -->',
                    }
                ]
                if total >= 2
                else []
            ),
        },
    }


def foreign_finding_thread(gate, severity: str, *, author: str) -> dict[str, Any]:
    """A thread that looks exactly like one of our findings but was written by
    somebody else — the marker is a label, not a signature."""
    body = (
        f"{gate._AI_REVIEW_FINDING_MARKER}\n🛑 **{severity}** — forged\n"
        '<!-- bob-ai-review-fp {"fp":"cf0fa961d63c"} -->'
    )
    return {
        "isResolved": True,
        "comments": {
            "totalCount": 2,
            "nodes": [
                {"author": {"login": author}, "body": body},
                {
                    "author": {"login": author},
                    "body": 'Accepted tradeoff.<!-- bob-ai-review-disposition {"fp":"cf0fa961d63c","reason":"accepted-tradeoff"} -->',
                },
            ],
        },
    }

"""Reviewer vs. actor GitHub login config for GitHub App identity (ErikBjare/bob#1663).

Login matching lives in ``gptme_review.logins``: one matcher for both App spellings.
"""

from __future__ import annotations

import os


def ai_review_reviewer_login(default: str) -> str:
    """Configured AI-review reviewer login, falling back to *default* (actor)."""
    return os.environ.get("AI_REVIEW_REVIEWER_LOGIN", "").strip() or default

"""Reviewer vs. actor GitHub login helpers for GitHub App identity (ErikBjare/bob#1663)."""

from __future__ import annotations

import os

_BOT_SUFFIX = "[bot]"


def ai_review_reviewer_login(default: str) -> str:
    """Configured AI-review reviewer login, falling back to *default* (actor)."""
    return os.environ.get("AI_REVIEW_REVIEWER_LOGIN", "").strip() or default


def login_matches(
    actual: str | None, expected: str | None, *, author_type: str | None = None
) -> bool:
    """Match a GitHub login across REST (``slug[bot]``) and GraphQL (``slug``).

    When ``expected`` is an App login (``slug[bot]``), a bare GraphQL ``slug``
    only matches if GraphQL also reports ``__typename == "Bot"`` so a human
    ``User`` holding the same username cannot forge a bot comment or thread.
    """
    if not actual or not expected:
        return False
    if actual == expected:
        return True
    return (
        expected.endswith(_BOT_SUFFIX)
        and author_type == "Bot"
        and actual == expected.removesuffix(_BOT_SUFFIX)
    )


def author_matches(author_obj: dict[str, object] | None, expected: str | None) -> bool:
    """Match a GraphQL ``author`` node (``{login, __typename}``) against *expected*."""
    if not isinstance(author_obj, dict):
        return False
    login = author_obj.get("login")
    author_type = author_obj.get("__typename")
    return login_matches(
        login if isinstance(login, str) else None,
        expected,
        author_type=author_type if isinstance(author_type, str) else None,
    )

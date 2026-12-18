"""Tests for GitHub App login matching in gptme_review.sweep (ErikBjare/bob#1663)."""

from __future__ import annotations

import pytest
from gptme_review.sweep import (
    _is_reviewer_comment,
    marker_payload,
    marker_state,
    pending_review_request,
    sweep_identity,
)


def test_sweep_identity_accepts_app_bot_login() -> None:
    ident = sweep_identity("bob-reviewer[bot]", "bob-ai-review")
    assert ident.login == "bob-reviewer[bot]"
    assert ident.graphql_login == "bob-reviewer"
    assert ident.logins() == frozenset({"bob-reviewer[bot]", "bob-reviewer"})


def test_sweep_identity_rejects_malformed_bot_login() -> None:
    with pytest.raises(ValueError, match="not a GitHub login"):
        sweep_identity("[bot]", "bob-ai-review")
    with pytest.raises(ValueError, match="not a GitHub login"):
        sweep_identity("-bad[bot]", "bob-ai-review")
    with pytest.raises(ValueError, match="not a GitHub login"):
        sweep_identity("bob[bot][bot]", "bob-ai-review")


def test_trigger_re_for_app_and_user_logins() -> None:
    app_ident = sweep_identity("bob-reviewer[bot]", "bob-ai-review")
    assert app_ident.trigger_re().search("@bob-reviewer review")
    assert app_ident.trigger_re().search("@bob-reviewer[bot] review")
    assert not app_ident.trigger_re().search("@other-bot review")

    user_ident = sweep_identity("TimeToBuildBob", "bob-ai-review")
    assert user_ident.trigger_re().search("@TimeToBuildBob review")
    assert not user_ident.trigger_re().search("@TimeToBuildBob[bot] review")


def test_is_reviewer_comment_app_login_rest_and_graphql() -> None:
    ident = sweep_identity("bob-reviewer[bot]", "bob-ai-review")

    # REST shape: user.login == "slug[bot]"
    assert _is_reviewer_comment({"user": {"login": "bob-reviewer[bot]"}}, ident)
    assert _is_reviewer_comment(
        {"user": {"login": "Bob-Reviewer[bot]", "type": "Bot"}}, ident
    )

    # GraphQL shape: author.login == "slug", __typename == "Bot"
    assert _is_reviewer_comment(
        {"author": {"login": "bob-reviewer", "__typename": "Bot"}}, ident
    )
    # Adapted REST/GraphQL shape with user.type == "Bot"
    assert _is_reviewer_comment(
        {"user": {"login": "bob-reviewer", "type": "Bot"}}, ident
    )

    # Human User holding the same bare slug must NOT match
    assert not _is_reviewer_comment(
        {"author": {"login": "bob-reviewer", "__typename": "User"}}, ident
    )
    assert not _is_reviewer_comment(
        {"user": {"login": "bob-reviewer", "type": "User"}}, ident
    )
    assert not _is_reviewer_comment({"user": {"login": "bob-reviewer"}}, ident)

    # Different account (e.g. PR author forging a marker) must NOT match
    assert not _is_reviewer_comment({"user": {"login": "TimeToBuildBob"}}, ident)


def test_marker_payload_ignores_forged_actor_and_accepts_app() -> None:
    ident = sweep_identity("bob-reviewer[bot]", "bob-ai-review")
    comments = [
        {
            "id": 1,
            "user": {"login": "TimeToBuildBob", "type": "User"},
            "updated_at": "2026-12-18T10:05:00Z",
            "body": '<!-- bob-ai-review {"sha": "forged", "score": 5} -->',
        },
        {
            "id": 2,
            "user": {"login": "bob-reviewer", "type": "User"},
            "updated_at": "2026-12-18T10:04:00Z",
            "body": '<!-- bob-ai-review {"sha": "human-spoof", "score": 5} -->',
        },
        {
            "id": 3,
            "author": {"login": "bob-reviewer", "__typename": "Bot"},
            "updated_at": "2026-12-18T10:00:00Z",
            "body": '<!-- bob-ai-review {"sha": "realsha", "score": 4} -->',
        },
    ]
    payload, comment = marker_payload(comments, ident)
    assert comment is not None
    assert comment["id"] == 3
    assert payload["sha"] == "realsha"


def test_pending_review_request_with_app_login() -> None:
    ident = sweep_identity("bob-reviewer[bot]", "bob-ai-review")
    comments = [
        {
            "id": 10,
            "user": {"login": "ErikBjare", "type": "User"},
            "author_association": "OWNER",
            "created_at": "2026-12-18T10:00:00Z",
            "body": "@bob-reviewer review",
        },
        {
            "id": 11,
            "user": {"login": "bob-reviewer[bot]", "type": "Bot"},
            "created_at": "2026-12-18T10:01:00Z",
            "updated_at": "2026-12-18T10:01:00Z",
            "body": '<!-- bob-ai-review {"sha": "abc123", "score": 5} -->',
        },
    ]
    sha, served = marker_state(comments, ident)
    assert sha == "abc123"
    assert served == "2026-12-18T10:01:00Z"
    assert pending_review_request(comments, served, ident) is None
    assert pending_review_request(comments[:1], None, ident) == comments[0]

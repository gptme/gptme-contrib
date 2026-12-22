"""A comment or review posted on GitHub is a ``github_post`` deliverable.

Without it, a session whose only external action was a comment/review leaves
nothing but journal/task commits and classifies as maintenance_motion.
"""

import json

import pytest

from gptme_sessions.signals import extract_signals_cc

COMMENT_URL = "https://github.com/example/project/pull/7#issuecomment-123456"
REVIEW_URL = "https://github.com/example/project/pull/7#pullrequestreview-99"
REPLY_URL = "https://github.com/example/project/pull/7#discussion_r555"


def _session(cmd: str, output: str, *, is_error: bool = False) -> list[dict]:
    return [
        {
            "type": "assistant",
            "timestamp": "2026-12-22T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": cmd}}
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-22T10:00:01.000Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "is_error": is_error,
                        "content": output,
                    }
                ],
            },
        },
    ]


def _posts(signals: dict) -> list[str]:
    return [d["value"] for d in signals["deliverable_details"] if d["kind"] == "github_post"]


@pytest.mark.parametrize(
    "cmd,output,expected",
    [
        ("gh pr comment 7 --repo example/project --body hi", COMMENT_URL + "\n", COMMENT_URL),
        ("gh issue comment 7 --repo example/project -b hi", COMMENT_URL, COMMENT_URL),
        (
            "gh api repos/example/project/pulls/7/reviews -f body=x -f event=COMMENT",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
            REVIEW_URL,
        ),
        (
            "gh api repos/example/project/pulls/7/comments/55/replies -f body=x",
            json.dumps({"id": 555, "html_url": REPLY_URL}),
            REPLY_URL,
        ),
    ],
)
def test_successful_post_is_a_deliverable(cmd, output, expected):
    signals = extract_signals_cc(_session(cmd, output))
    assert _posts(signals) == [expected]
    assert expected in signals["deliverables"]
    detail = next(d for d in signals["deliverable_details"] if d["value"] == expected)
    assert detail["evidence"]["action"] == "gh_post"


def test_failed_post_is_not_a_deliverable():
    signals = extract_signals_cc(
        _session("gh pr comment 7 --body hi", "HTTP 403: Resource not accessible", is_error=True)
    )
    assert _posts(signals) == []


def test_post_without_permalink_is_not_a_deliverable():
    # `gh pr review` prints no URL; no evidence, no deliverable.
    signals = extract_signals_cc(_session("gh pr review 7 --comment --body x", ""))
    assert _posts(signals) == []


def test_read_listing_of_others_comments_is_not_a_deliverable():
    signals = extract_signals_cc(
        _session(
            "gh api repos/example/project/issues/7/comments",
            json.dumps([{"html_url": COMMENT_URL}]),
        )
    )
    assert _posts(signals) == []


def test_quoted_url_in_post_output_is_not_a_second_post():
    out = f"warning: see {REVIEW_URL} for context\n{COMMENT_URL}\n"
    signals = extract_signals_cc(_session("gh pr comment 7 --body hi", out))
    assert _posts(signals) == [COMMENT_URL]


def test_pr_create_is_not_a_github_post():
    signals = extract_signals_cc(
        _session(
            "gh pr create --repo example/project", "https://github.com/example/project/pull/8\n"
        )
    )
    assert _posts(signals) == []

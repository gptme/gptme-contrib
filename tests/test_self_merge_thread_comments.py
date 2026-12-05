from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts/github/self-merge-check.py"
spec = importlib.util.spec_from_file_location(
    "self_merge_thread_comments_check", MODULE_PATH
)
assert spec and spec.loader
self_merge_check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = self_merge_check
spec.loader.exec_module(self_merge_check)


def complete(thread: dict[str, Any]) -> bool:
    return bool(
        self_merge_check._load_review_module(
            "thread_comments"
        ).fetch_remaining_thread_comments(thread, self_merge_check.run_gh)
    )


def test_disposition_stamp_survives_paginated_thread_comments() -> None:
    fp = "cf0fa961d63c"
    stamp = f'<!-- bob-ai-review-disposition {{"fp": "{fp}"}} -->'
    thread = {
        "id": "PRRT_test",
        "comments": {
            "totalCount": 102,
            "nodes": [{"author": {"login": "TimeToBuildBob"}, "body": "root"}]
            + [{"body": "ack"}] * 99,
            "pageInfo": {"hasNextPage": True, "endCursor": "comment-100"},
        },
    }
    response = {
        "data": {
            "node": {
                "comments": {
                    "nodes": [
                        {"author": {"login": "TimeToBuildBob"}, "body": stamp},
                        {"body": "thanks, agreed"},
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    with patch.object(
        self_merge_check, "run_gh", return_value=json.dumps(response)
    ) as run:
        assert complete(thread)
    assert "id=PRRT_test" in run.call_args.args[0]
    assert "after=comment-100" in run.call_args.args[0]
    assert self_merge_check._ai_review_thread_disposed_fp(thread, fp)
    assert not self_merge_check._ai_review_thread_disposed_fp(thread, "0123456789ab")


def test_thread_comment_pagination_failure_is_not_partial_evidence() -> None:
    for raw in (None, "not json", '{"data": {"node": null}}'):
        thread = {
            "id": "PRRT_test",
            "comments": {
                "nodes": [{"body": "root"}],
                "pageInfo": {"hasNextPage": True, "endCursor": "comment-100"},
            },
        }
        with patch.object(self_merge_check, "run_gh", return_value=raw):
            assert not complete(thread)


def test_disposition_fingerprint_must_be_in_marker_top_level_json() -> None:
    fp = "cf0fa961d63c"
    for body in (
        "<!-- bob-ai-review-disposition {} -->\n" + f'Example: {{"fp": "{fp}"}}',
        f'<!-- bob-ai-review-disposition {{"nested": {{"fp": "{fp}"}}}} -->',
        f'<!-- bob-ai-review-disposition {{bad, "fp": "{fp}"}} -->',
        f'<!-- bob-ai-review-disposition {{"fp": "{fp}"}}',
    ):
        thread = {
            "comments": {
                "nodes": [
                    {"author": {"login": "TimeToBuildBob"}, "body": "root"},
                    {"author": {"login": "TimeToBuildBob"}, "body": body},
                ]
            }
        }
        assert not self_merge_check._ai_review_thread_disposed_fp(thread, fp), body


def test_disposition_stamp_requires_the_reviewers_reply_identity() -> None:
    fp = "cf0fa961d63c"
    stamp = f'<!-- bob-ai-review-disposition {{"fp": "{fp}"}} -->'
    for author in ({"login": "unrelated-user"}, None):
        thread = {
            "comments": {
                "nodes": [
                    {"author": {"login": "TimeToBuildBob"}, "body": "root"},
                    {"author": author, "body": stamp},
                ]
            }
        }
        assert not self_merge_check._ai_review_thread_disposed_fp(thread, fp)

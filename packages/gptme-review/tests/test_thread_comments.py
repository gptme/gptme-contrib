"""Exercise comment pagination in the package coverage job as well as the gate."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest
from gptme_review.thread_comments import fetch_remaining_thread_comments


def _thread() -> dict[str, Any]:
    return {
        "id": "PRRT_test",
        "comments": {
            "nodes": [{"body": "root"}],
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
        },
    }


def _page(*, more: bool, cursor: str | None) -> str:
    return json.dumps(
        {
            "data": {
                "node": {
                    "comments": {
                        "nodes": [{"body": "reply"}],
                        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                    }
                }
            }
        }
    )


def test_multiple_comment_pages_are_appended_in_order() -> None:
    thread = _thread()
    run = Mock(
        side_effect=[
            _page(more=True, cursor="cursor-2"),
            _page(more=False, cursor=None),
        ]
    )
    assert fetch_remaining_thread_comments(thread, run)
    assert thread["comments"]["nodes"] == [
        {"body": "root"},
        {"body": "reply"},
        {"body": "reply"},
    ]
    assert run.call_count == 2
    assert "after=cursor-2" in run.call_args.args[0]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "not-json",
        '{"data":{"node":null}}',
        '{"data":{"node":{"comments":{"nodes":null,"pageInfo":{"hasNextPage":false}}}}}',
        '{"data":{"node":{"comments":{"nodes":[],"pageInfo":{"hasNextPage":"false"}}}}}',
    ],
)
def test_unreadable_comment_page_fails(raw: str | None) -> None:
    assert not fetch_remaining_thread_comments(_thread(), Mock(return_value=raw))


def test_missing_or_repeating_cursor_fails() -> None:
    thread = _thread()
    assert not fetch_remaining_thread_comments(
        thread, Mock(return_value=_page(more=True, cursor="cursor-1"))
    )
    thread = _thread()
    thread["comments"]["pageInfo"]["endCursor"] = None
    assert not fetch_remaining_thread_comments(thread, Mock())
    thread = _thread()
    del thread["id"]
    assert not fetch_remaining_thread_comments(thread, Mock())


def test_complete_thread_needs_no_query() -> None:
    run = Mock()
    assert fetch_remaining_thread_comments({"comments": {"nodes": []}}, run)
    run.assert_not_called()

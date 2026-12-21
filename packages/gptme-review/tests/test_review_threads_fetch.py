"""fetch_review_threads fails closed on an unreadable list (gptme-contrib#3575)."""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.core import ReviewError
from gptme_review.sweep import sweep_identity


def _bound(responses: list[object]):
    io = writer.default_io(sweep_identity("acme-reviewer[bot]", "acme-ai-review"))
    calls: list[list[str]] = []

    def gh_json(cmd: list[str]) -> object:
        calls.append(cmd)
        return responses.pop(0) if responses else None

    io.gh_json = gh_json
    return writer.bind_io(io), calls


def _page(nodes: list[dict], total: int) -> dict:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "totalCount": total,
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        }
    }


def test_unreadable_first_page_raises_instead_of_returning_empty():
    w, calls = _bound([])  # every gh call fails (gh_json -> None)
    with pytest.raises(ReviewError, match="cannot read review threads"):
        w.fetch_review_threads("o/r", 1, _max_retries=2, _retry_delay=0)
    assert len(calls) == 2  # retried before failing closed


def test_graphql_error_without_pull_request_raises():
    w, _ = _bound([{"data": {"repository": None}, "errors": [{"message": "x"}]}])
    with pytest.raises(ReviewError):
        w.fetch_review_threads("o/r", 1, _max_retries=1, _retry_delay=0)


def test_transient_failure_then_success_returns_threads():
    w, _ = _bound([None, _page([], 0)])
    assert w.fetch_review_threads("o/r", 1, _max_retries=2, _retry_delay=0) == []


def test_genuinely_empty_list_is_not_an_error():
    w, calls = _bound([_page([], 0)])
    assert w.fetch_review_threads("o/r", 1, _retry_delay=0) == []
    assert len(calls) == 1

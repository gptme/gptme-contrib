"""fetch_review_threads fails closed on an unreadable list (gptme-contrib#3575)."""

from __future__ import annotations

import pytest
from gptme_review import writer
from gptme_review.core import ReviewError
from gptme_review.sweep import sweep_identity
from gptme_review.thread_fetch import fetch_thread_list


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


def _paged(nodes: list[dict], total: int, cursor: str | None) -> dict:
    """A page that declares more pages via `hasNextPage`."""
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "totalCount": total,
                        "nodes": nodes,
                        "pageInfo": {"hasNextPage": True, "endCursor": cursor},
                    }
                }
            }
        }
    }


def test_later_page_unreadable_raises_instead_of_returning_partial():
    """A failed page 2 must not leave page 1 looking like the whole list."""
    nodes = [{"id": "T0", "isResolved": False, "isOutdated": False}]
    w, _ = _bound([_paged(nodes, 2, "c1"), None])
    with pytest.raises(ReviewError, match="cannot read review threads"):
        w.fetch_review_threads("o/r", 1, _max_retries=1, _retry_delay=0)


def test_missing_cursor_with_next_page_raises():
    w, _ = _bound([_paged([], 5, None)])
    with pytest.raises(ReviewError, match="cannot read review threads"):
        w.fetch_review_threads("o/r", 1, _max_retries=1, _retry_delay=0)


def test_page_cap_exhausted_raises():
    """Hitting MAX_THREAD_PAGES while more pages remain is a truncated list."""
    responses: list[object] = [
        _paged([], 100, f"c{i}") for i in range(writer.MAX_THREAD_PAGES)
    ]
    w, _ = _bound(responses)
    with pytest.raises(ReviewError, match="cannot read review threads"):
        w.fetch_review_threads("o/r", 1, _max_retries=1, _retry_delay=0)


def test_graphql_errors_with_partial_data_raises():
    """A non-empty `errors` array alongside data means the data is partial."""
    page = _page([], 0)
    page["errors"] = [{"message": "timeout"}]
    w, _ = _bound([page])
    with pytest.raises(ReviewError, match="cannot read review threads"):
        w.fetch_review_threads("o/r", 1, _max_retries=1, _retry_delay=0)


def test_retry_after_truncated_page_recovers():
    """A truncated attempt is not a fallback; the retry can still return all."""
    nodes = [{"id": "T0", "isResolved": False, "isOutdated": False}]
    w, _ = _bound([_paged(nodes, 2, "c1"), None, _page(nodes, 1)])
    threads = w.fetch_review_threads("o/r", 1, _max_retries=2, _retry_delay=0)
    assert [t["id"] for t in threads] == ["T0"]


def test_unreadable_retry_keeps_earlier_readable_list():
    """A readable-but-lagging list followed by an unreadable retry must not raise.

    This is the post-publish window: attempt 0 returns 4 of 5 declared threads
    (eventual-consistency lag, so the loop retries), attempt 1 hits a transient
    502. The retry loop used to overwrite the readable result with the
    unreadable one and refuse the whole run.
    """
    nodes = [
        {"id": f"T{i}", "isResolved": False, "isOutdated": False} for i in range(4)
    ]
    # attempt 0: first page readable (4/5) + supplement tail query fails;
    # attempt 1: first page unreadable.
    w, _ = _bound([_page(nodes, 5), None, None])
    threads = w.fetch_review_threads("o/r", 1, _max_retries=2, _retry_delay=0)
    assert [t["id"] for t in threads] == ["T0", "T1", "T2", "T3"]


def test_persistent_lag_warning_does_not_claim_a_read_failure(capsys):
    """Every attempt readable but lagging must not be reported as unreadable.

    Three complete paginations that each return 4 of 5 declared threads end the
    retry loop without any 502. The closing warning must describe persistent
    lag, not claim the last attempt could not read the list (two contradictory
    explanations for the same run).
    """
    nodes = [
        {"id": f"T{i}", "isResolved": False, "isOutdated": False} for i in range(4)
    ]

    def fetch_once() -> tuple[list[dict], int | None, bool]:
        return nodes, 5, True

    threads, declared = fetch_thread_list(
        fetch_once, label="test", subject="o/r#1", max_retries=3, retry_delay=0
    )
    assert len(threads) == 4 and declared == 5
    err = capsys.readouterr().err
    assert "could not read" not in err
    assert "lag persists" in err


def test_unreadable_fallback_warning_still_reports_read_failure(capsys):
    """A readable attempt followed by an unreadable one keeps the read-failure wording."""

    def fetch_once() -> tuple[list[dict], int | None, bool]:
        calls.append(None)
        if len(calls) == 1:
            return [], 5, True
        return [], None, False

    calls: list[None] = []
    fetch_thread_list(
        fetch_once, label="test", subject="o/r#1", max_retries=2, retry_delay=0
    )
    err = capsys.readouterr().err
    assert "could not read the review thread list" in err
    assert "lag persists" not in err

"""A head whose review was discarded as unreadable gets exactly one more."""

from __future__ import annotations

import sys
from pathlib import Path
from types import CodeType, FunctionType

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from gptme_review import non_coverage, review_main, writer  # noqa: E402
from gptme_review.sweep import select_candidates  # noqa: E402
from test_marker_store import _Fork, _writer  # noqa: E402
from test_review_sweep import (  # noqa: E402
    NOW,
    FakeHost,
    _config,
    _marker_comment,
    _pr,
)


@pytest.mark.parametrize(
    "record, quarantined",
    [
        ({"reason": "summary_non_coverage"}, False),  # written before the count
        ({"reason": "summary_non_coverage", "attempts": 1}, False),
        ({"reason": "summary_non_coverage", "attempts": 2}, True),
        ({"reason": "summary_non_coverage", "attempts": "?"}, True),
        ({"reason": "diff_too_large", "attempts": 1}, True),
    ],
)
def test_sweep_retries_the_same_head_once(record: dict, quarantined: bool) -> None:
    marker = _marker_comment("", extra={"unreviewable": {"sha": "head-1", **record}})
    host = FakeHost([_pr(1, "head-1")], {1: [marker]})
    found = select_candidates("o/r", _config(), host, NOW, dry_run=True)
    assert found is not None and [pr["number"] for pr in found] == [1]
    assert ("unreviewable" in found[0]) is quarantined


def test_attempts_are_counted_per_head_and_explained(tmp_path):
    fork = _Fork()
    w = _writer(fork, tmp_path)

    def record(sha, reason="summary_non_coverage"):
        found = w.find_marker_comment("o/r", 7)
        state = w.marker_state(found["body"]) if found else {}
        assert w.record_unreviewable("o/r", 7, sha, found, state, "why", reason)
        body = w.find_marker_comment("o/r", 7)["body"]
        return body, w.marker_state(body)["unreviewable"]

    body, entry = record("a" * 12)
    assert entry["attempts"] == 1 and non_coverage.retry_due(entry)
    assert "once more" in body and "split the PR" not in body

    body, entry = record("a" * 12)
    assert entry["attempts"] == 2 and not non_coverage.retry_due(entry)
    assert "will not be retried automatically" in body
    assert "once more" not in body and "split the PR" not in body

    # A new head starts over, and a diff that is too large keeps its own advice.
    assert record("b" * 12)[1]["attempts"] == 1
    body, entry = record("b" * 12, "diff_too_large")
    assert "split the PR" in body and "attempts" not in entry
    assert not non_coverage.retry_due(entry)


def _names(code: CodeType) -> set[str]:
    nested = [c for c in code.co_consts if isinstance(c, CodeType)]
    return set(code.co_names).union(*map(_names, nested))


def test_every_global_review_main_uses_exists_in_writer():
    """``bind_io`` runs review_main's functions in writer's globals, so a name
    imported only in review_main is a NameError in production."""
    own = vars(review_main)
    used = {
        name
        for fn in own.values()
        if isinstance(fn, FunctionType) and fn.__module__ == review_main.__name__
        for name in _names(fn.__code__)
        if name in own and getattr(own[name], "__module__", "") != fn.__module__
    }
    assert "non_coverage" in used
    assert used - set(vars(writer)) == set()

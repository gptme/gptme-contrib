"""Self-merge AI-review gate: an open P2 at head blocks (operator decision 2026-12-07).

The P2 half of the 2026-11-25 `clean-is-no-literal-5of5` decision: an undisposed
finding of any severity blocks self-merge; reviewer-demoted `non_blocking`
findings stay exempt. Split from test_self_merge_ai_review_gate.py (2000-line cap).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_self_merge_ai_review_gate import (  # type: ignore[import-not-found]  # noqa: E402
    _comment,
    _finding_thread,
    _marker,
    _retired_p1_thread,
    _status,
    smc,
)


@pytest.fixture
def gh_comments(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Same canned issue-comments stub as the gate module's fixture."""

    def _install(lines: list[str]) -> None:
        def fake_run_gh(args: list[str], timeout: int = 30) -> str:
            return "\n".join(lines)

        monkeypatch.setattr(smc, "run_gh", fake_run_gh)
        monkeypatch.setattr(smc, "run_gh_checked", fake_run_gh)

    return _install


def test_retired_p2_on_unchanged_lines_blocks_until_disposed(
    gh_comments: Any,
) -> None:
    """Operator decision 2026-12-07: a P2 is disposed by a fix or a reasoned
    won't-fix reply. A later pass omitting it on unchanged lines is neither."""
    fp = "cf0fa961d63c"
    thread = _retired_p1_thread(fp, isOutdated=False)
    node = thread["comments"]["nodes"][0]
    node["body"] = node["body"].replace("**P1**", "**P2**")
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False
    assert "P2" in (status["detail"] or "")


def test_open_p2_blocks_until_replied_and_resolved(gh_comments: Any) -> None:
    """An open P2 thread at head blocks self-merge (the P2 half of
    `clean-is-no-literal-5of5`, gptme/gptme#5746); reply + resolve clears it."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=4))],
        review_data=([], [_finding_thread("P2", resolved=False, total=1)]),
    )
    assert status["accepted"] is False
    assert "P2 finding is not resolved" in (status["detail"] or "")
    status = _status(
        gh_comments,
        [_comment(_marker(score=4))],
        review_data=([], [_finding_thread("P2", resolved=True, total=2)]),
    )
    assert status["accepted"] is True


def test_marker_p2_without_a_disposed_thread_blocks(gh_comments: Any) -> None:
    """The per-fingerprint recall guard demands a disposed thread for a P2 too."""
    marker = _marker(score=4, findings=[{"fp": "aaaabbbbcccc", "severity": "P2"}])
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is False
    assert "1 P2" in (status["detail"] or "")


def test_reviewer_demoted_non_blocking_p2_does_not_block(gh_comments: Any) -> None:
    """Round-cap / round-2+ test-file demotions are summary-only: no thread
    exists to dispose, and an older thread for the same fp is exempt too."""
    fp = "aaaabbbbcccc"
    marker = _marker(
        score=4, findings=[{"fp": fp, "severity": "P2", "non_blocking": True}]
    )
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is True
    status = _status(
        gh_comments,
        [_comment(marker)],
        review_data=([], [_finding_thread("P2", resolved=False, total=1, fp=fp)]),
    )
    assert status["accepted"] is True

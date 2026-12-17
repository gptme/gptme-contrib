"""Expiry of the per-cycle trigger cap in scripts/github/greptile-helper.sh.

Kept apart from test_greptile_helper.py, which is over the file-size ratchet.
Reuses its fixture builders.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_greptile_helper import (  # type: ignore[import-not-found]  # noqa: E402
    _iso_ago,
    _make_commit,
    _make_greptile_comment,
    _make_trigger_comment,
    _run_helper,
)


@pytest.mark.parametrize(
    ("newest_minutes", "acked", "expected"),
    [
        (600, 0, "backoff"),  # gptme-contrib#3334: 10 h old, no reaction
        (600, 1, "backoff"),  # acked, but past ACK_GRACE_SECONDS
        (5, 0, "in-progress"),  # inside TRIGGER_GRACE_SECONDS
        (60, 1, "in-progress"),  # acked, inside ACK_GRACE_SECONDS
    ],
)
def test_exhausted_cycle_cap_expires_to_backoff(
    newest_minutes: int, acked: int, expected: str
):
    """A used-up per-cycle cap must not read as a running review forever.

    The newest trigger keeps its normal grace windows. After them, `status`
    reports backoff so a merge gate stops waiting, and nothing is posted.
    """
    fixture = {
        "pr_number": 3334,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=_iso_ago(minutes=900)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes + 120)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes + 60)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes)),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=2))],
        "raw_pr": {"created_at": _iso_ago(minutes=1000)},
        "bot_reaction_count": acked,
    }
    assert _run_helper("status", fixture).stdout.strip() == expected

    check = _run_helper("check", fixture)
    assert check.returncode == (2 if expected == "backoff" else 1), check.stderr

    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, result.stderr
    assert not gh_log, f"cap must still block posting, got: {gh_log}"

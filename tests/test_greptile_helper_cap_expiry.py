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
    # The stdout must distinguish the two skip reasons; otherwise a test that
    # only checks exit 0 + no post cannot tell in-progress from capped.
    if expected == "backoff":
        assert "BACKOFF" in result.stdout
    else:
        assert "in-flight" in result.stdout
        assert "BACKOFF" not in result.stdout


def _capped_fixture(*, newest_minutes: int = 600, commit_minutes: int = 2) -> dict:
    """Three in-cycle triggers on one review, i.e. a used-up per-cycle cap."""
    return {
        "pr_number": 3334,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=_iso_ago(minutes=900)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes + 120)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes + 60)),
            _make_trigger_comment("test-user", _iso_ago(minutes=newest_minutes)),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=commit_minutes))],
        "raw_pr": {"created_at": _iso_ago(minutes=1000)},
        "bot_reaction_count": 0,
    }


def test_trigger_reports_backoff_instead_of_exiting_silently():
    """Exit 0 on a cap skip is the documented contract, but it must say why.

    `trigger` exits 0 for every skip (in-flight, lifetime cap, no-new-commit),
    so the only way a caller can tell a skip from a real trigger is the message.
    """
    result, gh_log = _run_helper("trigger", _capped_fixture(), capture_gh_log=True)
    assert result.returncode == 0, result.stderr
    assert "BACKOFF" in result.stdout
    assert not gh_log, f"cap must still block posting, got: {gh_log}"


def test_capped_status_wins_over_no_new_commit_guard():
    """No commit since the last trigger must not hide an exhausted cap.

    The old per-cycle cap returned `in-progress` before the no-new-commit guard,
    so `already-reviewed` was unreachable there. The new `capped` branch keeps
    that ordering: backoff, never `already-reviewed`.
    """
    fixture = _capped_fixture(commit_minutes=800)  # commit predates the last trigger
    assert _run_helper("status", fixture).stdout.strip() == "backoff"
    assert _run_helper("check", fixture).returncode == 2


@pytest.mark.parametrize(
    ("triggers", "max_re", "expected"),
    [
        (2, "2", "backoff"),  # cap reached at the overridden value
        (1, "2", "needs-re-review"),  # one below the overridden cap, new commit
    ],
)
def test_cap_follows_max_re_triggers_override(
    triggers: int, max_re: str, expected: str
):
    """MAX_RE_TRIGGERS is env-configurable; the new branch must honour it."""
    fixture = {
        "pr_number": 3334,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=_iso_ago(minutes=900)),
            *[
                _make_trigger_comment("test-user", _iso_ago(minutes=600 + 60 * i))
                for i in range(triggers)
            ],
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=2))],
        "raw_pr": {"created_at": _iso_ago(minutes=1000)},
        "bot_reaction_count": 0,
    }
    result = _run_helper("status", fixture, extra_env={"MAX_RE_TRIGGERS": max_re})
    assert result.stdout.strip() == expected


def test_no_review_cutoff_keeps_the_initial_review_contract():
    """With no Greptile review yet, review_cutoff is empty and `capped` cannot fire.

    `_our_trigger_status` only applies the per-cycle cap when a review cutoff
    exists, so a PR with several unanswered triggers must still report the
    stable initial-review state, not backoff.
    """
    fixture = {
        "pr_number": 3334,
        "raw_comments": [
            *[
                _make_trigger_comment("test-user", _iso_ago(minutes=600 + 60 * i))
                for i in range(3)
            ],
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=2))],
        "raw_pr": {"created_at": _iso_ago(minutes=1000)},
        "bot_reaction_count": 0,
    }
    assert _run_helper("status", fixture).stdout.strip() == "awaiting-initial-review"
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0
    assert "BACKOFF" not in result.stdout


def _make_mention_comment(author: str, created_at: str, body: str) -> dict:
    return {
        "id": 99999,
        "user": {"login": author},
        "created_at": created_at,
        "updated_at": created_at,
        "body": body,
    }


def test_replies_quoting_the_command_do_not_exhaust_the_cap():
    """Only real `@greptileai review` comments count toward MAX_RE_TRIGGERS.

    The per-cycle count used to match any comment containing "greptileai", so
    replies that quote the command could burn the cap with no trigger fired.
    """
    fixture = {
        "pr_number": 3334,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=_iso_ago(minutes=900)),
            _make_trigger_comment("test-user", _iso_ago(minutes=700)),
            *[
                _make_mention_comment(
                    "test-user",
                    _iso_ago(minutes=690 - 10 * i),
                    "I already ran @greptileai review here, no need to repeat it.",
                )
                for i in range(3)
            ],
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=2))],
        "raw_pr": {"created_at": _iso_ago(minutes=1000)},
        "bot_reaction_count": 0,
    }
    # One real trigger, three quoted mentions: not capped, so a new commit makes
    # this actionable rather than backoff.
    assert _run_helper("status", fixture).stdout.strip() == "needs-re-review"
    assert _run_helper("check", fixture).returncode == 0


def test_quoting_reply_does_not_become_the_no_new_commit_cutoff():
    """The no-new-commit guard must use the same trigger filter as the cap.

    A quoting reply posted after our real trigger used to be picked as the
    "last trigger" by the loose filter, hiding a commit that landed between
    them and reporting already-reviewed for a head that was never reviewed.
    """
    fixture = {
        "pr_number": 3334,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=_iso_ago(minutes=900)),
            # Explicit marker: the trigger was posted for an older head.
            _make_trigger_comment(
                "test-user", _iso_ago(minutes=700), head_sha="OLDSHA"
            ),
            _make_mention_comment(
                "test-user",
                _iso_ago(minutes=690),
                "I already ran @greptileai review here, no need to repeat it.",
            ),
        ],
        # Commit lands after the real trigger but before the quoting reply.
        "raw_commits": [_make_commit(_iso_ago(minutes=695))],
        "raw_pr": {
            "created_at": _iso_ago(minutes=1000),
            "head": {"sha": "NEWSHA"},
        },
        "bot_reaction_count": 0,
    }
    assert _run_helper("status", fixture).stdout.strip() == "needs-re-review"

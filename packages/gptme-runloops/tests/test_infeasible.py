"""Tests for the infeasibility escalation helper (fleet capacity planner phase 5)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from gptme_runloops.infeasible import (
    AccountWeek,
    already_escalated,
    dedup_key,
    is_infeasible,
    marker_path,
    pending_escalations,
    render_mail,
)

RESET = datetime(2026, 12, 8, 15, 58, tzinfo=timezone.utc)


def _row(**overrides) -> AccountWeek:
    base = dict(
        account="alice",
        reset_at=RESET,
        used=0.31,
        end_target=0.95,
        needed_burn_per_hour=0.0125,
        achievable_burn_per_hour=0.0065,
        hours_left=72.0,
        projected_stale=0.42,
        consumers=("bob",),
    )
    base.update(overrides)
    return AccountWeek(**base)


def test_equal_burn_is_feasible():
    assert is_infeasible(0.0065, 0.0065) is False


def test_excess_burn_is_infeasible():
    assert is_infeasible(0.0125, 0.0065) is True


def test_no_need_is_never_infeasible():
    assert is_infeasible(0.0, 0.0) is False


def test_dedup_key_is_timezone_independent():
    shifted = RESET.astimezone(timezone(timedelta(hours=2)))
    assert dedup_key("alice", RESET) == dedup_key("alice", shifted)
    # 15:58 rounds to the nearest hour, 16Z.
    assert dedup_key("alice", RESET) == "alice.2bd806c9.20261208T16Z"


def test_dedup_key_tolerates_reset_instant_jitter():
    """The scraped reset instant drifts by up to a minute between reads.

    2026-12-01: reads gave 15:59:59.839Z and 15:58:59.662Z, minute-precision
    keys differed, and the same account-week was mailed twice seven minutes
    apart. Snapping to the nearest hour keeps one account-week on one key --
    including a read that lands just after the round-hour reset (16:00:01).
    """
    a = datetime(2026, 12, 1, 15, 59, 59, 839426, tzinfo=timezone.utc)
    b = datetime(2026, 12, 1, 15, 58, 59, 662295, tzinfo=timezone.utc)
    c = datetime(2026, 12, 1, 16, 0, 0, 120000, tzinfo=timezone.utc)
    assert dedup_key("alice", a) == dedup_key("alice", b) == dedup_key("alice", c)
    # Different weeks still differ.
    assert dedup_key("alice", a) != dedup_key("alice", RESET)


def test_dedup_key_sanitizes_account_names():
    assert dedup_key("claude/alice bob", RESET) == (
        "claude-alice-bob.281b1191.20261208T16Z"
    )


def test_already_escalated_accepts_legacy_minute_precision_marker(tmp_path: Path):
    """A key-format change must not re-mail an already-escalated week."""
    legacy = tmp_path / "infeasible-mail.alice.2bd806c9.20261208T1558Z.json"
    legacy.write_text("{}")
    assert already_escalated(tmp_path, "alice", RESET) is True
    assert pending_escalations([_row()], tmp_path) == []
    # A marker from the neighbouring week still does not count.
    assert already_escalated(tmp_path, "alice", RESET + timedelta(days=7)) is False
    # Nor does one from a different reset instant hours away in the same week.
    far = tmp_path / "infeasible-mail.alice.2bd806c9.20261208T10Z.json"
    far.write_text("{}")
    assert already_escalated(tmp_path, "alice", RESET + timedelta(hours=6)) is False


def test_already_escalated_accepts_marker_from_the_neighbouring_hour(tmp_path: Path):
    """Reads of one reset instant can straddle an hour boundary."""
    marker_path(tmp_path, "alice", RESET).write_text("{}")
    assert already_escalated(tmp_path, "alice", RESET + timedelta(minutes=3)) is True
    assert already_escalated(tmp_path, "alice", RESET - timedelta(hours=1)) is True


def test_dedup_key_distinguishes_accounts_that_sanitize_alike():
    """Sanitization is not injective; a shared reset must not merge accounts."""
    keys = {
        dedup_key(name, RESET)
        for name in ("claude/alice", "claude alice", "claude-alice", "claude:alice")
    }
    assert len(keys) == 4


def test_dedup_key_changes_with_reset():
    nxt = RESET + timedelta(days=7)
    assert dedup_key("alice", RESET) != dedup_key("alice", nxt)


def test_pending_escalations_skips_feasible_rows(tmp_path: Path):
    feasible = _row(needed_burn_per_hour=0.004)
    assert pending_escalations([feasible], tmp_path) == []


def test_pending_escalations_skips_already_mailed_week(tmp_path: Path):
    row = _row()
    marker_path(tmp_path, row.account, row.reset_at).write_text("{}")
    assert already_escalated(tmp_path, row.account, row.reset_at) is True
    assert pending_escalations([row], tmp_path) == []


def test_pending_escalations_returns_unmailed_infeasible(tmp_path: Path):
    row = _row()
    assert pending_escalations([row], tmp_path) == [row]


def test_next_week_is_pending_again(tmp_path: Path):
    row = _row()
    marker_path(tmp_path, row.account, row.reset_at).write_text("{}")
    next_week = _row(reset_at=RESET + timedelta(days=7))
    assert pending_escalations([next_week], tmp_path) == [next_week]


def test_render_mail_carries_the_numbers_and_one_ask():
    subject, body = render_mail(_row())
    assert "alice" in subject
    assert "31.0%" in body
    assert "95.0%" in body
    assert "0.60%/h" in body  # shortfall 0.0125 - 0.0065
    assert "42.0%" in body
    assert "bob" in body
    assert "will not repeat before the reset" in body


def test_render_mail_without_consumers_says_so():
    _, body = render_mail(_row(consumers=()))
    assert "Consumers asked: none recorded" in body


def test_render_mail_names_the_owner_and_does_not_ask_for_a_consumer():
    """Owner and overflow consumer both run on it: there is nobody to add."""
    _, body = render_mail(_row(owner="alice", consumers=("bob",)))
    assert "Consumers asked: alice, bob" in body
    assert "add a consumer" not in body
    assert "  1. accept 42.0% going stale this week\n  2. move the account" in body
    assert "  1. add a consumer" in render_mail(_row())[1]


def test_render_mail_still_asks_for_a_consumer_when_only_the_owner_runs():
    for consumers in ((), ("alice",)):
        _, body = render_mail(_row(owner="alice", consumers=consumers))
        assert "Consumers asked: alice\n" in body
        assert "  1. add a consumer" in body

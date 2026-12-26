"""check_usage's stale-cache fallback returns resets_in_seconds relative to
the scrape, not the cache write. Elapsed windows are unknown, not zero."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def _failing_manager(tmp_path: Path, make_manager):
    failing = tmp_path / "usage.sh"
    failing.write_text("#!/bin/sh\nexit 1\n")
    failing.chmod(0o755)
    return make_manager(usage_script=failing)


def _write_stale_cache(
    path: Path,
    payload: dict,
    *,
    age_s: float,
    read_at: datetime | None = None,
) -> None:
    data = dict(payload)
    data.setdefault("_ok", True)
    if read_at is not None:
        data["_read_at"] = read_at.isoformat()
    path.write_text(json.dumps(data), encoding="utf-8")
    old = time.time() - age_s
    os.utime(path, (old, old))


def test_stale_cache_five_hour_window_that_already_reset_does_not_force_switch(
    tmp_path: Path, make_manager
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    for slot in ("alice", "erik"):
        sm.config.slot_path(slot).write_text("{}")
    # Both fallbacks were used recently, so the healthy-primary forward-routing
    # chain stays idle and only the 5h-exhaustion check can cause a switch.
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    sm.config.switch_log.write_text(
        "".join(f"{recent} switched to {s} — test\n" for s in ("alice", "erik", "bob"))
    )

    # Snapshot taken 3h ago: 5h window at 95%, resetting 2.5h after the scrape,
    # i.e. it reset ~30 minutes ago. Weekly/Sonnet are healthy.
    cache = tmp_path / "claude-usage-bob.json"
    _write_stale_cache(
        cache,
        {
            "seven_day": {"utilization": 0.30, "resets_in_seconds": 4 * 24 * 3600},
            "five_hour": {
                "utilization": 0.95,
                "resets_in_seconds": int(2.5 * 3600),
            },
            "seven_day_sonnet": {
                "utilization": 0.20,
                "resets_in_seconds": 4 * 24 * 3600,
            },
        },
        age_s=3 * 3600,
    )

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    assert usage["five_hour"]["resets_in_seconds"] == 0
    assert usage["five_hour"]["utilization"] is None

    # The live countdown is 0 (already reset); stale data must not be read as
    # "5h exhausted, resets in 150m (>2h)". Unknown is also not 0% healthy.
    decision = sm.evaluate(usage, "bob")
    assert decision.action == "stay", decision.reason
    assert "unobserved" in decision.reason
    assert decision.five_hour_utilization is None


def test_stale_cache_weekly_window_that_already_reset_is_unknown_not_zero(
    tmp_path: Path, make_manager
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    # Snapshot taken 3h ago: weekly at 98%, resetting 1h after the scrape, so
    # it reset ~2h ago. Zeroing utilization would make an unobserved window
    # read as healthy; keep/aging-only would still force a weekly switch.
    cache = tmp_path / "claude-usage-bob.json"
    _write_stale_cache(
        cache,
        {
            "seven_day": {"utilization": 0.98, "resets_in_seconds": 3600},
            "five_hour": {"utilization": 0.10, "resets_in_seconds": 3 * 3600 + 60},
        },
        age_s=3 * 3600,
    )

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    assert usage["seven_day"]["resets_in_seconds"] == 0
    assert usage["seven_day"]["utilization"] is None
    # A window that has not reset keeps its utilization.
    assert usage["five_hour"]["utilization"] == pytest.approx(0.10)
    assert usage["five_hour"]["resets_in_seconds"] == pytest.approx(60, abs=2)

    decision = sm.evaluate(usage, "bob")
    assert decision.action == "stay", decision.reason
    assert "unobserved" in decision.reason
    assert "primary quota healthy" not in decision.reason
    assert decision.weekly_utilization is None


def test_stale_cache_drops_pacing_of_a_weekly_window_that_already_reset(
    tmp_path: Path, make_manager
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    for slot in ("alice", "erik"):
        sm.config.slot_path(slot).write_text("{}")
    # Snapshot taken 3h ago: weekly at 98% and "overusing", resetting 1h after
    # the scrape. The cached _pacing describes the expired window.
    cache = tmp_path / "claude-usage-bob.json"
    _write_stale_cache(
        cache,
        {
            "seven_day": {"utilization": 0.98, "resets_in_seconds": 3600},
            "five_hour": {"utilization": 0.10, "resets_in_seconds": 3 * 3600 + 60},
            "_pacing": {
                "actual_utilization": 0.98,
                "target_utilization": 0.50,
                "status": "overusing",
            },
        },
        age_s=3 * 3600,
    )

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    assert "_pacing" not in usage

    decision = sm.evaluate(usage, "bob")
    assert decision.mode != "rebalance", decision.reason
    assert decision.action == "stay", decision.reason


def test_stale_cache_five_hour_still_exhausted_after_aging_still_switches(
    tmp_path: Path, make_manager
) -> None:
    """A window that has not reset keeps its utilization; 5h exhaustion still fires."""
    sm = _failing_manager(tmp_path, make_manager)
    for slot in ("alice", "erik"):
        sm.config.slot_path(slot).write_text("{}")
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    sm.config.switch_log.write_text(
        "".join(f"{recent} switched to {s} — test\n" for s in ("alice", "erik", "bob"))
    )
    cache = tmp_path / "claude-usage-bob.json"
    _write_stale_cache(
        cache,
        {
            "seven_day": {"utilization": 0.30, "resets_in_seconds": 4 * 24 * 3600},
            "five_hour": {"utilization": 0.95, "resets_in_seconds": 3 * 3600},
            "seven_day_sonnet": {
                "utilization": 0.20,
                "resets_in_seconds": 4 * 24 * 3600,
            },
        },
        age_s=10 * 60,
    )

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    assert usage["five_hour"]["utilization"] == pytest.approx(0.95)
    assert usage["five_hour"]["resets_in_seconds"] == pytest.approx(
        3 * 3600 - 600, abs=2
    )

    decision = sm.evaluate(usage, "bob")
    assert decision.action == "switch", decision.reason
    assert "5h" in decision.reason


def test_stale_cache_prefers_read_at_over_file_mtime(
    tmp_path: Path, make_manager
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    cache = tmp_path / "claude-usage-bob.json"
    scraped = datetime.now(timezone.utc) - timedelta(hours=3)
    # File mtime is fresh (just written); the payload's scrape time is 3h ago.
    payload = {
        "_ok": True,
        "seven_day": {"utilization": 0.30, "resets_in_seconds": 4 * 24 * 3600},
        "five_hour": {
            "utilization": 0.95,
            "resets_in_seconds": int(2.5 * 3600),
        },
        "_read_at": scraped.isoformat(),
    }
    cache.write_text(json.dumps(payload))

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    # Aged from _read_at (3h), not mtime (~0): the 5h window has already reset.
    assert usage["five_hour"]["resets_in_seconds"] == 0
    assert usage["five_hour"]["utilization"] is None
    # Weekly still has days remaining; keep its utilization.
    assert usage["seven_day"]["utilization"] == pytest.approx(0.30)


def test_stale_cache_read_at_older_than_max_age_is_skipped(
    tmp_path: Path, make_manager
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    cache = tmp_path / "claude-usage-bob.json"
    scraped = datetime.now(timezone.utc) - timedelta(hours=5)
    payload = {
        "_ok": True,
        "seven_day": {"utilization": 0.30, "resets_in_seconds": 4 * 24 * 3600},
        "_read_at": scraped.isoformat(),
    }
    cache.write_text(json.dumps(payload))
    # Fresh mtime must not rejuvenate an old observation.
    assert sm.check_usage(stale_cache=cache) is None


@pytest.mark.parametrize("countdown", ["Infinity", "NaN"])
def test_stale_cache_with_non_finite_countdown_is_unavailable(
    tmp_path: Path, make_manager, countdown: str
) -> None:
    sm = _failing_manager(tmp_path, make_manager)
    cache = tmp_path / "stale.json"
    cache.write_text(
        '{"_ok": true, "five_hour": {"utilization": 0.1, "resets_in_seconds": '
        + countdown
        + "}}"
    )
    assert sm.check_usage(stale_cache=cache) is None


def test_stale_cache_unknown_reset_keeps_observed_utilization(
    tmp_path: Path, make_manager
) -> None:
    """A parser-emitted ``resets_in_seconds: 0`` for ``resets: "unknown"`` is not
    an elapsed window: aging it must not hide an exhausted quota and strand the
    user on the primary."""
    sm = _failing_manager(tmp_path, make_manager)
    for slot in ("alice", "erik"):
        sm.config.slot_path(slot).write_text("{}")
    cache = tmp_path / "claude-usage-bob.json"
    _write_stale_cache(
        cache,
        {
            "seven_day": {
                "utilization": 0.92,
                "resets": "unknown",
                "resets_in_seconds": 0,
            },
            "five_hour": {"utilization": 0.10, "resets_in_seconds": 3 * 3600},
        },
        age_s=10 * 60,
    )

    usage = sm.check_usage(stale_cache=cache)
    assert usage is not None and usage.get("_stale")
    assert usage["seven_day"]["utilization"] == pytest.approx(0.92)
    assert usage["seven_day"]["utilization"] is not None

    decision = sm.evaluate(usage, "bob")
    assert decision.action == "switch", decision.reason
    assert "weekly" in decision.reason

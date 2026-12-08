"""Capacity rebalancing must not repeatedly recommend an unusable slot."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from gptme_subscription.config import Config
from gptme_subscription.manager import SubscriptionManager


@pytest.mark.parametrize("unusable", ["missing", "stale"])
@pytest.mark.parametrize("fresh_available", [True, False])
def test_capacity_rebalance_skips_unusable_observed_slot(
    tmp_path: Path, unusable: str, fresh_available: bool
) -> None:
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    creds = tmp_path / "creds"
    creds.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    sm = SubscriptionManager(
        Config(
            subscriptions=["primary", "active", "unusable", "fresh"],
            primary="primary",
            fallback_order=["active", "unusable", "fresh"],
            creds_dir=creds,
            state_dir=state,
            usage_script=None,
            lock_glob="",
            rate_limit_file=None,
        )
    )
    for sub, age_days in [("active", 0), ("unusable", 30), ("fresh", 0)]:
        if sub == "unusable" and unusable == "missing":
            continue
        if sub == "fresh" and not fresh_available:
            continue
        path = sm.config.slot_path(sub)
        path.write_text("{}")
        stamp = (now - timedelta(days=age_days)).timestamp()
        os.utime(path, (stamp, stamp))
    # Recent observations can survive deletion/aging of the credential file.
    observations = {
        sub: {
            "observed_at": now.isoformat(),
            "resets_in_seconds": 4 * 86400,
            "pressure": pressure,
        }
        for sub, pressure in [("unusable", 0.1), ("fresh", 0.2)]
    }
    sm.config.reset_times_file.write_text(json.dumps(observations))
    usage = {
        "_stale": True,
        "seven_day": {"utilization": 0.8, "resets_in_seconds": 4 * 86400},
        "five_hour": {"utilization": 0.1, "resets_in_seconds": 3600},
        "seven_day_sonnet": {"utilization": 0.1, "resets_in_seconds": 4 * 86400},
    }

    assert sm.slot_credential_is_stale("unusable", now=now)[0]
    for _ in range(3):
        best = sm.best_lower_pressure_fallback("active", usage, now=now)
        if fresh_available:
            assert best == ("fresh", 0.8, 0.2)
        else:
            assert best is None
        decision = sm.evaluate(usage, "active", now=now)
        if fresh_available:
            assert decision.target == "fresh"
            assert decision.mode == "capacity-rebalance"
        else:
            assert decision.target == "primary"
            assert decision.mode != "capacity-rebalance"

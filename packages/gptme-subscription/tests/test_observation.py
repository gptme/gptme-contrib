"""Tests for gptme_subscription.observation."""

from __future__ import annotations

import json
import multiprocessing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from gptme_subscription.observation import (
    SubscriptionObservation,
    format_duration,
    is_subscription_blocked,
    load_sub_observations,
    pressure_from_observation,
    record_sub_reset_time,
    remaining_until_observed_reset,
    subscription_pressure_from_usage,
)


class TestFormatDuration:
    def test_zero(self) -> None:
        assert format_duration(0) == "0m"

    def test_negative(self) -> None:
        assert format_duration(-100) == "0m"

    def test_minutes_only(self) -> None:
        assert format_duration(1800) == "30m"  # 30 * 60
        assert format_duration(3540) == "59m"  # 59 * 60

    def test_hours_only(self) -> None:
        assert format_duration(3600) == "1h"
        assert format_duration(7200) == "2h"

    def test_hours_and_minutes(self) -> None:
        assert format_duration(3661) == "1h01m"
        assert format_duration(7260) == "2h01m"


class TestIsSubscriptionBlocked:
    def test_healthy_not_blocked(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.3},
            "five_hour": {"utilization": 0.1},
            "seven_day_sonnet": {"utilization": 0.2},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert not blocked
        assert "healthy" in reason

    def test_opus_exhausted_blocked(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.99},
            "five_hour": {"utilization": 0.99},
            "seven_day_sonnet": {"utilization": 0.2},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert blocked
        assert "Opus" in reason

    def test_weekly_high_5h_low_not_opus_blocked(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.99},
            "five_hour": {"utilization": 0.3},
            "seven_day_sonnet": {"utilization": 0.2},
        }
        blocked, _reason = is_subscription_blocked(usage)
        assert not blocked

    def test_sonnet_exhausted_blocked(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.3},
            "five_hour": {"utilization": 0.1},
            "seven_day_sonnet": {"utilization": 0.99},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert blocked
        assert "Sonnet" in reason

    def test_sonnet_missing_weekly_high_conservative_block(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.99},
            "five_hour": {"utilization": 0.99},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert blocked
        assert "Sonnet data missing" in reason

    def test_sonnet_missing_weekly_low_not_blocked(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.3},
            "five_hour": {"utilization": 0.1},
        }
        blocked, _reason = is_subscription_blocked(usage)
        assert not blocked

    def test_both_opus_and_sonnet_exhausted(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.99},
            "five_hour": {"utilization": 0.99},
            "seven_day_sonnet": {"utilization": 0.99},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert blocked
        assert "Opus" in reason
        assert "Sonnet" in reason

    def test_unknown_utilization_is_not_blocked(self) -> None:
        """An elapsed stale window is unknown, not exhausted and not 0% healthy."""
        usage = {
            "seven_day": {"utilization": None, "resets_in_seconds": 0},
            "five_hour": {"utilization": None, "resets_in_seconds": 0},
            "seven_day_sonnet": {"utilization": None, "resets_in_seconds": 0},
        }
        blocked, reason = is_subscription_blocked(usage)
        assert not blocked
        # Unknown is not healthy: the reason must not claim verified headroom.
        assert "unknown" in reason
        assert "healthy" not in reason


class TestSubscriptionPressureFromUsage:
    def test_weekly_only(self) -> None:
        usage = {"seven_day": {"utilization": 0.75}}
        score = subscription_pressure_from_usage(usage)
        assert score is not None
        assert score == 0.75

    def test_weekly_and_sonnet(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.6},
            "seven_day_sonnet": {"utilization": 0.8},
        }
        score = subscription_pressure_from_usage(usage)
        assert score is not None
        assert score == 0.8  # max of components

    def test_5h_within_short_reset_window_excluded(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.3},
            "five_hour": {"utilization": 0.9, "resets_in_seconds": 600},
        }
        score = subscription_pressure_from_usage(usage)
        assert score is not None
        assert score == 0.3  # 5h excluded, only weekly counts

    def test_5h_past_short_reset_window_included(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.3},
            "five_hour": {"utilization": 0.9, "resets_in_seconds": 7201},
        }
        score = subscription_pressure_from_usage(usage)
        assert score is not None
        assert score == 0.9  # max of 0.3 and 0.9

    def test_weekly_threshold_override_treats_value_as_exhausted(self) -> None:
        usage = {"seven_day": {"utilization": 0.8}}
        score = subscription_pressure_from_usage(usage, weekly_exhausted=0.8)
        assert score == 1.0

    def test_5h_threshold_override_treats_value_as_exhausted(self) -> None:
        usage = {
            "seven_day": {"utilization": 0.1},
            "five_hour": {"utilization": 0.7, "resets_in_seconds": 7201},
        }
        score = subscription_pressure_from_usage(usage, five_hour_threshold=0.7)
        assert score == 1.0

    def test_no_usage_data_returns_none(self) -> None:
        usage: dict = {}
        score = subscription_pressure_from_usage(usage)
        assert score is None

    def test_sonnet_weekly_uses_separate_threshold(self) -> None:
        # Sonnet at 90% — above sonnet_weekly_exhausted (0.85) but below weekly_exhausted (0.95).
        # Should report pressure=1.0, not 0.9 (regression: was using wrong threshold).
        usage = {"seven_day_sonnet": {"utilization": 0.90}}
        score = subscription_pressure_from_usage(usage)
        assert score == 1.0

    def test_sonnet_weekly_threshold_override(self) -> None:
        usage = {"seven_day_sonnet": {"utilization": 0.75}}
        score = subscription_pressure_from_usage(usage, sonnet_weekly_exhausted=0.75)
        assert score == 1.0


class TestLapsedObservation:
    """Once the window after the last seen reset has passed, nothing is known."""

    WEEK = 7 * 24 * 3600
    NOW = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)

    def _obs(self, age: timedelta) -> SubscriptionObservation:
        return SubscriptionObservation(
            track_resets={"seven_day": (self.NOW - age).isoformat()}
        )

    def test_current_window_has_remaining_time(self) -> None:
        obs = self._obs(timedelta(days=6, hours=23))
        assert remaining_until_observed_reset(
            obs, "seven_day", self.WEEK, now=self.NOW
        ) == pytest.approx(3600)

    @pytest.mark.parametrize("days", [7, 30])
    def test_lapsed_window_is_unknown(self, days: int) -> None:
        obs = self._obs(timedelta(days=days))
        args = (obs, "seven_day", self.WEEK)
        assert remaining_until_observed_reset(*args, now=self.NOW) is None
        assert pressure_from_observation(*args, now=self.NOW) is None


class TestLoadSubObservations:
    def test_skips_non_dict_json(self, tmp_path: Path) -> None:
        # A valid JSON array is not a dict — should be skipped, not crash
        (tmp_path / "bob.json").write_text("[1, 2, 3]")
        (tmp_path / "alice.json").write_text(
            '{"track_resets": {"seven_day": "2026-01-01T00:00:00+00:00"}}'
        )
        result = load_sub_observations(tmp_path)
        assert "bob" not in result  # skipped
        assert "alice" in result  # valid dict still loaded


class TestRecordSubResetTime:
    def test_non_dict_json_is_replaced(self, tmp_path: Path) -> None:
        obs_file = tmp_path / "bob.json"
        obs_file.write_text("[1, 2, 3]")  # valid JSON, not a dict
        # Should not raise — non-dict content is treated as corrupt/reset
        record_sub_reset_time(tmp_path, "bob", "seven_day")
        import json

        data = json.loads(obs_file.read_text())
        assert isinstance(data, dict)
        assert "seven_day" in data["track_resets"]

    def test_writes_observation(self, tmp_path: Path) -> None:
        record_sub_reset_time(tmp_path, "bob", "seven_day", "2026-01-01T00:00:00+00:00")
        data = (tmp_path / "bob.json").read_text()
        assert "seven_day" in data

    def test_concurrent_metric_updates_are_preserved(self, tmp_path: Path) -> None:
        metrics = [f"metric-{index}" for index in range(20)]
        processes = [
            multiprocessing.Process(
                target=record_sub_reset_time, args=(tmp_path, "bob", metric)
            )
            for metric in metrics
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join()
            assert process.exitcode == 0

        data = json.loads((tmp_path / "bob.json").read_text())
        assert set(data["track_resets"]) == set(metrics)

    def test_corrupt_file_does_not_raise(self, tmp_path: Path) -> None:
        obs_file = tmp_path / "bob.json"
        obs_file.write_text("CORRUPT {{{")
        # Should not raise — corrupt file is silently reset
        record_sub_reset_time(tmp_path, "bob", "seven_day")
        import json

        data = json.loads(obs_file.read_text())
        assert "track_resets" in data
        assert "seven_day" in data["track_resets"]

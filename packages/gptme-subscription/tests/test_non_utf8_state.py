"""Non-UTF-8 observation and rebalance state files should be treated as corrupt
rather than crashing with UnicodeDecodeError."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gptme_subscription.observation import (
    load_sub_observations,
    record_sub_reset_time,
)
from gptme_subscription.routing import load_rebalance_state


def test_record_sub_reset_time_recovers_from_non_utf8_file(tmp_path: Path) -> None:
    obs_file = tmp_path / "bob.json"
    obs_file.write_bytes(b'{"track_resets": "\xff\xfe')

    ts = "2026-12-22T00:00:00+00:00"
    record_sub_reset_time(tmp_path, "bob", "seven_day", timestamp=ts)

    data = json.loads(obs_file.read_text(encoding="utf-8"))
    assert data["track_resets"]["seven_day"] == ts


def test_load_sub_observations_skips_non_utf8_file(tmp_path: Path) -> None:
    (tmp_path / "alice.json").write_bytes(b'{"track_resets": "\xff\xfe')
    (tmp_path / "bob.json").write_text(
        json.dumps({"track_resets": {"seven_day": "2026-12-22T00:00:00+00:00"}}),
        encoding="utf-8",
    )

    observations = load_sub_observations(tmp_path)

    assert "alice" not in observations
    assert "bob" in observations
    assert observations["bob"].track_resets["seven_day"] == "2026-12-22T00:00:00+00:00"


def test_load_rebalance_state_returns_none_on_non_utf8_file(tmp_path: Path) -> None:
    state_path = tmp_path / "rebalance.json"
    state_path.write_bytes(b'{"target": "\xff\xfe')

    assert load_rebalance_state(state_path) is None


@pytest.mark.parametrize("track_resets", ["x", [], None])
def test_record_sub_reset_time_recovers_from_wrong_shape_track_resets(
    tmp_path: Path, track_resets: object
) -> None:
    obs_file = tmp_path / "bob.json"
    obs_file.write_text(
        json.dumps({"track_resets": track_resets, "metadata": {"k": "v"}}),
        encoding="utf-8",
    )

    ts = "2026-12-22T00:00:00+00:00"
    record_sub_reset_time(tmp_path, "bob", "seven_day", timestamp=ts)

    data = json.loads(obs_file.read_text(encoding="utf-8"))
    assert data == {"track_resets": {"seven_day": ts}, "metadata": {"k": "v"}}


@pytest.mark.parametrize("track_resets", ["x", [], None])
def test_load_sub_observations_ignores_wrong_shape_track_resets(
    tmp_path: Path, track_resets: object
) -> None:
    (tmp_path / "bob.json").write_text(
        json.dumps({"track_resets": track_resets}), encoding="utf-8"
    )

    assert load_sub_observations(tmp_path)["bob"].track_resets == {}

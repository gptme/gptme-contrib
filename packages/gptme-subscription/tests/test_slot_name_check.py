"""Slot names become file names, so they must be one plain part."""

from __future__ import annotations

from pathlib import Path

import pytest
from gptme_subscription.config import Config
from gptme_subscription.observation import record_sub_reset_time

BAD_NAMES = ["", ".", "..", "../escaped", "a/b", "/tmp/x", "a\\b", "C:x", "a\0b"]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_a_slot_name_that_is_not_a_plain_name_is_refused(
    tmp_path: Path, name: str
) -> None:
    obs_dir = tmp_path / "obs"
    with pytest.raises(ValueError, match="invalid subscription name"):
        record_sub_reset_time(obs_dir, name, "seven_day")
    with pytest.raises(ValueError, match="invalid subscription name"):
        Config(subscriptions=["primary"], creds_dir=tmp_path).slot_path(name)
    with pytest.raises(ValueError, match="invalid subscription name"):
        Config(subscriptions=["primary", name], creds_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "name", ["bob", "erik@example.com", "team-2.eu", "två ord", "..x"]
)
def test_an_ordinary_slot_name_works(tmp_path: Path, name: str) -> None:
    config = Config(subscriptions=[name], creds_dir=tmp_path)
    assert config.slot_path(name) == tmp_path / f".credentials.json.{name}"
    record_sub_reset_time(tmp_path, name, "seven_day")
    assert (tmp_path / f"{name}.json").is_file()

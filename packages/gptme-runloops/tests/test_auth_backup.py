"""Use the real lane policy without live binaries or usage calls."""

from unittest.mock import patch

import pytest
from gptme_runloops.auth_backup import select_auth_backup
from gptme_runloops.select_usage import PoolReading


@pytest.fixture
def choose(tmp_path, monkeypatch):
    cfg = tmp_path / "policy.toml"
    monkeypatch.setattr("gptme_runloops.select._binary_available", lambda _: True)

    def decide(text, backend="gptme", pool=None):
        cfg.write_text("[routing]\nschema_version = 1\n" + text)
        return select_auth_backup(
            "reserve", config_path=cfg, state_dir=tmp_path, backend=backend, pool=pool
        )

    return decide


API = """
[lanes.reserve]
arm = "gptme:gemini/flash"
scope = "lights-on"
"""


def test_independent_backend(choose):
    assert choose(API)["model"] == "gemini/flash"
    assert choose(API, "claude-code") is None
    assert choose(API.replace("lights-on", "full")) is None
    assert choose(API + "expires = 2000-01-01") is None
    assert choose("") is None
    with patch("gptme_runloops.select_lane._lane_block", return_value="blocked"):
        assert choose(API) is None


def test_subscription_requires_matching_pool_and_spare_capacity(choose):
    policy = """
[pools.second]
rank = 1
max_width = 1
usage_cache = "/unused"
[lanes.reserve]
arm = "claude-code:claude-opus-5-5"
scope = "lights-on"
pool = "second"
"""
    with patch("gptme_runloops.select_lane.read_pool_usage") as read:
        read.return_value = PoolReading()
        assert choose(policy, "claude-code", "second") is None
        read.return_value = PoolReading(used=0.8, elapsed=0.5)
        assert choose(policy, "claude-code", "second") is None
        read.return_value = PoolReading(used=0.2, elapsed=0.5)
        assert choose(policy, "claude-code", "other") is None
        assert choose(policy, "claude-code", "second")["width"] == 1

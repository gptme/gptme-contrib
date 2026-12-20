"""Use the real lane policy without live binaries or usage calls."""

import json
import os
from unittest.mock import patch

import pytest
from gptme_runloops.auth_backup import select_auth_backup


@pytest.fixture
def choose(tmp_path, monkeypatch):
    cfg = tmp_path / "policy.toml"
    monkeypatch.setattr("gptme_runloops.select._binary_available", lambda _: True)

    def decide(text, backend="gptme", pool=None, context=None):
        cfg.write_text("[routing]\nschema_version = 1\n" + text)
        return select_auth_backup(
            "reserve",
            config_path=cfg,
            state_dir=tmp_path,
            backend=backend,
            pool=pool,
            openrouter_context=context,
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


def test_subscription_requires_matching_pool_and_spare_capacity(choose, tmp_path):
    cache = tmp_path / "usage.json"
    policy = f"""
[pools.second]
rank = 1
max_width = 1
usage_cache = "{cache}"
[lanes.reserve]
arm = "claude-code:claude-opus-5-5"
scope = "lights-on"
pool = "second"
"""

    def select(text=policy, pool="second"):
        return choose(text, "claude-code", pool)

    assert select() is None
    data = {"seven_day": {"utilization": 0.8, "resets_in_seconds": 302400}}
    cache.write_text(json.dumps(data))
    assert select() is None
    data["seven_day"]["utilization"] = 0.2
    cache.write_text(json.dumps(data))
    assert select(pool="other") is None
    assert select()["width"] == 1
    os.utime(cache, (1, 1))
    assert select() is None
    with patch("gptme_runloops.select_lane.read_pool_usage") as read:
        for bad in ("", 'usage_command = "probe"'):
            assert select(policy.replace(f'usage_cache = "{cache}"', bad)) is None
        assert select(policy.replace("rank = 1", 'usage_command = "probe"')) is None
        assert select(policy.replace("rank = 1", 'usage_max_age_s = "bad"')) is None
        read.assert_not_called()


def test_openrouter_requires_an_explicit_unblocked_key(choose, tmp_path):
    policy = API.replace("gemini/flash", "openrouter/example/test")
    assert choose(policy) is None
    assert choose(policy, context="../bad") is None
    assert choose(policy, context="shared")
    assert choose(API.replace("gemini/flash", "alias")) is None

    shared = tmp_path / "openrouter-daily-limit-until.txt"
    scoped = tmp_path / "openrouter-autonomous-daily-limit-until.txt"
    account = tmp_path / "openrouter-account_credits-daily-limit-until.txt"
    future = "2099-01-01T00:00:00+00:00"
    shared.write_text(future)
    assert choose(policy, context="shared") is None
    assert choose(policy, context="autonomous")
    scoped.write_text(future)
    assert choose(policy, context="autonomous") is None
    scoped.write_text("2000-01-01T00:00:00+00:00")
    assert choose(policy, context="autonomous")
    account.write_text(future)
    assert choose(policy, context="autonomous") is None
    assert choose(API)

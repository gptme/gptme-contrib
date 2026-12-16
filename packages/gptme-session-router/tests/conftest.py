"""Every test gets its own HOME, router state, adapters state and Claude home:
nothing reads or writes the real ~/.local/state or ~/.claude (see the guard
test in test_router.py)."""

from __future__ import annotations

import pytest
from gptme_session_adapters import live


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SESSION_ROUTER_STATE", str(tmp_path / "router-state"))
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_STATE", str(tmp_path / "adapters-state"))
    monkeypatch.setenv(live.CC_HOME_ENV, str(tmp_path / "claude"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(live, "_CACHE", None)
    return tmp_path

"""Every test gets its own HOME, state dir and Claude home: nothing reads or
writes the real ~/.local/state or ~/.claude (see test_state_is_isolated)."""

from __future__ import annotations

import pytest
from gptme_session_adapters import live


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_STATE", str(tmp_path / "state"))
    monkeypatch.setenv(live.CC_HOME_ENV, str(tmp_path / "claude"))
    monkeypatch.setattr(live, "_CACHE", None)
    return tmp_path

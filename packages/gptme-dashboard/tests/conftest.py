"""Keep tests off the host's real session stores.

``gptme_sessions.discovery`` binds its default Claude Code and gptme roots to
``Path.home()`` at import time, so a test's ``monkeypatch.setenv("HOME", ...)``
does not move them. On a host with real sessions the fallback scans would read
them. Point every store (and HOME) at an empty directory instead; tests that need sessions
set their own location.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_session_stores(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
):
    empty: Path = tmp_path_factory.mktemp("no-sessions")
    for var in (
        "CLAUDE_HOME",
        "GPTME_CC_EXTRA_PROJECTS_DIRS",
        "GPTME_EXTRA_LOGS_DIRS",
        "GPTME_SESSIONS_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(empty / "claude"))
    monkeypatch.setenv("GPTME_LOGS_DIR", str(empty / "gptme-logs"))
    # server._gptme_logs_dir() reads XDG_DATA_HOME, not GPTME_LOGS_DIR, and its
    # macOS fallback resolves Path.home() at call time.
    monkeypatch.setenv("XDG_DATA_HOME", str(empty / "xdg"))
    monkeypatch.setenv("HOME", str(empty / "home"))

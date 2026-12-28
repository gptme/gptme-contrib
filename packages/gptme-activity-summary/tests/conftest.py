"""Shared isolation for gptme-activity-summary tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolate_extra_claude_project_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never scan a host's archived Claude Code transcripts.

    ``discover_cc_sessions`` adds every root in ``GPTME_CC_EXTRA_PROJECTS_DIRS``
    even when a test passes ``cc_dir``, so on a host with a large archive the
    session tests read all of it and appear to hang.
    """
    monkeypatch.delenv("GPTME_CC_EXTRA_PROJECTS_DIRS", raising=False)


@pytest.fixture(autouse=True)
def isolate_user_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never add the archive roots in a host's own gptme-sessions config file."""
    missing = tmp_path_factory.getbasetemp() / "no-config" / "config.toml"
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(missing))


@pytest.fixture(autouse=True)
def isolate_session_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Never load the host's own session records; tests that need some set this."""
    empty = tmp_path_factory.getbasetemp() / "no-session-records"
    monkeypatch.setenv("GPTME_SESSIONS_DIR", str(empty))

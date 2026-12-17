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

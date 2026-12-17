"""Shared fixtures for the action-receipts tests."""

from __future__ import annotations

import pytest
from gptme_action_receipts.hooks import session_taint


@pytest.fixture(autouse=True)
def _fresh_scope_gate_session_state():
    """The gate remembers per session which shell variables an earlier call
    changed; keep one test's exports out of the next."""
    session_taint.reset_session_state()
    yield
    session_taint.reset_session_state()

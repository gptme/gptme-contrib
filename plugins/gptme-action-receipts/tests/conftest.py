"""Shared fixtures for the action-receipts tests.

Also refuses to run a deny-path CI leg that would silently skip the deny tests.
The scope-gate deny tests skip on gptme < 0.37 (no ``ToolExecutePreData.deny()``)
and without ``current_workspace()``. On the 3.10 floor leg that is expected:
it resolves an older gptme. A leg that sets
``GPTME_ACTION_RECEIPTS_REQUIRE_DENY=1`` promises a gptme with both, so a
missing one must fail the run instead of turning the deny path into skips.
"""

from __future__ import annotations

import importlib
import os

import pytest
from gptme_action_receipts.hooks import session_taint

_REQUIRED = (
    ("gptme.hooks.types", "ToolExecutePreData", "deny"),
    ("gptme.util.workspace", "current_workspace", None),
)


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("GPTME_ACTION_RECEIPTS_REQUIRE_DENY") != "1":
        return
    missing = []
    for module, name, attr in _REQUIRED:
        try:
            obj = getattr(importlib.import_module(module), name)
        except (ImportError, AttributeError):
            missing.append(f"{module}.{name}")
            continue
        if attr is not None and not hasattr(obj, attr):
            missing.append(f"{module}.{name}.{attr}")
    if missing:
        raise pytest.UsageError(
            "GPTME_ACTION_RECEIPTS_REQUIRE_DENY=1 but the installed gptme lacks "
            + ", ".join(missing)
            + "; the deny-path tests would all be skipped"
        )


@pytest.fixture(autouse=True)
def _fresh_scope_gate_session_state():
    """The gate remembers per session which shell variables an earlier call
    changed; keep one test's exports out of the next."""
    session_taint.reset_session_state()
    yield
    session_taint.reset_session_state()

"""Pytest configuration for gptme_imagen tests."""

import os
from types import SimpleNamespace

import pytest


# query_consortium() rate-limits itself with real sleeps: ``query_delay``
# (default 0.5s) between model queries and exponential backoff between
# retries. Unit tests mock the model calls but not these sleeps, so the ~47
# unit tests spent about a minute sleeping. For tests that are not marked
# ``slow``, rebind the consortium module's ``time`` name to a stub whose
# ``sleep`` is a no-op. Rebinding the module attribute (instead of patching
# ``time.sleep`` on the shared stdlib module) keeps the effect scoped to
# gptme_consortium, so other code sleeping during a test still waits. To
# observe or override the sleeps in a test, patch the same path the fixture
# rebinds -- ``patch("gptme_consortium.tools.consortium.time.sleep")``.
# Patching the stdlib ``time.sleep`` has no effect on this module while the
# fixture is active, so such an assertion would silently see no calls.
# Slow/integration tests keep the real delays.
@pytest.fixture(autouse=True)
def _skip_rate_limit_sleeps(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
):
    if request.node.get_closest_marker("slow") is None:
        monkeypatch.setattr(
            "gptme_consortium.tools.consortium.time",
            SimpleNamespace(sleep=lambda _seconds: None),
        )


def pytest_configure(config):
    """Configure pytest markers."""
    config.addinivalue_line("markers", "slow: marks tests as slow (integration tests)")
    config.addinivalue_line("markers", "requires_api_keys: requires API keys to run")


@pytest.fixture
def mock_api_keys(monkeypatch):
    """Mock API keys for testing without real credentials."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-google")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-openai")


@pytest.fixture
def temp_output_dir(tmp_path):
    """Create a temporary directory for test outputs."""
    output_dir = tmp_path / "test_images"
    output_dir.mkdir()
    return output_dir


@pytest.fixture
def skip_if_no_api_keys():
    """Skip tests if required API keys are not available."""
    if not os.getenv("GOOGLE_API_KEY"):
        pytest.skip("GOOGLE_API_KEY not set")
    if not os.getenv("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY not set")

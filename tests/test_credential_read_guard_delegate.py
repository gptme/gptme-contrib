"""The print checker needs no installed gptme process or unreleased policy."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK = (
    Path(__file__).parent.parent
    / "scripts/claude-code-hooks/credential-value-read-guard.py"
)


def test_decisions_are_independent_of_installed_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location("credential_no_delegate_test", _HOOK)
    assert spec and spec.loader
    guard = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = guard
    spec.loader.exec_module(guard)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        pytest.fail("credential decisions must not start an external policy process")

    monkeypatch.setattr(subprocess, "run", unavailable)
    monkeypatch.setenv("PATH", "/no-installed-cli")
    assert guard.evaluate("cat .env")
    assert guard.evaluate("source .env") is None
    assert guard.evaluate("grep -c TOKEN .env") is None

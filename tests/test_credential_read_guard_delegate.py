"""Shared credential policy delegation and retained fallback behavior."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_HOOK = (
    Path(__file__).parent.parent
    / "scripts/claude-code-hooks/credential-value-read-guard.py"
)
_SPEC = importlib.util.spec_from_file_location("credential_delegate_test", _HOOK)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)


def payload(command: str = "cat .env", cwd: Path | None = None) -> dict[str, Any]:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        **({"cwd": str(cwd)} if cwd else {}),
    }


def deny() -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "fixture refusal [rule: secret-path]",
        }
    }


@pytest.mark.parametrize("stdout", ["", "  ", json.dumps(deny())])
def test_successful_delegate_is_used(
    stdout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: "/fixture/gptme-util")

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    def forbidden(*args: Any) -> None:
        pytest.fail("successful shared policy must not run the legacy checker")

    monkeypatch.setattr(guard.subprocess, "run", run)
    monkeypatch.setattr(guard, "evaluate", forbidden)
    result = guard.check(payload())
    assert result == (deny() if stdout.strip() else None)
    argv, kwargs = seen[0]
    assert argv == [
        "/fixture/gptme-util",
        "guard",
        "check",
        "--format",
        "claude",
        "--only",
        "secret-path",
        "--secret-policy",
        "contrib",
    ]
    assert json.loads(kwargs["input"]) == payload()
    assert kwargs["timeout"] == 3


@pytest.mark.parametrize(
    ("code", "stdout"),
    [
        (1, ""),
        (2, ""),
        (0, "not-json"),
        (0, "{}"),
        (0, "[]"),
        (0, "null"),
        (
            0,
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "WrongEvent",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "fixture",
                    }
                }
            ),
        ),
        (
            0,
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "",
                    }
                }
            ),
        ),
        (
            0,
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": None,
                    }
                }
            ),
        ),
        (0, '{"hookSpecificOutput": {}}'),
        (
            0,
            '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "permissionDecisionReason": "fixture"}}',
        ),
    ],
)
def test_invalid_or_failed_delegate_keeps_fallback(
    code: int, stdout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: "/fixture/gptme-util")
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, code, stdout=stdout, stderr=""),
    )
    assert guard.check(payload())["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert guard.check(payload("grep -c FIXTURE .env")) is None


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError(), subprocess.TimeoutExpired("fixture", 3), UnicodeError()],
)
def test_delegate_exceptions_keep_fallback(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: "/fixture/gptme-util")

    def failed(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(guard.subprocess, "run", failed)
    assert guard.check(payload())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_missing_delegate_keeps_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: None)
    assert guard.check(payload())["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.fixture
def shared_cli() -> str:
    exe = shutil.which("gptme-util")
    if exe is None:
        pytest.skip("gptme-util not installed")
    probe = subprocess.run(
        [
            exe,
            "guard",
            "check",
            "--format",
            "claude",
            "--only",
            "secret-path",
            "--secret-policy",
            "contrib",
        ],
        input=json.dumps(payload("true")),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if probe.returncode:
        pytest.skip(
            "installed gptme lacks the explicit credential compatibility policy"
        )
    return exe


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("cat .env", True),
        ("grep -r DOES_NOT_MATCH .", True),
        ("grep -c FIXTURE .env", False),
        ("source .env", False),
        ("AGENT_ALLOW_CREDENTIAL_READ=1 cat .env", False),
    ],
)
def test_actual_shared_cli(
    command: str,
    denied: bool,
    tmp_path: Path,
    shared_cli: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("FIXTURE=stand-in\n")
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: shared_cli)

    def forbidden(*args: Any) -> None:
        pytest.fail("actual shared CLI unexpectedly used the compatibility fallback")

    monkeypatch.setattr(guard, "evaluate", forbidden)
    assert bool(guard.check(payload(command, tmp_path))) == denied

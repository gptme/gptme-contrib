"""Compatibility contract for the shared quoting hook delegate."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "scripts/claude-code-hooks/gh-body-quoting-guard.py"
)


@pytest.fixture()
def guard(monkeypatch: pytest.MonkeyPatch) -> Any:
    spec = importlib.util.spec_from_file_location("quoting_delegate_contract", HOOK)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "find_gptme_util", lambda _cwd: "/fake/gptme-util")
    return module


def payload(tool: str = "Bash") -> dict[str, Any]:
    return {
        "tool_name": tool,
        "tool_input": {"command": "gh pr view 1", "timeout": 30000},
        "cwd": "/synthetic/workspace",
    }


def denial(decision: str = "deny") -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": "Synthetic shared policy result",
        }
    }


@pytest.mark.parametrize("tool", ["Bash", "Monitor"])
def test_delegate_preserves_inputs_and_limits_rule_scope(
    guard: Any, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    captured: dict[str, Any] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(guard.subprocess, "run", run)
    monkeypatch.setattr(
        guard, "_legacy_check", lambda _: pytest.fail("delegate succeeded")
    )
    original = payload(tool)
    assert guard.check(original) is None
    assert original["tool_name"] == tool
    assert captured["argv"] == [
        "/fake/gptme-util",
        "guard",
        "check",
        "--format",
        "claude",
        "--only",
        "gh-quoting",
    ]
    assert json.loads(captured["input"]) == {**original, "tool_name": "Bash"}
    assert captured["timeout"] == 2
    assert captured["capture_output"] is True
    assert captured["check"] is False
    assert captured["text"] is True


@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_shared_decision_is_returned_unchanged(
    guard: Any, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    response = denial(decision)
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, json.dumps(response), ""
        ),
    )
    monkeypatch.setattr(
        guard, "_legacy_check", lambda _: pytest.fail("delegate succeeded")
    )
    assert guard.check(payload()) == response


@pytest.mark.parametrize(
    "stdout",
    [
        "not JSON",
        "[]",
        "null",
        "{}",
        json.dumps({"hookSpecificOutput": []}),
        json.dumps({"hookSpecificOutput": {"permissionDecision": "deny"}}),
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "bad envelope",
                }
            }
        ),
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "permissionDecisionReason": "unexpected allow envelope",
                }
            }
        ),
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": None,
                }
            }
        ),
    ],
)
def test_unusable_delegate_output_runs_normalized_fallback(
    guard: Any, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    response = denial()
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout, ""),
    )

    def fallback(value: dict[str, Any]) -> dict[str, Any]:
        seen.append(value)
        return response

    monkeypatch.setattr(guard, "_legacy_check", fallback)
    assert guard.check(payload("Monitor")) == response
    assert seen == [{**payload(), "tool_name": "Bash"}]


@pytest.mark.parametrize("exit_code", [1, 2, 127])
def test_failed_delegate_cannot_silently_allow(
    guard: Any, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, exit_code, "", "failure"
        ),
    )
    response = denial()
    monkeypatch.setattr(guard, "_legacy_check", lambda _: response)
    assert guard.check(payload()) == response


@pytest.mark.parametrize(
    "error", [OSError("unavailable"), subprocess.TimeoutExpired("delegate", 2)]
)
def test_unavailable_delegate_runs_fallback(
    guard: Any, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(guard.subprocess, "run", unavailable)
    response = denial()
    monkeypatch.setattr(guard, "_legacy_check", lambda _: response)
    assert guard.check(payload()) == response


def test_missing_delegate_keeps_real_legacy_policy(
    guard: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: None)
    monkeypatch.setattr(
        guard.subprocess, "run", lambda *a, **k: pytest.fail("no delegate")
    )
    assert guard.check(payload("Monitor")) is None
    original = payload("Monitor")
    # Existing legacy corpus example; parse only, never execute this gh call.
    original["tool_input"]["command"] = 'gh pr comment 1 --body "$5"'
    result = guard.check(original)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        "text",
        {},
        {"tool_name": "Read"},
        {"tool_name": "Bash", "tool_input": {}},
        {"tool_name": "Bash", "tool_input": {"command": 1}},
    ],
)
def test_irrelevant_payload_never_launches_delegate(
    guard: Any, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    monkeypatch.setattr(
        guard.subprocess, "run", lambda *a, **k: pytest.fail("invalid input")
    )
    assert guard.check(value) is None


def test_in_process_main_uses_shared_delegate(
    guard: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    response = denial()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload("Monitor"))))
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, json.dumps(response), ""
        ),
    )
    assert guard.main() == 0
    assert json.loads(capsys.readouterr().out) == response

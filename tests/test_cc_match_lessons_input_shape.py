"""match-lessons fails open on hook input of the wrong shape (gptme-contrib#2516)."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "prompt text",
        {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": None},
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": ["s"],
            "prompt": "fix the failing build",
        },
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s",
            "tool_name": None,
            "tool_input": {"command": "ls"},
            "transcript_path": 7,
        },
    ],
)
def test_wrong_shape_input_fails_open(tmp_path, payload):
    """Valid JSON of the wrong shape must exit 0 without a traceback."""
    env = {**os.environ, "TMPDIR": str(tmp_path), "MATCH_LESSONS_VENV_REEXEC": "1"}
    result = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    if isinstance(payload, dict) and isinstance(payload.get("session_id"), list):
        receipts = tmp_path / "cc-session-unknown-lessons-receipts.jsonl"
        assert receipts.exists(), "malformed session ID bypassed main()"
        row = json.loads(receipts.read_text().splitlines()[-1])
        assert row["session_id"] == "unknown"
        assert row.get("reason") != "trivial_probe"


@pytest.mark.parametrize("session_id", [7, ["s"], None, "", "valid-session"])
@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse"])
@pytest.mark.parametrize("rag_available", [True, False])
def test_timeout_normalizes_session_id_for_receipt(
    tmp_path, monkeypatch, session_id, event, rag_available
):
    """Timeout recovery must receipt malformed IDs, just like normal matching."""
    spec = importlib.util.spec_from_file_location("match_lessons", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(hook, "_arm_hook_budget", lambda seconds: None)
    monkeypatch.setattr(hook, "_disarm_hook_budget", lambda: None)
    monkeypatch.setattr(hook, "_GPTME_RAG_AVAILABLE", rag_available)
    monkeypatch.setattr(
        hook,
        "_STDIN_CACHE",
        json.dumps({"hook_event_name": event, "session_id": session_id}),
    )

    def timed_out_main():
        raise TimeoutError("hook budget")

    monkeypatch.setattr(hook, "main", timed_out_main)
    with pytest.raises(SystemExit) as exc_info:
        hook._run_with_budget(5)
    assert exc_info.value.code == 0
    expected_id = session_id if session_id == "valid-session" else "unknown"
    receipts = tmp_path / f"cc-session-{expected_id}-lessons-receipts.jsonl"
    assert receipts.exists(), "timeout lost its emission receipt"
    rows = [json.loads(line) for line in receipts.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["session_id"] == expected_id
    assert rows[0]["reason"] == "hook_budget_timeout"
    assert rows[0]["hook"] == event
    assert rows[0]["outcome"] == "empty"
    assert rows[0]["bytes"] == 0
    assert rows[0].get("dependency_missing", False) is (not rag_available)

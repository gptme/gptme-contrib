"""match-lessons fails open on hook input of the wrong shape (gptme-contrib#2516)."""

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
        {"hook_event_name": "UserPromptSubmit", "session_id": ["s"], "prompt": "hi"},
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

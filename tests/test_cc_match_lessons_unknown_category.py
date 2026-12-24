"""MATCH_LESSONS_UNKNOWN_CATEGORY: gated lessons in a session without a category."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("gptme_rag")

HOOK_DIR = Path(__file__).resolve().parents[1] / "scripts" / "claude-code-hooks"
CATEGORY_VARS = (
    "CASCADE_CATEGORY",
    "CASCADE_EXECUTION_CATEGORY",
    "GRADE_CATEGORY",
    "WORKER_CATEGORY",
)


@pytest.mark.parametrize(
    "category, setting, gated_fires",
    [
        (None, None, False),
        (None, "exclude", False),
        (None, "include", True),
        ("code", "include", False),  # a known category still applies the gate
        ("social", None, True),
    ],
)
def test_unknown_category_setting(
    tmp_path: Path, category: str | None, setting: str | None, gated_fires: bool
) -> None:
    """The hook, run as Claude Code runs it, in a workspace with two lessons."""
    ws = tmp_path / "ws"
    (ws / "lessons").mkdir(parents=True)
    (ws / "gptme.toml").write_text('[lessons]\ndirs = ["lessons"]\n')
    for name, gate in (("gated", "  session_categories: [social]\n"), ("free", "")):
        (ws / "lessons" / f"{name}.md").write_text(
            f"---\nmatch:\n  keywords:\n    - frobnicate the widget\n{gate}"
            f"status: active\n---\n# Lesson {name}\n\nBody of {name}.\n"
        )
    (ws / ".claude").mkdir()
    (ws / ".claude" / "hooks").symlink_to(HOOK_DIR)

    drop = (*CATEGORY_VARS, "MATCH_LESSONS_UNKNOWN_CATEGORY", "HOLDOUT_LESSONS")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["TMPDIR"] = str(tmp_path)
    if category is not None:
        env["CASCADE_CATEGORY"] = category
    if setting is not None:
        env["MATCH_LESSONS_UNKNOWN_CATEGORY"] = setting
    result = subprocess.run(
        [sys.executable, str(ws / ".claude" / "hooks" / "match-lessons.py")],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "s",
                "prompt": "frobnicate the widget",
                "cwd": str(ws),
            }
        ),
        capture_output=True,
        text=True,
        env=env,
        cwd=ws,
        timeout=60,
        check=True,
    )
    output = json.loads(result.stdout)["hookSpecificOutput"]
    context = output.get("additionalContext", "")
    assert "Body of free." in context, result.stderr
    assert ("Body of gated." in context) is gated_fires

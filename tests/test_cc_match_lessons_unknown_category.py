"""MATCH_LESSONS_UNKNOWN_CATEGORY: gated lessons in a session without a category."""

from __future__ import annotations

import json
import os
import shutil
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


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    """A workspace with a gated and an ungated lesson for the same keyword."""
    ws = tmp_path / "ws"
    (ws / "lessons").mkdir(parents=True)
    (ws / "gptme.toml").write_text('[lessons]\ndirs = ["lessons"]\n')
    for name, gate in (("gated", "  session_categories: [social]\n"), ("free", "")):
        (ws / "lessons" / f"{name}.md").write_text(
            f"---\nmatch:\n  keywords:\n    - frobnicate the widget\n{gate}"
            f"status: active\n---\n# Lesson {name}\n\nBody of {name}.\n"
        )
    # A copy, not a link: the hook looks for its workspace above its real path,
    # and this checkout may itself sit inside an agent workspace.
    shutil.copytree(HOOK_DIR, ws / ".claude" / "hooks")
    return ws


def _run(ws: Path, session: str, category: str | None, setting: str | None) -> str:
    """The text the hook injects, run as Claude Code runs it."""
    drop = (*CATEGORY_VARS, "MATCH_LESSONS_UNKNOWN_CATEGORY", "HOLDOUT_LESSONS")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["TMPDIR"] = str(ws.parent)
    if category is not None:
        env["CASCADE_CATEGORY"] = category
    if setting is not None:
        env["MATCH_LESSONS_UNKNOWN_CATEGORY"] = setting
    result = subprocess.run(
        [sys.executable, str(ws / ".claude" / "hooks" / "match-lessons.py")],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session,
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
    return str(output.get("additionalContext", ""))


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
    ws: Path, category: str | None, setting: str | None, gated_fires: bool
) -> None:
    context = _run(ws, "s", category, setting)
    assert "Body of free." in context
    assert ("Body of gated." in context) is gated_fires


def test_turning_the_setting_on_is_not_a_repeated_prompt(ws: Path) -> None:
    """The fixed-prompt window must not hide the lessons the setting adds."""
    assert "Body of gated." not in _run(ws, "s1", None, None)
    assert "Body of gated." in _run(ws, "s2", None, "include")

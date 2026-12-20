"""Tests for Claude Code session matching in gptme_dashboard.generate."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_dashboard.generate import scan_recent_sessions


@pytest.mark.parametrize("with_cwd", [True, False])
def test_cc_sessions_hyphenated_workspace(tmp_path: Path, with_cwd: bool) -> None:
    """CC sessions are found when the workspace path contains '-' (the CC
    project dir name cannot be decoded back), and siblings are not matched."""
    workspace = tmp_path / "my-agent.workspace"
    projects = tmp_path / "claude" / "projects"
    cwds = [workspace]
    if with_cwd:
        # A subdirectory counts; a sibling sharing the name prefix does not.
        cwds += [workspace / "sub-dir", tmp_path / "my-agent.workspace-old"]
    for i, cwd in enumerate(cwds):
        cwd.mkdir(parents=True, exist_ok=True)
        project_dir = projects / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd.resolve()))
        project_dir.mkdir(parents=True)
        record = {"type": "user", "timestamp": "2026-01-10T00:00:00Z"}
        if with_cwd:
            record["cwd"] = str(cwd.resolve())
        (project_dir / f"session{i}.jsonl").write_text(json.dumps(record) + "\n")
    jsonls = sorted(projects.glob("*/*.jsonl"))

    with (
        patch("gptme_sessions.discovery.discover_gptme_sessions", lambda s, e: []),
        patch("gptme_sessions.discovery.discover_cc_sessions", lambda s, e: jsonls),
        patch("gptme_sessions.signals.extract_from_path", lambda p: {}),
    ):
        result = scan_recent_sessions(workspace)

    expected = ["session0", "session1"] if with_cwd else ["session0"]
    assert sorted(s["name"] for s in result) == expected

"""Malformed assistant messages must not break subagent discovery."""

import json
from pathlib import Path

import pytest

from gptme_sessions.transcript import subagent_record_files


@pytest.mark.parametrize("message", [None, [], "text", 42, False])
def test_subagent_discovery_skips_non_object_message(tmp_path: Path, message: object) -> None:
    parent = tmp_path / "parent.jsonl"
    parent.write_text(json.dumps({"type": "assistant", "message": message}) + "\n")
    child = tmp_path / "parent" / "subagents" / "agent-valid.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n")

    files = subagent_record_files(
        parent, teams_dir=tmp_path / "teams", projects_dir=tmp_path / "projects"
    )

    assert files == [child]


def test_subagent_discovery_handles_missing_parent(tmp_path: Path) -> None:
    assert (
        subagent_record_files(
            tmp_path / "gone.jsonl",
            teams_dir=tmp_path / "teams",
            projects_dir=tmp_path / "projects",
        )
        == []
    )

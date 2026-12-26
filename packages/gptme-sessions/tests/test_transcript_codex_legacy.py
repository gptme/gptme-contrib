"""Legacy top-level Codex records use the canonical normalized transcript."""

import json

import pytest
from pathlib import Path

from gptme_sessions.transcript import read_transcript


def test_legacy_top_level_codex_normalizes_messages_calls_and_results(tmp_path: Path):
    path = tmp_path / "legacy.jsonl"
    rows = [
        {"type": "message", "role": "user", "content": "Question"},
        {"type": "tool_call", "name": "shell", "input": {"command": "echo hello"}, "id": "call"},
        {"type": "tool_result", "output": "hello", "call_id": "call"},
        {"type": "message", "role": "assistant", "content": "Answer"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    transcript = read_transcript(path)
    assert transcript.harness == "codex"
    assert [message.role for message in transcript.messages] == [
        "user",
        "assistant",
        "tool_result",
        "assistant",
    ]
    assert transcript.messages[1].tool_name == "shell"
    assert transcript.messages[1].tool_input == {"command": "echo hello"}
    assert transcript.messages[1].tool_call_id == "call"
    assert transcript.messages[2].content == "hello"
    assert transcript.messages[2].tool_call_id == "call"


@pytest.mark.parametrize(
    "rows, expected",
    [
        (
            [
                {"role": "user", "content": "Native question"},
                {"type": "tool_call", "name": "metadata", "input": {}},
            ],
            "gptme",
        ),
        (
            [
                {"type": "user", "message": {"content": "Native question"}},
                {"type": "assistant", "message": {"content": []}},
                {"type": "tool_result", "output": "metadata"},
            ],
            "claude-code",
        ),
    ],
)
def test_native_transcripts_are_not_reclassified_by_a_later_legacy_shaped_row(
    tmp_path: Path, rows: list[dict], expected: str
):
    path = tmp_path / "native.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert read_transcript(path).harness == expected


@pytest.mark.parametrize(
    "record",
    [
        {"type": "tool_call", "name": "shell", "input": {"command": "echo hello"}},
        {"type": "tool_result", "output": "hello"},
    ],
)
def test_legacy_codex_can_begin_with_a_tool_record(tmp_path: Path, record: dict):
    path = tmp_path / "tool-first.jsonl"
    path.write_text(json.dumps(record), encoding="utf-8")
    transcript = read_transcript(path)
    assert transcript.harness == "codex"
    assert len(transcript.messages) == 1

"""Cursor's whole-file JSON conversations use the canonical transcript."""

import json
import os
from datetime import date, datetime
from pathlib import Path

import pytest

from gptme_sessions.discovery import discover_cursor_sessions
from gptme_sessions.transcript import read_transcript
from gptme_sessions.transcript_source import read_transcript_source


def write(path: Path, document: object, indent: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=indent), encoding="utf-8")
    return path


STANDARD = {
    "id": "conv-1",
    "title": "Fix the parser",
    "messages": [
        {"role": "user", "content": "Question", "timestamp": "2026-12-26T12:00:00Z"},
        {"role": "assistant", "content": [{"type": "text", "text": "Answer"}]},
        {"role": "tool", "content": "output", "timestamp": 1798286460000},
    ],
}


@pytest.mark.parametrize("indent", [None, 2])
def test_standard_document(tmp_path: Path, indent: int | None):
    path = write(tmp_path / "uuid" / "conversation.json", STANDARD, indent)
    transcript = read_transcript(path)
    assert transcript.harness == "cursor"
    assert (transcript.session_id, transcript.title) == ("conv-1", "Fix the parser")
    assert [(m.role, m.content) for m in transcript.messages] == [
        ("user", "Question"),
        ("assistant", "Answer"),
        ("tool_result", "output"),
    ]
    assert transcript.started_at == "2026-12-26T12:00:00+00:00"
    assert transcript.last_activity == "2026-12-26T12:01:00+00:00"
    assert transcript.file_modified_at is None


def test_session_id_falls_back_to_the_conversation_directory(tmp_path: Path):
    document = {"messages": [{"role": "user", "content": "Hi"}]}
    path = write(tmp_path / "some-uuid" / "conversation.json", document)
    transcript = read_transcript(path)
    assert transcript.session_id == "some-uuid"
    assert transcript.title is None
    assert transcript.started_at is None
    assert transcript.file_modified_at is not None


def test_workspace_history_keeps_conversations_apart(tmp_path: Path):
    document = {
        "allConversations": [
            {"composerId": "a", "bubbles": [{"type": "user", "text": "One"}]},
            {
                "composerId": "b",
                "bubbles": [{"type": "ai", "rawResponse": {"text": "Two"}}, {"type": "ai"}],
            },
        ]
    }
    path = write(tmp_path / "cursor-chat-history.json", document)
    rows = read_transcript_source(path).rows
    assert [(r["conversation_id"], r["role"], r["content"]) for r in rows] == [
        ("a", "user", "One"),
        ("b", "assistant", "Two"),
    ]
    assert read_transcript(path).session_id == "cursor-chat-history"


def test_workspace_histories_have_distinct_session_ids(tmp_path: Path):
    bubbles = [{"type": "user", "text": "Hi"}]
    named = {"allConversations": [{"composerId": c, "bubbles": bubbles} for c in "ab"]}
    unnamed = {"allConversations": [{"bubbles": bubbles}]}
    storage = tmp_path / "User" / "workspaceStorage"
    ids = [
        read_transcript(write(storage / name / "cursor-chat-history.json", document)).session_id
        for name, document in (("one", named), ("two", unnamed))
    ]
    assert ids == ["one", "two"]


def test_malformed_messages_do_not_hide_valid_ones(tmp_path: Path):
    document = {
        "messages": [
            None,
            "text",
            {"role": "user", "content": None},
            {"role": ["user"], "content": "odd role"},
            {"role": "user", "content": "kept", "timestamp": float("nan")},
            {"role": "user", "content": "also kept", "timestamp": "yesterday"},
        ]
    }
    transcript = read_transcript(write(tmp_path / "c.json", document))
    assert [(m.role, m.content, m.timestamp) for m in transcript.messages] == [
        ("system", "odd role", None),
        ("user", "kept", None),
        ("user", "also kept", None),
    ]


def test_sealed_member_is_read_from_data(tmp_path: Path):
    path = tmp_path / "gone" / "conversation.json"
    transcript = read_transcript(path, data=json.dumps(STANDARD).encode(), mtime_ns=0)
    assert [m.content for m in transcript.messages] == ["Question", "Answer", "output"]


@pytest.mark.parametrize("name, text", [("a.json", "{"), ("b.json", "[]"), ("c.json", '{"x": 1}')])
def test_other_json_files_are_not_cursor(tmp_path: Path, name: str, text: str):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    assert read_transcript(path).harness != "cursor"


def test_jsonl_row_with_a_messages_field_is_not_cursor(tmp_path: Path):
    path = write(tmp_path / "conversation.jsonl", {"role": "user", "content": "x", "messages": []})
    assert read_transcript(path).harness == "gptme"


def test_discovery_covers_every_layout_and_filters_by_date(tmp_path: Path):
    root = tmp_path / ".cursor"
    paths = [
        write(root / name, STANDARD)
        for name in (
            "User/workspaceStorage/hash/cursor-chat-history.json",
            "conversations/flat.json",
            "conversations/uuid/conversation.json",
            "cursor-chat-history.json",
        )
    ]
    (root / "conversations/empty").mkdir()
    write(root / "conversations/uuid/other.json", {})
    assert discover_cursor_sessions(date.min, date.max, root) == paths

    old = datetime(2026, 1, 2, 12).timestamp()
    os.utime(paths[1], (old, old))
    assert discover_cursor_sessions(date(2026, 1, 2), date(2026, 1, 2), root) == [paths[1]]
    assert discover_cursor_sessions(date.min, date.max, tmp_path / "missing") == []

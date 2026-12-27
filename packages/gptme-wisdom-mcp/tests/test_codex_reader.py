"""Opt-in Codex indexing consumes the shared transcript and discovery contracts."""

import json
import time
from collections.abc import Iterable

import pytest
from datetime import datetime
from pathlib import Path

from gptme_wisdom_mcp.indexer import SessionIndex, index_all_sessions
from gptme_wisdom_mcp.parsers import iter_codex_sessions, parse_codex_session


def write(path: Path, rows: Iterable[object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    return path


def modern_rows() -> list[dict]:
    return [
        {
            "type": "session_meta",
            "timestamp": "2026-12-26T12:00:00Z",
            "payload": {"originator": "codex_exec"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:00:01Z",
            "payload": {"type": "message", "role": "developer", "content": "privateboilerplate"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:01:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Find codexsearchneedle"}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:01:01Z",
            "payload": {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "reasoninguniqueneedle"}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:01:30Z",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "cmd",
                "arguments": json.dumps({"cmd": "x" * 220}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:01:45Z",
            "payload": {"type": "function_call_output", "call_id": "cmd", "output": "y" * 320},
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-26T12:02:00Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Found the answer"}],
            },
        },
    ]


def test_current_dated_codex_rollout_is_discovered_and_parsed(tmp_path: Path):
    path = write(tmp_path / ".codex/sessions/2026/12/26/session.jsonl", modern_rows())
    assert list(iter_codex_sessions(tmp_path)) == [path]
    doc = parse_codex_session(path)
    assert doc is not None
    assert (doc.source, doc.path, doc.title) == ("codex", str(path), "session")
    assert doc.content == (
        "[user] Find codexsearchneedle\n\n[tool:exec_command] "
        + "x" * 200
        + "\n\n[result] "
        + "y" * 300
        + "\n\n[assistant] Found the answer"
    )
    assert doc.date == datetime(2026, 12, 26, 12, 0, 1)
    assert doc.metadata == {"message_count": 4, "duration_minutes": 2.0}
    assert "codexsearchneedle" in doc.summary
    assert "privateboilerplate" not in doc.content
    assert "reasoninguniqueneedle" not in doc.content


def test_legacy_flat_codex_messages_and_tools_remain_readable(tmp_path: Path):
    path = write(
        tmp_path / ".codex/sessions/legacy.jsonl",
        [
            {
                "type": "message",
                "role": "user",
                "content": "Legacy question",
                "timestamp": "2025-01-02T10:00:00Z",
            },
            {
                "type": "tool_call",
                "name": "shell",
                "input": {"command": "echo hello"},
                "timestamp": "2025-01-02T10:01:00Z",
            },
            {"type": "tool_result", "output": "hello", "timestamp": "2025-01-02T10:02:00Z"},
            {
                "type": "message",
                "role": "assistant",
                "content": "Legacy answer",
                "timestamp": "2025-01-02T10:03:00Z",
            },
        ],
    )
    assert list(iter_codex_sessions(tmp_path)) == [path]
    doc = parse_codex_session(path)
    assert doc is not None
    assert doc.content == (
        "[user] Legacy question\n\n[tool:shell] echo hello\n\n[result] hello"
        "\n\n[assistant] Legacy answer"
    )
    assert doc.date == datetime(2025, 1, 2, 10)
    assert doc.metadata == {"message_count": 4, "duration_minutes": 3.0}


def test_bad_rows_do_not_hide_readable_codex_messages(tmp_path: Path):
    path = write(tmp_path / "session.jsonl", modern_rows())
    with path.open("a", encoding="utf-8") as handle:
        handle.write('\nnot json\n[]\n{"type":"response_item","payload":[]}\n')
    doc = parse_codex_session(path)
    assert doc is not None
    assert "codexsearchneedle" in doc.content
    empty = write(tmp_path / "empty.jsonl", [])
    assert parse_codex_session(empty) is None


def test_codex_index_persists_searchable_parent_content(tmp_path: Path):
    path = write(tmp_path / ".codex/sessions/2026/12/26/session.jsonl", modern_rows())
    db_path = tmp_path / "sessions.db"
    with SessionIndex(db_path) as index:
        assert index_all_sessions(index, codex_home_dir=tmp_path)["codex"] == 1
    with SessionIndex(db_path) as reopened:
        hits = reopened.search("codexsearchneedle", source="codex")
        assert len(hits) == 1
        assert hits[0]["path"] == str(path)
        assert reopened.search("privateboilerplate") == []
        assert reopened.search("reasoninguniqueneedle") == []


@pytest.mark.parametrize("scale", [1, 1000])
def test_legacy_codex_numeric_dates_keep_seconds_and_milliseconds(tmp_path: Path, scale: int):
    path = write(
        tmp_path / "legacy.jsonl",
        [
            {
                "type": "message",
                "role": "user",
                "content": "Question",
                "timestamp": 1735812000 * scale,
            },
            {
                "type": "message",
                "role": "assistant",
                "content": "Answer",
                "timestamp": 1735812180 * scale,
            },
        ],
    )
    doc = parse_codex_session(path)
    assert doc is not None
    assert doc.date == datetime(2025, 1, 2, 10)
    assert doc.metadata["duration_minutes"] == 3.0


def test_a_native_gptme_file_is_not_credited_as_a_codex_session(tmp_path: Path):
    path = write(tmp_path / "not-codex.jsonl", [{"role": "user", "content": "Native question"}])
    assert parse_codex_session(path) is None


def test_codex_schema_does_not_depend_on_a_known_client_name(tmp_path: Path):
    rows = modern_rows()
    rows[0]["payload"]["originator"] = "test-ide-client"
    path = write(tmp_path / "modern.jsonl", rows)
    assert parse_codex_session(path) is not None


def test_legacy_metadata_preamble_does_not_hide_typed_messages(tmp_path: Path):
    path = write(
        tmp_path / "legacy.jsonl",
        [
            {"id": "legacy", "timestamp": "2025-01-02T10:00:00Z"},
            {"type": "message", "role": "user", "content": "Legacy question"},
            {"type": "message", "role": "assistant", "content": "Legacy answer"},
        ],
    )
    doc = parse_codex_session(path)
    assert doc is not None
    assert doc.content == "[user] Legacy question\n\n[assistant] Legacy answer"
    # The preamble's start time dates the session, not the file's mtime.
    assert doc.date == datetime(2025, 1, 2, 10, 0, 0)


def test_legacy_preamble_before_timestamped_messages_starts_the_session(tmp_path: Path):
    path = write(
        tmp_path / "legacy.jsonl",
        [
            {"id": "legacy", "timestamp": "2025-01-02T23:59:00Z"},
            {
                "type": "message",
                "role": "user",
                "content": "Legacy question",
                "timestamp": "2025-01-03T00:01:00Z",
            },
            {
                "type": "message",
                "role": "assistant",
                "content": "Legacy answer",
                "timestamp": "2025-01-03T00:03:00Z",
            },
        ],
    )
    doc = parse_codex_session(path)
    assert doc is not None
    assert doc.date == datetime(2025, 1, 2, 23, 59)
    assert doc.metadata["duration_minutes"] == 4.0


def test_numeric_legacy_preamble_is_read_as_utc_on_any_host(tmp_path: Path, monkeypatch):
    # 1735812000 is 2025-01-02T10:00:00Z. Read as local time it would date the
    # session (and its duration) differently on every host timezone.
    path = write(
        tmp_path / "legacy.jsonl",
        [
            {"id": "legacy", "timestamp": 1735812000},
            {
                "type": "message",
                "role": "user",
                "content": "Legacy question",
                "timestamp": "2025-01-02T10:01:00Z",
            },
        ],
    )
    for tz in ("America/New_York", "Asia/Tokyo"):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        doc = parse_codex_session(path)
        assert doc is not None
        assert doc.date == datetime(2025, 1, 2, 10, 0, 0), tz
        assert doc.metadata["duration_minutes"] == 1.0, tz
    monkeypatch.undo()
    time.tzset()


def test_numeric_metadata_timestamp_does_not_crash_codex_conversion(tmp_path: Path):
    rows = modern_rows()
    rows[0]["timestamp"] = 1798286400
    path = write(tmp_path / "modern.jsonl", rows)
    doc = parse_codex_session(path)
    assert doc is not None
    assert "codexsearchneedle" in doc.content

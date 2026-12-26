"""Tests for owner filtering and incomplete_trailing_row detection in the shared reader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.transcript import read_transcript
from gptme_sessions.transcript_source import read_transcript_source


def _cc_row(
    row_type: str,
    session_id: str | None,
    text: str,
    *,
    ts: str = "2026-12-26T10:00:00Z",
    uuid: str | None = None,
    is_sidechain: bool = False,
    cwd: str = "/tmp/work",
) -> dict:
    row: dict = {
        "type": row_type,
        "timestamp": ts,
        "cwd": cwd,
        "message": {"role": row_type, "content": [{"type": "text", "text": text}]},
    }
    if session_id is not None:
        row["sessionId"] = session_id
    if uuid is not None:
        row["uuid"] = uuid
    if is_sidechain:
        row["isSidechain"] = True
    return row


def _write_jsonl(path: Path, rows: list[dict], *, trailing: str = "") -> None:
    content = "\n".join(json.dumps(r) for r in rows)
    if rows:
        content += "\n"
    content += trailing
    path.write_text(content, encoding="utf-8")


def test_owner_filters_resumed_claude_code_rows(tmp_path: Path) -> None:
    path = tmp_path / "sess-new.jsonl"
    rows = [
        _cc_row("user", "sess-old", "copied from earlier", ts="2026-12-26T09:00:00Z", uuid="u1"),
        _cc_row("assistant", "sess-old", "old reply", ts="2026-12-26T09:01:00Z", uuid="u2"),
        _cc_row("user", None, "missing sessionId", ts="2026-12-26T09:02:00Z", uuid="u3"),
        _cc_row("user", "sess-new", "new prompt", ts="2026-12-26T10:00:00Z", uuid="u4"),
        _cc_row(
            "assistant",
            "sess-new",
            "sidechain reply",
            ts="2026-12-26T10:00:30Z",
            uuid="u5",
            is_sidechain=True,
        ),
        _cc_row("assistant", "sess-new", "new reply", ts="2026-12-26T10:01:00Z", uuid="u6"),
    ]
    _write_jsonl(path, rows)

    unfiltered = read_transcript(path)
    assert [m.content for m in unfiltered.messages] == [
        "copied from earlier",
        "old reply",
        "missing sessionId",
        "new prompt",
        "new reply",
    ]
    assert unfiltered.incomplete_trailing_row is False

    filtered = read_transcript(path, owner="sess-new")
    assert [m.content for m in filtered.messages] == ["new prompt", "new reply"]
    assert filtered.started_at == "2026-12-26T10:00:00+00:00"
    assert filtered.last_activity == "2026-12-26T10:01:00+00:00"
    assert filtered.incomplete_trailing_row is False


def test_owner_reads_the_session_id_of_a_stream_json_capture(tmp_path: Path) -> None:
    """``claude -p --output-format stream-json`` spells the key ``session_id``."""
    path = tmp_path / "capture.jsonl"
    rows = []
    for sid, text in (("sess-old", "old reply"), ("sess-new", "new reply")):
        row = _cc_row("assistant", None, text, uuid=f"u-{sid}")
        rows.append({**row, "session_id": sid})
    _write_jsonl(path, rows, trailing='{"type": "assistant", "session_id": "sess-old", "mess')

    filtered = read_transcript(path, owner="sess-new")
    assert [m.content for m in filtered.messages] == ["new reply"]
    assert filtered.incomplete_trailing_row is False
    assert read_transcript(path, owner="sess-old").incomplete_trailing_row is True


@pytest.mark.parametrize(
    "tail",
    [
        # stream-json: session_id is written after the message, nested keys come first
        '{"type": "assistant", "message": {"content": [{"type": "tool_use", "input": '
        '{"session_id": "sess-old"}}]}, "session_id": "sess-new", "uu',
        '{"type": "assistant", "message": {"content": [{"type": "tool_use", "input": '
        '{"sessionId": "sess-old"}}',
        # a value that merely spells the key name, then the real key
        '{"type": "sessionId", "sessionId": "sess-new", "mess',
        # owner not yet written: unreadable means ours
        '{"type": "assistant", "session_id": "sess-n',
    ],
)
def test_trailing_row_owner_ignores_nested_session_ids(tmp_path: Path, tail: str) -> None:
    path = tmp_path / "capture.jsonl"
    _write_jsonl(
        path,
        [{**_cc_row("assistant", None, "done", uuid="u1"), "session_id": "sess-new"}],
        trailing=tail,
    )
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is True


@pytest.mark.parametrize(
    "tail",
    [
        '{"type": "assistant", "sessionId": "sess-\\u006eew", "message":',
        '{"type": "assistant", "session\\u0049d": "sess-new", "message":',
    ],
)
def test_trailing_row_owner_is_compared_decoded(tmp_path: Path, tail: str) -> None:
    """An escaped id means the same in a torn row as in the finished one."""
    path = tmp_path / "sess-new.jsonl"
    _write_jsonl(path, [_cc_row("user", "sess-new", "hello", uuid="u1")], trailing=tail)
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is True
    assert read_transcript(path, owner="sess-old").incomplete_trailing_row is False


def test_torn_only_row_of_another_session_is_not_ours(tmp_path: Path) -> None:
    """The id decides also when no complete row tells which harness wrote the file."""
    path = tmp_path / "sess-new.jsonl"
    path.write_text('{"type": "assistant", "sessionId": "sess-old", "message":', encoding="utf-8")
    assert read_transcript_source(path, owner="sess-new").incomplete_trailing_row is False
    assert read_transcript_source(path, owner="sess-old").incomplete_trailing_row is True
    path.write_text('{"role": "assistant", "content": "in pro', encoding="utf-8")
    assert read_transcript_source(path, owner="sess-new").incomplete_trailing_row is True


def test_owner_filters_foreign_metadata_rows(tmp_path: Path) -> None:
    path = tmp_path / "sess-new.jsonl"
    rows = [
        {"type": "custom-title", "sessionId": "sess-new", "customTitle": "New Title"},
        # Last one wins in cc_session_metadata, so only filtering keeps "New Title".
        {"type": "custom-title", "sessionId": "sess-old", "customTitle": "Old Title"},
        _cc_row("user", "sess-new", "hello", uuid="u1"),
    ]
    _write_jsonl(path, rows)

    filtered = read_transcript(path, owner="sess-new")
    assert filtered.title == "New Title"
    assert filtered.title_source == "custom"


def test_incomplete_trailing_row_claude_code_owner(tmp_path: Path) -> None:
    path = tmp_path / "sess-new.jsonl"
    base = [_cc_row("user", "sess-new", "hello", uuid="u1")]

    # Complete file ending with newline -> False
    _write_jsonl(path, base)
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is False

    # Valid JSON without trailing newline -> False
    path.write_text(json.dumps(base[0]), encoding="utf-8")
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is False

    # Trailing whitespace without newline -> False
    _write_jsonl(path, base, trailing="   ")
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is False

    # Malformed line WITH trailing newline -> False (complete corrupt line, not in-progress write)
    _write_jsonl(path, base, trailing='{"type": "assistant", "sessionId": "sess-new"\n')
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is False

    # Truncated trailing row belonging to our owner -> True
    _write_jsonl(path, base, trailing='{"type": "assistant", "sessionId": "sess-new", "message":')
    src = read_transcript_source(path, owner="sess-new")
    assert src.incomplete_trailing_row is True
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is True

    # Truncated trailing row belonging to another session -> False when owner is set, True when None
    _write_jsonl(path, base, trailing='{"type": "assistant", "sessionId": "sess-old", "message":')
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is False
    assert read_transcript(path, owner=None).incomplete_trailing_row is True

    # Truncated trailing row without sessionId yet -> conservatively True
    _write_jsonl(path, base, trailing='{"type": "assistant", "tim')
    assert read_transcript(path, owner="sess-new").incomplete_trailing_row is True


def test_incomplete_trailing_row_gptme_and_torn_utf8(tmp_path: Path) -> None:
    path = tmp_path / "conversation.jsonl"
    base = [{"role": "user", "content": "hi", "timestamp": "2026-12-26T10:00:00Z"}]

    # Truncated JSON in gptme transcript -> True
    _write_jsonl(path, base, trailing='{"role": "assistant", "content": "in progress')
    t = read_transcript(path)
    assert t.incomplete_trailing_row is True
    assert len(t.messages) == 1

    # Torn UTF-8 trailing bytes without newline -> True
    raw = (json.dumps(base[0]) + "\n").encode(
        "utf-8"
    ) + b'{"role": "assistant", "content": "\xe2\x80'
    path.write_bytes(raw)
    t_utf8 = read_transcript(path)
    assert t_utf8.incomplete_trailing_row is True
    assert len(t_utf8.messages) == 1


def test_owner_filter_infers_child_from_owners_turns_only(tmp_path: Path) -> None:
    # A foreign parent turn must not stop a sidechain-only owner from being a child.
    path = tmp_path / "capture.jsonl"
    rows = [
        _cc_row("user", "sess-old", "parent prompt", uuid="u1"),
        _cc_row("assistant", "sess-new", "child reply", uuid="a1", is_sidechain=True),
    ]
    _write_jsonl(path, rows)

    src = read_transcript_source(path, owner="sess-new")
    assert src.is_child is True
    assert [r.get("uuid") for r in src.rows] == ["a1"]

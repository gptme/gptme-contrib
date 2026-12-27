"""Opt-in Cursor indexing consumes the shared transcript and discovery contracts."""

import json
from datetime import datetime
from pathlib import Path

from gptme_wisdom_mcp.indexer import SessionIndex, index_all_sessions
from gptme_wisdom_mcp.parsers import iter_cursor_sessions, parse_cursor_session


def write(path: Path, document: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_document_fields(tmp_path: Path):
    path = write(
        tmp_path / ".cursor/conversations/uuid/conversation.json",
        {
            "id": "conv-1",
            "messages": [
                {"role": "user", "content": " Find it ", "timestamp": "2026-12-26T12:00:00Z"},
                {"role": "assistant", "content": "Found", "timestamp": "2026-12-26T12:03:00Z"},
            ],
        },
    )
    assert list(iter_cursor_sessions(tmp_path)) == [path]
    doc = parse_cursor_session(path)
    assert doc is not None
    assert (doc.source, doc.title) == ("cursor", "Find it")
    assert doc.content == "[user] Find it\n\n[assistant] Found"
    assert doc.date == datetime(2026, 12, 26, 12)
    assert doc.metadata == {"message_count": 2, "session_id": "conv-1", "duration_minutes": 3.0}


def test_index_finds_block_content_and_survives_a_corrupt_neighbour(tmp_path: Path):
    conversations = tmp_path / ".cursor/conversations"
    (conversations / "bad").mkdir(parents=True)
    (conversations / "bad/conversation.json").write_text("{", encoding="utf-8")
    block = [{"type": "text", "text": "cursorblockneedle"}]
    path = write(
        conversations / "good/conversation.json",
        {"title": "Good", "messages": [None, {"role": "assistant", "content": block}]},
    )
    index = SessionIndex(tmp_path / "index.db")
    counts = index_all_sessions(
        index,
        journal_dir=tmp_path / "none",
        gptme_logs_dir=tmp_path / "none",
        cc_projects_dir=tmp_path / "none",
        cursor_home_dir=tmp_path,
    )
    assert counts["cursor"] == 1
    results = index.search("cursorblockneedle", source="cursor")
    assert [r["path"] for r in results] == [str(path)]

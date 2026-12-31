"""Wisdom indexes the same parent transcript that the shared reader exposes."""

import json
from pathlib import Path

from gptme_wisdom_mcp.parsers import parse_claude_code_session, parse_gptme_log


def test_claude_parent_ignores_child_and_replayed_messages(tmp_path: Path):
    path = tmp_path / "parent.jsonl"
    user = {
        "type": "user",
        "uuid": "user-1",
        "timestamp": "2026-12-20T12:00:00Z",
        "slug": "parent-work",
        "message": {"content": "Review the parent task"},
    }
    answer = {
        "type": "assistant",
        "uuid": "answer-1",
        "timestamp": "2026-12-20T12:01:00Z",
        "message": {
            "model": "parent-model",
            "content": [{"type": "text", "text": "Parent answer"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }
    child = {
        **answer,
        "uuid": "child-1",
        "isSidechain": True,
        "message": {
            "model": "child-model",
            "content": [{"type": "text", "text": "Child-only material"}],
            "usage": {"input_tokens": 100, "output_tokens": 50},
        },
    }
    path.write_text("\n".join(json.dumps(row) for row in [user, child, answer, answer]))
    doc = parse_claude_code_session(path)
    assert doc is not None
    assert doc.content == "[user] Review the parent task\n\n[assistant] Parent answer"
    assert doc.title == "parent-work"
    assert doc.metadata == {
        "message_count": 2,
        "model": "parent-model",
        "input_tokens": 10,
        "output_tokens": 5,
        "duration_minutes": 1.0,
    }


def test_claude_explicit_child_keeps_own_messages(tmp_path: Path):
    path = tmp_path / "child.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "child-1",
                "agentId": "child",
                "timestamp": "2026-12-20T12:01:00Z",
                "message": {"content": [{"type": "text", "text": "Child answer"}]},
            }
        )
    )
    doc = parse_claude_code_session(path)
    assert doc is not None
    assert doc.content == "[assistant] Child answer"


def test_gptme_shared_reader_skips_non_message_records(tmp_path: Path):
    log_dir = tmp_path / "2026-12-20-helpful-session"
    log_dir.mkdir()
    rows = [
        {"role": "system", "content": "boilerplate"},
        {"role": "user", "content": "Question", "timestamp": "2026-12-20T12:00:00Z"},
        [],
        {
            "role": "assistant",
            "content": "<think>private</think>Answer",
            "timestamp": "2026-12-20T12:01:00Z",
        },
    ]
    (log_dir / "conversation.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    doc = parse_gptme_log(log_dir)
    assert doc is not None
    assert doc.content == "[user] Question\n\n[assistant] Answer"
    assert doc.metadata == {"duration_minutes": 1.0, "message_count": 2}


def test_index_all_sessions_uses_parent_view_and_persists(tmp_path: Path):
    from gptme_wisdom_mcp.indexer import SessionIndex, index_all_sessions

    projects = tmp_path / "projects"
    project = projects / "example"
    project.mkdir(parents=True)
    rows = [
        {"type": "user", "uuid": "u1", "message": {"content": "Parent question"}},
        {
            "type": "assistant",
            "uuid": "c1",
            "agentId": "child",
            "message": {
                "content": [{"type": "text", "text": "childuniquetoken"}],
            },
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "message": {
                "content": [{"type": "text", "text": "parentuniquetoken"}],
            },
        },
    ]
    (project / "session.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    db_path = tmp_path / "sessions.db"
    index = SessionIndex(db_path)
    assert index_all_sessions(index, cc_projects_dir=projects)["claude_code"] == 1
    index.close()
    reopened = SessionIndex(db_path)
    assert len(reopened.search("parentuniquetoken")) == 1
    assert reopened.search("childuniquetoken") == []
    reopened.close()


def test_claude_tool_results_are_bounded_and_not_user_text(tmp_path: Path):
    def user(uuid: str, content: object) -> dict:
        return {
            "type": "user",
            "uuid": uuid,
            "timestamp": "2026-12-20T12:00:00Z",
            "message": {"role": "user", "content": content},
        }

    output = "output " * 100 + "needle"
    result = {"type": "tool_result", "tool_use_id": "t"}
    rows = [
        user("1", [{"type": "text", "text": "Fix the"}, {"type": "text", "text": "parser"}]),
        user("2", [{**result, "content": output}]),
        user("3", [{**result, "content": [{"type": "text", "text": output}]}]),
        user("4", [{**result, "content": ""}]),
        user("5", [{**result, "content": "short"}, {"type": "text", "text": "Now test it"}]),
    ]
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows))
    doc = parse_claude_code_session(path)
    assert doc is not None
    assert doc.content.split("\n\n") == [
        "[user] Fix the\nparser",
        f"[result] {output[:300]}",
        f"[result] {output[:300]}",
        "[result] short",
        "[user] Now test it",
    ]

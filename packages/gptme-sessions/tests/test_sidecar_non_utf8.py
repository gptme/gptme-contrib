"""Regression tests for non-UTF-8 JSON sidecar files in gptme_sessions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.judge import write_alignment_grade
from gptme_sessions.record import SessionRecord
from gptme_sessions.session_tree import (
    _collect_local_subagents,
    read_session_tree,
    read_subagent_metadata,
)
from gptme_sessions.spans import extract_spans_from_cc_jsonl
from gptme_sessions.store import SessionStore


def test_collect_local_subagents_skips_non_utf8_meta(tmp_path: Path) -> None:
    """Corrupt non-UTF-8 .meta.json sidecar should not crash _collect_local_subagents."""
    parent_jsonl = tmp_path / "session-1.jsonl"
    parent_jsonl.write_text("", encoding="utf-8")

    sub_dir = tmp_path / "session-1" / "subagents"
    sub_dir.mkdir(parents=True)

    child_jsonl = sub_dir / "agent-bad.jsonl"
    child_jsonl.write_text("", encoding="utf-8")
    (sub_dir / "agent-bad.meta.json").write_bytes(b"\xff\xfe invalid utf-8")

    agent_map, workflow_files = _collect_local_subagents(parent_jsonl)

    assert agent_map == {}
    assert child_jsonl in workflow_files


def test_extract_spans_from_cc_jsonl_skips_non_utf8_subagent_meta(tmp_path: Path) -> None:
    """Corrupt non-UTF-8 .meta.json sidecar should not crash extract_spans_from_cc_jsonl."""
    parent_jsonl = tmp_path / "session-2.jsonl"
    parent_jsonl.write_text("", encoding="utf-8")

    sub_dir = tmp_path / "session-2" / "subagents"
    sub_dir.mkdir(parents=True)

    child_jsonl = sub_dir / "agent-1.jsonl"
    tool_use_entry = {
        "type": "assistant",
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {
            "content": [
                {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "echo hi"}}
            ]
        },
    }
    tool_result_entry = {
        "type": "user",
        "timestamp": "2026-01-01T00:00:01Z",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "tu-1", "content": "hi", "is_error": False}
            ]
        },
    }
    child_jsonl.write_text(
        json.dumps(tool_use_entry) + "\n" + json.dumps(tool_result_entry) + "\n",
        encoding="utf-8",
    )
    (sub_dir / "agent-1.meta.json").write_bytes(b"\x80\x81\x82")

    spans = extract_spans_from_cc_jsonl(
        parent_jsonl, session_id="session-2", include_subagents=True
    )

    assert len(spans) == 1
    assert spans[0].spawn_depth == 1
    assert spans[0].agent_type is None


def test_write_alignment_grade_skips_non_utf8_trajectory_ref(tmp_path: Path) -> None:
    """Corrupt non-UTF-8 trajectory_ref.json sidecar should not crash write_alignment_grade."""
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="sess-non-utf8", harness="unknown")
    store.append(rec)

    (tmp_path / "sess-non-utf8.trajectory_ref.json").write_bytes(b"\xff\xfe\xfd")

    ok = write_alignment_grade(
        session_id="sess-non-utf8",
        verdict={"score": 0.85, "reason": "good", "model": "test-model"},
        sessions_dir=tmp_path,
    )

    assert ok is True
    loaded = store.load_all()
    assert len(loaded) == 1
    assert loaded[0].llm_judge_score == 0.85


def test_collect_local_subagents_skips_non_dict_meta(tmp_path: Path) -> None:
    """Non-dict JSON .meta.json sidecar should fall back like malformed JSON."""
    parent_jsonl = tmp_path / "session-3.jsonl"
    parent_jsonl.write_text("", encoding="utf-8")

    sub_dir = tmp_path / "session-3" / "subagents"
    sub_dir.mkdir(parents=True)

    child_jsonl = sub_dir / "agent-list.jsonl"
    child_jsonl.write_text("", encoding="utf-8")
    (sub_dir / "agent-list.meta.json").write_text("[]", encoding="utf-8")

    agent_map, workflow_files = _collect_local_subagents(parent_jsonl)

    assert agent_map == {}
    assert child_jsonl in workflow_files


def test_extract_spans_from_cc_jsonl_handles_non_dict_and_bad_depth_meta(tmp_path: Path) -> None:
    """Non-dict .meta.json or non-numeric spawnDepth should fall back to depth=1."""
    parent_jsonl = tmp_path / "session-4.jsonl"
    parent_jsonl.write_text("", encoding="utf-8")

    sub_dir = tmp_path / "session-4" / "subagents"
    sub_dir.mkdir(parents=True)

    tool_use_entry = {
        "type": "assistant",
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {
            "content": [
                {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "echo hi"}}
            ]
        },
    }
    tool_result_entry = {
        "type": "user",
        "timestamp": "2026-01-01T00:00:01Z",
        "message": {
            "content": [
                {"type": "tool_result", "tool_use_id": "tu-1", "content": "hi", "is_error": False}
            ]
        },
    }
    jsonl_content = json.dumps(tool_use_entry) + "\n" + json.dumps(tool_result_entry) + "\n"

    (sub_dir / "agent-1.jsonl").write_text(jsonl_content, encoding="utf-8")
    (sub_dir / "agent-1.meta.json").write_text("[]", encoding="utf-8")

    (sub_dir / "agent-2.jsonl").write_text(jsonl_content, encoding="utf-8")
    (sub_dir / "agent-2.meta.json").write_text(
        json.dumps({"spawnDepth": "two", "agentType": "worker"}), encoding="utf-8"
    )

    spans = extract_spans_from_cc_jsonl(
        parent_jsonl, session_id="session-4", include_subagents=True
    )

    assert len(spans) == 2
    assert all(s.spawn_depth == 1 for s in spans)


def test_write_alignment_grade_skips_non_dict_trajectory_ref(tmp_path: Path) -> None:
    """Non-dict JSON trajectory_ref.json sidecar should not crash write_alignment_grade."""
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="sess-non-dict", harness="unknown")
    store.append(rec)

    (tmp_path / "sess-non-dict.trajectory_ref.json").write_text("null", encoding="utf-8")

    ok = write_alignment_grade(
        session_id="sess-non-dict",
        verdict={"score": 0.9, "reason": "good", "model": "test-model"},
        sessions_dir=tmp_path,
    )

    assert ok is True
    loaded = store.load_all()
    assert len(loaded) == 1
    assert loaded[0].llm_judge_score == 0.9


def test_read_session_tree_tolerates_invalid_spawn_depth(tmp_path: Path) -> None:
    """Non-numeric spawnDepth on a tool-linked sidecar should fall back, not crash."""
    parent_jsonl = tmp_path / "session-5.jsonl"
    tool_use_entry = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "tu-1", "name": "Agent", "input": {}}]},
    }
    parent_jsonl.write_text(json.dumps(tool_use_entry) + "\n", encoding="utf-8")

    sub_dir = tmp_path / "session-5" / "subagents"
    sub_dir.mkdir(parents=True)

    (sub_dir / "agent-1.jsonl").write_text("", encoding="utf-8")
    (sub_dir / "agent-1.meta.json").write_text(
        json.dumps({"toolUseId": "tu-1", "spawnDepth": "two"}), encoding="utf-8"
    )

    tree = read_session_tree(parent_jsonl)

    assert [child.spawn_depth for child in tree.subagents] == [1]


@pytest.mark.parametrize("bad_tool_use_id", [["tu-1"], {"a": 1}])
def test_read_session_tree_tolerates_non_string_tool_use_id(
    tmp_path: Path, bad_tool_use_id: object
) -> None:
    """Non-string toolUseId in .meta.json should fall back to workflow_files, not crash."""
    parent_jsonl = tmp_path / "session-6.jsonl"
    parent_jsonl.write_text("", encoding="utf-8")

    sub_dir = tmp_path / "session-6" / "subagents"
    sub_dir.mkdir(parents=True)

    child_jsonl = sub_dir / "agent-1.jsonl"
    child_jsonl.write_text("", encoding="utf-8")
    (sub_dir / "agent-1.meta.json").write_text(
        json.dumps({"toolUseId": bad_tool_use_id}), encoding="utf-8"
    )

    tree = read_session_tree(parent_jsonl)

    assert len(tree.subagents) == 1
    assert tree.subagents[0].tool_use_id is None
    assert tree.subagents[0].spawn_depth == 1


def test_read_subagent_metadata_decodes_utf8_regardless_of_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A UTF-8 sidecar must decode the same way when the locale default is cp1252."""
    child_jsonl = tmp_path / "agent-1.jsonl"
    child_jsonl.with_suffix(".meta.json").write_text(
        json.dumps({"description": "č"}, ensure_ascii=False), encoding="utf-8"
    )
    real_read_text = Path.read_text

    def cp1252_read_text(path: Path, encoding: str | None = None, errors=None) -> str:
        return real_read_text(path, encoding or "cp1252", errors)

    monkeypatch.setattr(Path, "read_text", cp1252_read_text)

    assert read_subagent_metadata(child_jsonl) == {"description": "č"}

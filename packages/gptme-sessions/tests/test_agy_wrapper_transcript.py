"""Wrapper streams retain tool interactions and the text surrounding them."""

import json
from pathlib import Path

from gptme_sessions.transcript import read_transcript


def _stream(index, state, at, **fields):
    return {
        "type": "stream_event",
        "recorded_at": at,
        "event": {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conversation-one",
                "step_index": index,
                "state": state,
                **fields,
            },
        },
    }


def test_wrapper_tool_steps_and_interleaved_text(tmp_path: Path) -> None:
    records = [
        {"type": "session_meta", "harness": "agy", "session_id": "run-one"},
        {"type": "user", "content": "check files", "recorded_at": "2026-12-27T10:00:00Z"},
        _stream(
            1, "ACTIVE", "2026-12-27T10:00:01Z", step_type="agent_response", text_delta="I will "
        ),
        _stream(
            1, "ACTIVE", "2026-12-27T10:00:02Z", step_type="agent_response", text_delta="read them."
        ),
        _stream(1, "DONE", "2026-12-27T10:00:03Z", step_type="agent_response"),
        _stream(
            2,
            "ACTIVE",
            "2026-12-27T10:00:04Z",
            step_type="tool",
            tool_name="read_file",
            tool_info={"parameters": {"Path": "/work/file"}},
        ),
        _stream(
            2,
            "DONE",
            "2026-12-27T10:00:05Z",
            step_type="tool",
            tool_name="read_file",
            tool_info={"parameters": {"Path": "/work/file"}, "output": "contents"},
        ),
        # A repeated terminal update must not become a second invocation.
        _stream(
            2,
            "DONE",
            "2026-12-27T10:00:05Z",
            step_type="tool",
            tool_name="read_file",
            tool_info={"parameters": {"Path": "/work/file"}, "output": "contents"},
        ),
        _stream(
            3,
            "ACTIVE",
            "2026-12-27T10:00:06Z",
            step_type="agent_response",
            text_delta="Now run tests.",
        ),
        _stream(
            4,
            "ACTIVE",
            "2026-12-27T10:00:07Z",
            step_type="tool",
            tool_name="run_command",
            tool_info={"parameters": {"CommandLine": "pytest"}},
        ),
        _stream(
            4,
            "ERROR",
            "2026-12-27T10:00:08Z",
            step_type="tool",
            tool_name="run_command",
            tool_info={
                "parameters": {"CommandLine": "pytest"},
                "output": "Command exited with code 1.",
            },
        ),
        _stream(
            5,
            "ACTIVE",
            "2026-12-27T10:00:09Z",
            step_type="agent_response",
            text_delta="Tests failed.",
        ),
        {"type": "result", "response": "Tests failed.", "recorded_at": "2026-12-27T10:00:10Z"},
    ]
    path = tmp_path / "wrapper.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    messages = read_transcript(path).messages
    calls = [m for m in messages if m.tool_name]
    results = [m for m in messages if m.role == "tool_result"]
    assert [m.tool_name for m in calls] == ["read_file", "run_command"]
    assert [m.tool_input for m in calls] == [{"Path": "/work/file"}, {"CommandLine": "pytest"}]
    assert [m.timestamp for m in calls] == ["2026-12-27T10:00:04Z", "2026-12-27T10:00:07Z"]
    assert [m.timestamp for m in results] == ["2026-12-27T10:00:05Z", "2026-12-27T10:00:08Z"]
    assert [m.tool_result for m in results] == ["contents", "Command exited with code 1."]
    assert [m.is_error for m in results] == [False, True]
    assert all(c.tool_call_id and c.tool_call_id == r.tool_call_id for c, r in zip(calls, results))
    assert [
        (m.role, m.content) for m in messages if not m.tool_name and m.role != "tool_result"
    ] == [
        ("user", "check files"),
        ("assistant", "I will read them."),
        ("assistant", "Now run tests."),
        ("assistant", "Tests failed."),
    ]
    assert [m.role for m in messages] == [
        "user",
        "assistant",
        "assistant",
        "tool_result",
        "assistant",
        "assistant",
        "tool_result",
        "assistant",
    ]


def test_terminal_only_steps_and_missing_identity_are_kept(tmp_path: Path) -> None:
    records = [
        {"type": "session_meta", "harness": "agy"},
        _stream(
            2,
            "DONE",
            "2026-12-27T10:00:01Z",
            step_type="tool",
            tool_info={"name": "read_file", "parameters": {"Path": "/a"}, "output": ""},
        ),
        _stream(
            3,
            "ERROR",
            "2026-12-27T10:00:02Z",
            step_type="tool",
            tool_info={"name": "read_file", "parameters": {"Path": "/b"}},
        ),
        {
            "type": "stream_event",
            "event": {"step_update": {"state": "DONE", "step_type": "tool", "tool_name": "one"}},
        },
        {
            "type": "stream_event",
            "event": {"step_update": {"state": "DONE", "step_type": "tool", "tool_name": "two"}},
        },
        {"type": "stream_event", "event": {"step_update": None}},
        {"type": "stream_event", "event": None},
        {"type": "result", "response": "done"},
    ]
    path = tmp_path / "wrapper.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    messages = read_transcript(path).messages
    assert [m.tool_name for m in messages if m.tool_name] == [
        "read_file",
        "read_file",
        "one",
        "two",
    ]
    results = [m for m in messages if m.role == "tool_result"]
    assert len(results) == 4
    assert results[1].is_error
    assert results[2].tool_call_id is None
    assert messages[-1].content == "done"


def test_identityless_text_deltas_coalesce_without_repeating_the_result(tmp_path: Path) -> None:
    records = [
        {"type": "session_meta", "harness": "agy"},
        {
            "type": "stream_event",
            "recorded_at": "2026-12-27T10:00:01Z",
            "event": {
                "step_update": {
                    "step_type": "agent_response",
                    "state": "ACTIVE",
                    "text_delta": "Tests ",
                }
            },
        },
        {
            "type": "stream_event",
            "recorded_at": "2026-12-27T10:00:02Z",
            "event": {
                "step_update": {
                    "step_type": "agent_response",
                    "state": "ACTIVE",
                    "text_delta": "failed.",
                }
            },
        },
        {"type": "result", "response": "Tests failed."},
    ]
    path = tmp_path / "wrapper.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    messages = read_transcript(path).messages
    assert [(m.role, m.content) for m in messages] == [("assistant", "Tests failed.")]
    assert messages[0].timestamp == "2026-12-27T10:00:01Z"


def test_overlapping_tool_steps_keep_invocations_in_issue_order(tmp_path: Path) -> None:
    records = [
        {"type": "session_meta", "harness": "agy"},
        _stream(
            1,
            "ACTIVE",
            "2026-12-27T10:00:01Z",
            step_type="tool",
            tool_name="first",
            tool_info={"parameters": {"x": 1}},
        ),
        _stream(
            2, "ACTIVE", "2026-12-27T10:00:02Z", step_type="agent_response", text_delta="In flight."
        ),
        _stream(3, "ACTIVE", "2026-12-27T10:00:03Z", step_type="tool", tool_name="second"),
        _stream(
            3,
            "DONE",
            "2026-12-27T10:00:04Z",
            step_type="tool",
            tool_name="second",
            tool_info={"output": "two"},
        ),
        _stream(
            1,
            "DONE",
            "2026-12-27T10:00:05Z",
            step_type="tool",
            tool_name="first",
            tool_info={"output": "one"},
        ),
        _stream(4, "ACTIVE", "2026-12-27T10:00:06Z", step_type="tool", tool_name="unfinished"),
    ]
    path = tmp_path / "wrapper.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    messages = read_transcript(path).messages
    assert [(m.role, m.tool_name, m.content) for m in messages] == [
        ("assistant", "first", ""),
        ("assistant", None, "In flight."),
        ("assistant", "second", ""),
        ("tool_result", None, "two"),
        ("tool_result", None, "one"),
    ]
    assert [m.timestamp for m in messages] == sorted(m.timestamp for m in messages)
    assert messages[0].tool_input == {"x": 1}
    assert messages[0].tool_call_id == messages[-1].tool_call_id
    assert messages[2].tool_call_id == messages[3].tool_call_id


def test_result_after_an_unfinished_tool_step_is_not_repeated(tmp_path: Path) -> None:
    records = [
        {"type": "session_meta", "harness": "agy"},
        _stream(
            1,
            "ACTIVE",
            "2026-12-27T10:00:01Z",
            step_type="agent_response",
            text_delta="Tests failed.",
        ),
        _stream(2, "ACTIVE", "2026-12-27T10:00:02Z", step_type="tool", tool_name="run_command"),
        {"type": "result", "response": "Tests failed."},
    ]
    path = tmp_path / "wrapper.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    messages = read_transcript(path).messages
    assert [(m.role, m.content) for m in messages] == [("assistant", "Tests failed.")]

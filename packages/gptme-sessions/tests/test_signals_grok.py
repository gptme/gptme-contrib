"""Unit tests for Grok Build streaming-json signal extraction.

Grok Build records are NDJSON with typed fields:
  available_commands, thought, tool_call, tool_call_update, text, usage, end.

The extractor detects this format via the opening `available_commands` record
and dispatches to extract_signals_grok / extract_usage_grok.
"""

from __future__ import annotations

import os
import pytest

from gptme_sessions.signals import (
    _detect_format,
    extract_signals_grok,
    extract_usage_grok,
)

# ─── Helpers ─────────────────────────────────────────────────────────────────


def _available_commands() -> dict:
    return {
        "type": "available_commands",
        "commands": ["run_terminal_command", "write", "search_replace", "read"],
    }


def _thought(text: str = "thinking...") -> dict:
    return {"type": "thought", "content": text}


def _tool_call(
    tool_name: str,
    raw_input: dict,
    call_id: str = "tc1",
) -> dict:
    return {
        "type": "tool_call",
        "toolName": tool_name,
        "toolCallId": call_id,
        "rawInput": raw_input,
    }


def _tool_call_update(
    call_id: str = "tc1",
    status: str = "completed",
    raw_output: dict | None = None,
    exit_code: int = 0,
) -> dict:
    output = (
        raw_output if raw_output is not None else {"exit_code": exit_code, "output_for_prompt": ""}
    )
    return {
        "type": "tool_call_update",
        "toolCallId": call_id,
        "status": status,
        "rawOutput": output,
    }


def _text(content: str = "Done.") -> dict:
    return {"type": "text", "content": content}


def _end_record(
    input_tokens: int = 100,
    output_tokens: int = 50,
    model: str = "grok-4.5-build",
    stop_reason: str | None = "end_turn",
) -> dict:
    record = {
        "type": "end",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": 0,
        },
        "modelUsage": {model: {"input_tokens": input_tokens, "output_tokens": output_tokens}},
    }
    if stop_reason is not None:
        record["stopReason"] = stop_reason
    return record


# ─── _detect_format ──────────────────────────────────────────────────────────


def test_detect_format_grok_on_available_commands_first_record():
    msgs = [_available_commands(), _thought()]
    assert _detect_format(msgs) == "grok"


def test_detect_format_grok_not_triggered_by_other_types():
    """Non-grok streams (gptme, CC) must not be mis-detected as grok."""
    cc_msgs = [
        {
            "type": "system",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {"role": "system", "content": "You are an AI."},
        },
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "assistant", "content": []},
        },
    ]
    fmt = _detect_format(cc_msgs)
    assert fmt != "grok"


def test_detect_format_empty_returns_gptme_default():
    # _detect_format falls back to 'gptme' when no records match any known format.
    assert _detect_format([]) == "gptme"


# ─── extract_signals_grok ────────────────────────────────────────────────────


def test_extract_signals_grok_empty_trajectory_returns_clean_structure():
    sigs = extract_signals_grok([])
    assert sigs["tool_calls"] == {}
    assert sigs["git_commits"] == []
    assert sigs["file_writes"] == []
    assert sigs["deliverables"] == []


def test_extract_signals_grok_run_terminal_command_counted():
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "ls -la"}, "tc1"),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": "total 8\n"}),
    ]
    sigs = extract_signals_grok(msgs)
    assert sigs["tool_calls"]["run_terminal_command"] == 1
    assert sigs["git_commits"] == []
    assert sigs["file_writes"] == []


def test_extract_signals_grok_git_commit_detected_from_output():
    commit_output = "[master abc1234] feat: add grok extractor\n 3 files changed\n"
    msgs = [
        _available_commands(),
        _tool_call(
            "run_terminal_command",
            {"command": "git commit src/foo.py -m 'feat: add grok extractor'"},
            "tc1",
        ),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": commit_output}),
        _text("Committed."),
    ]
    sigs = extract_signals_grok(msgs)
    assert len(sigs["git_commits"]) == 1
    assert "abc1234" in sigs["git_commits"][0]
    assert "abc1234" in sigs["deliverables"][0]


def test_extract_signals_grok_commit_with_git_global_options_detected():
    msgs = [
        _available_commands(),
        _tool_call(
            "run_terminal_command",
            {"command": 'git -c user.name=Bob commit -m "fix: x"'},
            "tc1",
        ),
        _tool_call_update(
            "tc1", raw_output={"exit_code": 0, "output_for_prompt": "[topic 1a2b3c4d] fix: x\n"}
        ),
    ]
    sigs = extract_signals_grok(msgs)
    assert any("1a2b3c4d" in c for c in sigs["git_commits"])


def test_extract_signals_grok_git_safe_commit_also_detected():
    """git-safe-commit output should be parsed the same as plain git commit."""
    commit_output = "[master f3ad1ab] fix: cleanup\n 1 file changed\n"
    msgs = [
        _available_commands(),
        _tool_call(
            "run_terminal_command",
            {"command": "git-safe-commit --scope-only file.py -m 'fix: cleanup'"},
            "tc1",
        ),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": commit_output}),
    ]
    sigs = extract_signals_grok(msgs)
    assert any("f3ad1ab" in c for c in sigs["git_commits"])


def test_extract_signals_grok_no_commit_when_git_command_absent():
    """A run_terminal_command that does NOT call git commit must not produce a commit record."""
    commit_output = "[master abc9999] feat: thing"  # looks like commit but command differs
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "cat CHANGELOG.md"}, "tc1"),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": commit_output}),
    ]
    sigs = extract_signals_grok(msgs)
    assert sigs["git_commits"] == []


def test_extract_signals_grok_write_tool_captured_as_file_write():
    msgs = [
        _available_commands(),
        _tool_call("write", {"path": "/home/bob/bob/scripts/foo.py", "content": "x=1"}, "tc1"),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": "Written."}),
    ]
    sigs = extract_signals_grok(msgs)
    assert "/home/bob/bob/scripts/foo.py" in sigs["file_writes"]
    assert "/home/bob/bob/scripts/foo.py" in sigs["deliverables"]


def test_extract_signals_grok_search_replace_captured_as_file_write():
    msgs = [
        _available_commands(),
        _tool_call(
            "search_replace", {"path": "/home/bob/bob/AGENTS.md", "old": "foo", "new": "bar"}, "tc1"
        ),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": "Replaced."}),
    ]
    sigs = extract_signals_grok(msgs)
    assert "/home/bob/bob/AGENTS.md" in sigs["file_writes"]


def test_extract_signals_grok_journal_path_goes_to_journal_paths_not_file_writes():
    msgs = [
        _available_commands(),
        _tool_call(
            "write",
            {
                "path": "/home/bob/bob/journal/2026-08-04/autonomous-session-f3ad.md",
                "content": "# Session",
            },
            "tc1",
        ),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": "Written."}),
    ]
    sigs = extract_signals_grok(msgs)
    assert "/home/bob/bob/journal/2026-08-04/autonomous-session-f3ad.md" in sigs["journal_paths"]
    assert "/home/bob/bob/journal/2026-08-04/autonomous-session-f3ad.md" not in sigs["file_writes"]


def test_extract_signals_grok_non_completed_update_skipped():
    """tool_call_update with status != 'completed' must not be parsed for output."""
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "git commit file.py -m 'feat: x'"}, "tc1"),
        # status=running — should be ignored even if output looks like a commit
        {
            "type": "tool_call_update",
            "toolCallId": "tc1",
            "status": "running",
            "rawOutput": {"exit_code": 0, "output_for_prompt": "[master abc0000] feat: x"},
        },
    ]
    sigs = extract_signals_grok(msgs)
    assert sigs["git_commits"] == []


def test_extract_signals_grok_error_count_incremented_on_nonzero_exit():
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "make test"}, "tc1"),
        _tool_call_update("tc1", raw_output={"exit_code": 1, "output_for_prompt": "FAILED"}),
    ]
    sigs = extract_signals_grok(msgs)
    assert sigs["error_count"] >= 1


def test_extract_signals_grok_multiple_tool_calls_aggregated():
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "ls"}, "tc1"),
        _tool_call_update("tc1"),
        _tool_call("write", {"path": "/tmp/a.py", "content": ""}, "tc2"),
        _tool_call_update("tc2"),
        _tool_call("run_terminal_command", {"command": "cat /tmp/a.py"}, "tc3"),
        _tool_call_update("tc3"),
    ]
    sigs = extract_signals_grok(msgs)
    assert sigs["tool_calls"]["run_terminal_command"] == 2
    assert sigs["tool_calls"]["write"] == 1


def test_extract_signals_grok_duplicate_commits_deduplicated():
    """The same commit SHA appearing twice must yield only one deliverable."""
    commit_output = "[master aaabbb1] feat: thing"
    msgs = [
        _available_commands(),
        _tool_call("run_terminal_command", {"command": "git commit f.py -m 'feat: thing'"}, "tc1"),
        _tool_call_update("tc1", raw_output={"exit_code": 0, "output_for_prompt": commit_output}),
        _tool_call("run_terminal_command", {"command": "git commit -m 'feat: thing'"}, "tc2"),
        _tool_call_update("tc2", raw_output={"exit_code": 0, "output_for_prompt": commit_output}),
    ]
    sigs = extract_signals_grok(msgs)
    assert len(sigs["git_commits"]) == 1


# ─── extract_usage_grok ──────────────────────────────────────────────────────


def test_extract_usage_grok_reads_from_end_record():
    msgs = [
        _available_commands(),
        _text("Done."),
        _end_record(input_tokens=7170, output_tokens=114, model="grok-4.5-build"),
    ]
    usage = extract_usage_grok(msgs)
    assert usage["input_tokens"] == 7170
    assert usage["output_tokens"] == 114
    assert usage["model"] == "grok-4.5-build"
    assert usage["stop_reason"] == "end_turn"
    assert "sys_prompt_tokens" not in usage
    assert "context_peak_tokens" not in usage


def test_extract_usage_grok_context_from_turns_totals_from_end():
    msgs = [
        _available_commands(),
        {"type": "usage", "usage": {"input_tokens": 100, "output_tokens": 10}},
        {
            "type": "usage",
            "usage": {
                "input_tokens": 20,
                "output_tokens": 1000,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 30,
            },
        },
        # A smaller turn after compaction must not replace the peak.
        {"type": "usage", "usage": {"input_tokens": 50, "output_tokens": 10}},
        {
            **_end_record(input_tokens=4000, output_tokens=1020),
            "usage": {
                "input_tokens": 4000,
                "output_tokens": 1020,
                "cache_read_input_tokens": 5000,
                "cache_creation_input_tokens": 300,
            },
        },
    ]
    usage = extract_usage_grok(msgs)
    assert usage["sys_prompt_tokens"] == 100
    assert usage["context_peak_tokens"] == 150
    assert usage["input_tokens"] == 4000
    assert usage["output_tokens"] == 1020
    assert usage["cache_read_tokens"] == 5000
    assert usage["cache_creation_tokens"] == 300
    assert usage["total_tokens"] == 10320
    assert usage["stop_reason"] == "end_turn"


def test_extract_usage_grok_incomplete_stream_keeps_observed_usage():
    msgs = [
        _available_commands(),
        {"type": "usage", "usage": None},
        {"type": "usage", "usage": {}},
        {
            "type": "usage",
            "usage": {"input_tokens": 100, "output_tokens": 10},
        },
        {
            "type": "usage",
            "usage": {
                "input_tokens": 20,
                "output_tokens": 30,
                "cache_read_input_tokens": 100,
            },
        },
    ]
    usage = extract_usage_grok(msgs)
    assert usage["sys_prompt_tokens"] == 100
    assert usage["context_peak_tokens"] == 120
    assert usage["input_tokens"] == 120
    assert usage["output_tokens"] == 40
    assert usage["cache_read_tokens"] == 100
    assert usage["total_tokens"] == 260
    assert "stop_reason" not in usage


def test_extract_usage_grok_stop_reason_without_usage():
    msgs = [
        _available_commands(),
        {"type": "end", "stopReason": "error"},
    ]
    usage = extract_usage_grok(msgs)
    assert usage == {"stop_reason": "error"}


def test_extract_usage_grok_omits_stop_reason_when_absent():
    msgs = [
        _available_commands(),
        _end_record(stop_reason=None),
    ]
    usage = extract_usage_grok(msgs)
    assert "stop_reason" not in usage


def test_extract_usage_grok_empty_trajectory():
    assert extract_usage_grok([]) == {}


def test_extract_usage_grok_no_end_record():
    msgs = [_available_commands(), _text("incomplete")]
    assert extract_usage_grok(msgs) == {}


def test_extract_usage_grok_cache_read_tokens_included():
    msgs = [
        _available_commands(),
        {
            "type": "end",
            "usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_input_tokens": 29184},
            "modelUsage": {"grok-4.5-build": {}},
        },
    ]
    usage = extract_usage_grok(msgs)
    assert usage["cache_read_tokens"] == 29184
    assert usage["total_tokens"] == 30234


def test_background_task_commit_via_task_output():
    """grok CLI >=0.2.117: run_terminal_command completes with a
    BackgroundTaskStarted envelope; output arrives via a later
    get_command_or_subagent_output TaskOutput result. Commits must be detected
    there (2026-08-20: 6/8 productive sessions graded noop without this)."""
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git-safe-commit --scope-only f.py -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": "/nonexistent/t1.log",
                "status": "running",
            },
        },
        {
            "type": "tool_call",
            "toolCallId": "c2",
            "toolName": "get_command_or_subagent_output",
            "rawInput": {"task_ids": ["t1"]},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c2",
            "status": "completed",
            "rawOutput": {
                "type": "TaskOutput",
                "Result": {
                    "task_id": "t1",
                    "command": "git-safe-commit --scope-only f.py -m 'fix: x'",
                    "exit_code": 0,
                    "output": "[master abc1234] fix: x\n 1 file changed",
                },
            },
        },
        {"type": "text", "data": "done"},
    ]
    signals = extract_signals_grok(msgs)
    assert signals["git_commits"] == ["fix: x (abc1234)"]
    assert signals["deliverables"] == ["fix: x (abc1234)"]


def test_background_task_commit_via_output_file(tmp_path, monkeypatch):
    """Output never re-entered the transcript: fall back to the on-disk log."""
    terminal_dir = tmp_path / "sessions" / "encoded-cwd" / "session-id" / "terminal"
    terminal_dir.mkdir(parents=True)
    log = terminal_dir / "t9.log"
    log.write_text("[master beef123] feat: y\n 2 files changed")
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", tmp_path / "sessions")
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'feat: y'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t9",
                "output_file": str(log),
                "status": "running",
            },
        },
        {"type": "end", "sessionId": "session-id"},
    ]
    signals = extract_signals_grok(msgs)
    assert signals["git_commits"] == ["feat: y (beef123)"]


def test_background_task_partial_commit_output_falls_back_to_complete_log(tmp_path, monkeypatch):
    """One streamed commit must not suppress later commits in the complete log."""
    sessions_dir = tmp_path / "sessions"
    terminal_dir = sessions_dir / "encoded-cwd" / "session-id" / "terminal"
    terminal_dir.mkdir(parents=True)
    log = terminal_dir / "t9.log"
    log.write_text(
        "[master beef123] feat: first\n"
        " 1 file changed\n"
        "[master cafe456] feat: second\n"
        " 1 file changed"
    )
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", sessions_dir)
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'feat: first' && git commit -m 'feat: second'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t9",
                "output_file": str(log),
            },
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c2",
            "status": "completed",
            "rawOutput": {
                "type": "TaskOutput",
                "Result": {
                    "task_id": "t9",
                    "exit_code": 0,
                    "output": "[master beef123] feat: first\n 1 file changed",
                },
            },
        },
        {"type": "end", "sessionId": "session-id"},
    ]

    assert extract_signals_grok(msgs)["git_commits"] == [
        "feat: first (beef123)",
        "feat: second (cafe456)",
    ]


def test_background_task_output_file_outside_grok_sessions_is_rejected(tmp_path):
    """A crafted trajectory must not make signal extraction read arbitrary files."""
    log = tmp_path / "outside.log"
    log.write_text("[master bad1234] fix: should not be read")
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": str(log),
            },
        },
    ]
    assert extract_signals_grok(msgs)["git_commits"] == []


def test_background_task_output_file_must_be_regular(tmp_path, monkeypatch):
    """Non-regular terminal paths must not block while being read."""
    sessions_dir = tmp_path / "sessions"
    terminal_dir = sessions_dir / "encoded-cwd" / "session-id" / "terminal"
    terminal_dir.mkdir(parents=True)
    fifo = terminal_dir / "task.log"
    os.mkfifo(fifo)
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", sessions_dir)
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": str(fifo),
            },
        },
        {"type": "end", "sessionId": "session-id"},
    ]

    assert extract_signals_grok(msgs)["git_commits"] == []


def test_background_task_output_file_must_be_a_terminal_log(tmp_path, monkeypatch):
    """Files elsewhere in the Grok tree are metadata, not command output."""
    sessions_dir = tmp_path / "sessions"
    log = sessions_dir / "encoded-cwd" / "session-id" / "events.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("[master bad1234] fix: should not be read")
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", sessions_dir)
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": str(log),
            },
        },
    ]
    assert extract_signals_grok(msgs)["git_commits"] == []

    disguised_metadata = log.parent / "terminal" / "events.jsonl"
    disguised_metadata.parent.mkdir()
    disguised_metadata.write_text("[master bad1234] fix: should not be read")
    msgs[1]["rawOutput"]["output_file"] = str(disguised_metadata)
    assert extract_signals_grok(msgs)["git_commits"] == []


def test_background_task_output_file_must_match_current_session(tmp_path, monkeypatch):
    """A trajectory cannot claim another Grok session's terminal output."""
    sessions_dir = tmp_path / "sessions"
    terminal_dir = sessions_dir / "encoded-cwd" / "other-session" / "terminal"
    terminal_dir.mkdir(parents=True)
    log = terminal_dir / "task.log"
    log.write_text("[master bad1234] fix: belongs to another session")
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", sessions_dir)
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": str(log),
            },
        },
        {"type": "end", "sessionId": "current-session"},
    ]

    assert extract_signals_grok(msgs)["git_commits"] == []


def test_background_task_output_file_requires_session_identity(tmp_path, monkeypatch):
    """Fallback is fail-closed when an incomplete trajectory lacks sessionId."""
    sessions_dir = tmp_path / "sessions"
    terminal_dir = sessions_dir / "encoded-cwd" / "session-id" / "terminal"
    terminal_dir.mkdir(parents=True)
    log = terminal_dir / "task.log"
    log.write_text("[master bad1234] fix: unbound output")
    monkeypatch.setattr("gptme_sessions.signals._GROK_TERMINAL_OUTPUT_ROOT", sessions_dir)
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": "git commit -m 'fix: x'"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "BackgroundTaskStarted",
                "task_id": "t1",
                "output_file": str(log),
            },
        },
    ]

    assert extract_signals_grok(msgs)["git_commits"] == []


def test_task_output_list_result_and_exit_code_error():
    msgs = [
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "get_command_or_subagent_output",
            "rawInput": {"task_ids": ["a", "b"]},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {
                "type": "TaskOutput",
                "Result": [
                    {
                        "task_id": "a",
                        "command": "git-safe-commit x -m 'm'",
                        "exit_code": 0,
                        "output": "[master 1234abc] m",
                    },
                    {"task_id": "b", "command": "pytest", "exit_code": 1, "output": "fail"},
                ],
            },
        },
    ]
    signals = extract_signals_grok(msgs)
    assert signals["git_commits"] == ["m (1234abc)"]
    assert signals["error_count"] == 1


def test_task_output_top_level_and_result_exit_codes_count_once():
    """The polling call and its task result describe one task failure."""
    msgs = [
        {
            "type": "tool_call_update",
            "toolCallId": "poll-1",
            "status": "completed",
            "rawOutput": {
                "type": "TaskOutput",
                "exit_code": 1,
                "Result": {
                    "task_id": "failed-task",
                    "command": "pytest",
                    "exit_code": 1,
                    "output": "fail",
                },
            },
        },
    ]

    assert extract_signals_grok(msgs)["error_count"] == 1


def test_task_output_without_result_counts_top_level_failure():
    """A failed polling envelope can lack an individual task result."""
    msgs = [
        {
            "type": "tool_call_update",
            "toolCallId": "poll-1",
            "status": "completed",
            "rawOutput": {"type": "TaskOutput", "exit_code": 1},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "poll-2",
            "status": "completed",
            "rawOutput": {"type": "TaskOutput", "exit_code": 1, "Result": []},
        },
    ]

    assert extract_signals_grok(msgs)["error_count"] == 2


def test_repeated_task_output_counts_failed_task_once():
    """Polling the same completed task must not inflate its failure count."""
    failed_result = {
        "type": "TaskOutput",
        "Result": {
            "task_id": "failed-task",
            "command": "pytest",
            "exit_code": 1,
            "output": "fail",
        },
    }
    msgs = [
        {
            "type": "tool_call_update",
            "toolCallId": "poll-1",
            "status": "completed",
            "rawOutput": failed_result,
        },
        {
            "type": "tool_call_update",
            "toolCallId": "poll-2",
            "status": "completed",
            "rawOutput": failed_result,
        },
    ]

    assert extract_signals_grok(msgs)["error_count"] == 1


def test_task_outputs_without_ids_remain_distinct_failures():
    """Only stable task IDs can safely identify duplicate task output."""
    failed_result = {
        "type": "TaskOutput",
        "Result": {"command": "pytest", "exit_code": 1, "output": "fail"},
    }
    msgs = [
        {
            "type": "tool_call_update",
            "toolCallId": "poll-1",
            "status": "completed",
            "rawOutput": failed_result,
        },
        {
            "type": "tool_call_update",
            "toolCallId": "poll-2",
            "status": "completed",
            "rawOutput": failed_result,
        },
    ]

    assert extract_signals_grok(msgs)["error_count"] == 2


def test_extract_usage_grok_takes_reported_cost_from_end_record():
    # Shape of a real grok-build session: a large cache-read share, which the
    # token-price estimate bills at the full input rate (26.56 instead of 2.66).
    end = _end_record(input_tokens=366491, output_tokens=70641, model="grok-4.6-build")
    end["usage"]["cache_read_input_tokens"] = 12701312
    end["total_cost_usd"] = 2.6632778
    usage = extract_usage_grok([_available_commands(), end])
    assert usage["cost"] == 2.6632778
    assert usage["cache_read_tokens"] == 12701312


@pytest.mark.parametrize("bad", [None, True, -1.0, float("nan"), "2.66"])
def test_extract_usage_grok_ignores_invalid_reported_cost(bad):
    end = _end_record()
    if bad is not None:
        end["total_cost_usd"] = bad
    usage = extract_usage_grok([_available_commands(), end])
    assert "cost" not in usage


def _shell(command: str, output: str, *, exit_code: int | None = 0) -> list[dict]:
    raw_output: dict = {"output_for_prompt": output}
    if exit_code is not None:
        raw_output["exit_code"] = exit_code
    return [
        _tool_call("run_terminal_command", {"command": command}, "tc1"),
        _tool_call_update("tc1", raw_output=raw_output),
    ]


def test_commit_detail_uses_the_shape_shared_by_other_extractors():
    """Judges read kind=commit/session_committed; a Grok-only shape is invisible to them."""
    sigs = extract_signals_grok(
        _shell(
            "git commit -m 'fix(web): keep visit'",
            "[fix/495-visit 909c7f00] fix(web): keep visit\n 2 files changed\n",
        )
    )
    value = "fix(web): keep visit (909c7f00)"
    assert sigs["git_commits"] == [value]
    assert sigs["deliverables"] == [value]
    (detail,) = sigs["deliverable_details"]
    assert (detail["value"], detail["kind"], detail["provenance_class"]) == (
        value,
        "commit",
        "session_committed",
    )


PR_URL = "https://github.com/ActivityWatch/aw-android/pull/496"


def test_created_pr_recorded():
    sigs = extract_signals_grok(
        _shell("gh pr create --title x --body-file b.md", f"Creating pull request\n{PR_URL}\n")
    )
    assert sigs["prs_submitted"] == ["PR #496"]
    assert sigs["deliverables"] == [PR_URL]
    (detail,) = sigs["deliverable_details"]
    assert (detail["kind"], detail["provenance_class"]) == ("pull_request", "session_committed")


@pytest.mark.parametrize(
    ("command", "output", "exit_code"),
    [
        ("gh pr create --title x", f"{PR_URL}\n", 1),
        ("gh pr create --title x", f"{PR_URL}\n", None),
        ("gh pr view 496 --json url -q .url", f"{PR_URL}\n", 0),
        ("rg 'gh pr create' scripts/ ; gh pr list --json url -q '.[].url'", f"{PR_URL}\n", 0),
        ("gh pr create --title x", f"a pull request for x already exists:\n{PR_URL}\n", 0),
    ],
    ids=["failed", "unknown-exit", "not-a-create", "quoted-mention", "already-exists"],
)
def test_unproven_pr_not_recorded(command, output, exit_code):
    sigs = extract_signals_grok(_shell(command, output, exit_code=exit_code))
    assert sigs["prs_submitted"] == []
    assert sigs["deliverables"] == []

"""agy, Codex, Copilot and Grok sessions must count GitHub writes like Claude Code ones do.

Their extractors left ``gh_interactions`` out, so a session whose only output was
a comment, review or closed issue got the floor grade and read as a noop.
"""

import json
from pathlib import Path

import pytest

from gptme_sessions.signals import extract_from_path

WRITE = "gh pr comment 7 --repo o/r --body-file /tmp/note.md"
QUOTED = "grep -rn 'gh pr comment' docs"
READ = "gh api repos/o/r/issues/7/comments"


def _agy(command: str) -> list[dict]:
    step = {
        "conversation_id": "c1",
        "step_index": 1,
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {
            "name": "run_command",
            "parameters": {"CommandLine": command},
            "output": "Command exited with code 0.\n\nCommand output:\nok\r\n",
        },
    }
    update = {"type": "stream_event", "event": {"event": "step_update", "step_update": step}}
    # The runner can repeat a terminal update; it must count once.
    meta = {"type": "session_meta", "harness": "agy", "session_id": "s1", "model": "m"}
    return [meta, update, update]


def _codex(payload: dict) -> list[dict]:
    return [
        {"type": "session_meta", "payload": {"id": "s1", "originator": "codex_exec"}},
        {"type": "turn_context", "payload": {"model": "m"}},
        {"type": "response_item", "payload": {"call_id": "c1", **payload}},
    ]


def _codex_function(command: str) -> list[dict]:
    arguments = json.dumps({"cmd": command})
    return _codex({"type": "function_call", "name": "exec_command", "arguments": arguments})


def _codex_exec(command: str) -> list[dict]:
    source = f"text(await tools.exec_command({{cmd: {json.dumps(command)}}}));"
    return _codex({"type": "custom_tool_call", "name": "exec", "input": source})


def _codex_write_stdin(command: str) -> list[dict]:
    """A command typed into a shell Codex already started with exec_command."""
    arguments = json.dumps({"session_id": 1, "chars": command + "\n"})
    return _codex({"type": "function_call", "name": "write_stdin", "arguments": arguments})


def _grok(command: str) -> list[dict]:
    return [
        {"type": "available_commands", "sessionId": "s1", "commands": []},
        {
            "type": "tool_call",
            "toolCallId": "c1",
            "toolName": "run_terminal_command",
            "rawInput": {"command": command},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "c1",
            "status": "completed",
            "rawOutput": {"exit_code": 0, "output_for_prompt": "ok"},
        },
    ]


def _copilot(command: str) -> list[dict]:
    request = {"toolCallId": "c1", "name": "bash", "arguments": {"command": command}}
    return [
        {"type": "session.start", "data": {"producer": "copilot-agent"}},
        {"type": "assistant.message", "data": {"toolRequests": [request]}},
    ]


@pytest.mark.parametrize(
    ("build", "fmt"),
    [
        (_agy, "agy"),
        (_codex_function, "codex"),
        (_codex_exec, "codex"),
        (_codex_write_stdin, "codex"),
        (_copilot, "copilot"),
        (_grok, "grok"),
    ],
)
@pytest.mark.parametrize(("command", "writes"), [(WRITE, 1), (QUOTED, 0), (READ, 0)])
def test_only_an_executed_github_write_counts(
    tmp_path: Path, build, fmt: str, command: str, writes: int
) -> None:
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in build(command)))
    signals = extract_from_path(path)
    assert signals["format"] == fmt
    assert signals["gh_interactions"] == writes
    assert signals["productive"] is bool(writes)

"""A forked Codex sub-agent starts with its parent's rows; that work stays the parent's."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from gptme_session_records.signals import extract_signals_codex
from gptme_sessions.github_refs import extract_transcript_refs
from gptme_sessions.session_index import build_index
from gptme_sessions.transcript import read_transcript

PARENT = "01a2cb87-158b-7713-a763-48ed93a34ff5"
CHILD = "01a2cb94-8e20-7933-a3ee-f705d9f60c93"


def call(call_id: str, command: str, output: str) -> list[dict]:
    arguments = json.dumps({"cmd": command, "workdir": "/w"})
    return [
        {
            "type": "function_call",
            "name": "exec_command",
            "call_id": call_id,
            "arguments": arguments,
        },
        {
            "type": "function_call_output",
            "call_id": call_id,
            "output": f"Process exited with code 0\nOutput:\n{output}",
        },
    ]


PARENT_WORK = [
    *call("c1", "git commit -m 'fix: parent work'", "[fix-it 1234567] fix: parent work"),
    *call("c2", "gh issue comment 5 --repo o/r --body hi", "https://github.com/o/r/issues/5"),
]
CHILD_WORK = [
    *call("c3", "git commit -m 'test: child work'", "[fix-it 89abcde] test: child work"),
    *call("c4", "gh issue comment 6 --repo o/r --body hi", "https://github.com/o/r/issues/6"),
]


def rollout(meta: dict, work: list[dict]) -> list[dict]:
    rows = [("session_meta", meta), *(("response_item", item) for item in work)]
    return [
        {"timestamp": "2026-12-31T10:10:40.330Z", "ordinal": i, "type": kind, "payload": payload}
        for i, (kind, payload) in enumerate(rows)
    ]


def fork(**meta: object) -> list[dict]:
    return rollout(
        {
            "id": CHILD,
            "forked_from_id": PARENT,
            "source": {"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}},
            **meta,
        },
        PARENT_WORK + CHILD_WORK,
    )


BOUNDARY = len(PARENT_WORK) + 1


def write(folder: Path, session: str, rows: list[dict]) -> Path:
    path = folder / f"rollout-2026-12-31T10-10-40-{session}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_signals_count_only_the_forks_own_work() -> None:
    signals = extract_signals_codex(fork(subagent_history_start_ordinal=BOUNDARY))
    assert signals["tool_calls"] == {"exec_command": 2}
    assert [c for c in signals["git_commits"] if "parent" in c] == []
    assert len(signals["git_commits"]) == 1


def test_transcript_keeps_and_marks_the_copied_turns(tmp_path: Path) -> None:
    path = write(tmp_path, CHILD, fork(subagent_history_start_ordinal=BOUNDARY))
    transcript = read_transcript(path)
    assert [turn.inherited for turn in transcript.turns] == [True] * 4 + [False] * 4
    assert "inherited" not in transcript.turns[-1].to_dict()
    assert [r.number for r in extract_transcript_refs(transcript)] == [6]


def test_rows_without_an_ordinal_are_counted_by_position(tmp_path: Path) -> None:
    rows = fork()
    # A message and its mirror are two rows but one turn.
    text = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}
    mirror = {"type": "event_msg", "payload": {"type": "user_message", "message": "go"}}
    rows[1:1] = [{"type": "response_item", "payload": text}, mirror]
    rows[0]["payload"]["subagent_history_start_ordinal"] = BOUNDARY + 2
    for row in rows:
        row.pop("ordinal", None)
        row["timestamp"] = "2026-12-31T10:10:40.330Z"
    assert extract_signals_codex(rows)["tool_calls"] == {"exec_command": 2}
    transcript = read_transcript(write(tmp_path, CHILD, rows))
    assert [turn.inherited for turn in transcript.turns] == [True] * 5 + [False] * 4
    assert [r.number for r in extract_transcript_refs(transcript)] == [6]


@pytest.mark.parametrize("hidden", [True, False])
def test_usage_after_the_line_does_not_reach_a_copied_reply(tmp_path: Path, hidden: bool) -> None:
    """A reply, or hidden reasoning, normally gets its usage at the next token count."""
    reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "x"}
    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    count = {
        "type": "token_count",
        "info": {"last_token_usage": usage, "total_token_usage": usage},
    }
    call_1, result_1, call_2, result_2 = PARENT_WORK
    copied = [call_1, call_2, result_1, *([reasoning] if hidden else []), result_2]
    rows = rollout(
        {
            "id": CHILD,
            "forked_from_id": PARENT,
            "source": {"subagent": "other"},
            "subagent_history_start_ordinal": len(copied) + 1,
        },
        [*copied, count, *CHILD_WORK],
    )
    rows[len(copied) + 1]["type"] = "event_msg"
    transcript = read_transcript(write(tmp_path, CHILD, rows))
    assert [turn.inherited for turn in transcript.turns] == [True] * 4 + [False] * 4
    assert [m for m in transcript.messages if m.inherited and m.usage] == []


def test_rollout_without_a_boundary_is_all_its_own(tmp_path: Path) -> None:
    path = write(tmp_path, CHILD, fork())
    transcript = read_transcript(path)
    assert not any(turn.inherited for turn in transcript.turns)
    assert [r.number for r in extract_transcript_refs(transcript)] == [5, 6]


def test_fork_that_has_done_nothing_yet_has_no_refs(tmp_path: Path) -> None:
    rows = fork(subagent_history_start_ordinal=BOUNDARY)[:BOUNDARY]
    transcript = read_transcript(write(tmp_path, CHILD, rows))
    assert all(turn.inherited for turn in transcript.turns)
    assert extract_transcript_refs(transcript) == []


def test_index_credits_each_comment_to_one_session(tmp_path: Path) -> None:
    paths = [
        write(tmp_path, PARENT, rollout({"id": PARENT, "source": "exec"}, PARENT_WORK)),
        write(tmp_path, CHILD, fork(subagent_history_start_ordinal=BOUNDARY)),
    ]
    index = tmp_path / "index.db"
    build_index(index, paths=paths)
    with closing(sqlite3.connect(index)) as conn:
        rows = conn.execute(
            "SELECT s.session_id, r.number FROM session_refs r"
            " JOIN sessions s ON s.key = r.session_key ORDER BY r.number"
        ).fetchall()
    assert [(sid[-36:], number) for sid, number in rows] == [(PARENT, 5), (CHILD, 6)]

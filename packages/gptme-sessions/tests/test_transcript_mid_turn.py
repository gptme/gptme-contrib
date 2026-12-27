"""Messages that reach Claude Code while it is working are part of the transcript."""

import json
from pathlib import Path

import pytest

from gptme_sessions.transcript import read_transcript

NOTE = (
    "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"
)


def _user(content, second, **fields):
    return {
        "type": "user",
        "timestamp": f"2026-12-27T10:00:{second:02}Z",
        "message": {"role": "user", "content": content},
        **fields,
    }


def _assistant(block, second):
    return {
        "type": "assistant",
        "timestamp": f"2026-12-27T10:00:{second:02}Z",
        "message": {"id": f"m{second}", "role": "assistant", "content": [block]},
    }


def _queued(prompt, second, **fields):
    return {
        "type": "attachment",
        "timestamp": f"2026-12-27T10:00:{second:02}Z",
        "attachment": {"type": "queued_command", "prompt": prompt, **fields},
    }


def _read(tmp_path: Path, records: list[dict]):
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return read_transcript(path).messages


def test_job_result_and_typed_message_arriving_mid_turn(tmp_path: Path) -> None:
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    messages = _read(
        tmp_path,
        [
            _user("build it", 1, origin={"kind": "human"}),
            _assistant(call, 2),
            _user([result], 3),
            _queued(
                NOTE,
                4,
                commandMode="task-notification",
                origin={"kind": "task-notification", "producer": "session-task"},
            ),
            _queued("also run the tests", 5, commandMode="prompt", origin={"kind": "human"}),
            {"type": "attachment", "attachment": {"type": "hook_additional_context"}},
            _assistant({"type": "text", "text": "Both done."}, 6),
            # The same notification kind, this time starting a turn.
            _user(NOTE, 7, origin={"kind": "task-notification"}),
        ],
    )
    assert [(m.role, m.origin, m.mid_turn) for m in messages] == [
        ("user", "human", False),
        ("assistant", None, False),
        ("tool_result", None, False),
        ("system", "task-notification", True),
        ("user", "human", True),
        ("assistant", None, False),
        ("system", "task-notification", False),
    ]
    assert [m.content for m in messages[3:5]] == [NOTE, "also run the tests"]
    assert messages[3].timestamp == "2026-12-27T10:00:04+00:00"
    assert messages[4].to_dict()["mid_turn"] is True
    assert "mid_turn" not in messages[0].to_dict()


@pytest.mark.parametrize(
    ("prompt", "fields", "role", "origin"),
    [
        (NOTE, {}, "system", "task-notification"),
        ("Monitor event", {"commandMode": "task-notification"}, "system", "task-notification"),
        ("hello", {"isMeta": True, "origin": {"kind": "peer"}}, "system", "peer"),
        (NOTE, {"origin": {"kind": "human"}}, "user", "human"),
        ("reminder", {"isMeta": True}, "system", "injected"),
        ([{"type": "text", "text": "see image"}, {"type": "image"}], {}, "user", "human"),
    ],
)
def test_sender_of_a_mid_turn_message(tmp_path: Path, prompt, fields, role, origin) -> None:
    messages = _read(tmp_path, [_user("go", 1), _queued(prompt, 2, **fields)])
    assert [(m.role, m.origin, m.mid_turn) for m in messages[1:]] == [(role, origin, True)]


@pytest.mark.parametrize("prompt", [None, "", "  ", [], [{"type": "image"}], 3])
def test_mid_turn_record_without_text_is_skipped(tmp_path: Path, prompt) -> None:
    assert len(_read(tmp_path, [_user("go", 1), _queued(prompt, 2)])) == 1


def test_replayed_mid_turn_record_appears_once(tmp_path: Path) -> None:
    # A resumed session's file repeats earlier rows under the same uuid.
    queued = {**_queued(NOTE, 2), "uuid": "u2"}
    messages = _read(tmp_path, [_user("go", 1, uuid="u1"), queued, queued])
    assert [m.mid_turn for m in messages] == [False, True]

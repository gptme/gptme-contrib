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


SESSION = "0195d898-a0a2-4477-902b-919b32d754d6"
OTHER = "0195d898-0000-4000-8000-000000000000"


def _recorded(uuid: str, session: str, second: int) -> dict:
    """A queued_command row as Claude Code writes it (fields from a real transcript)."""
    prompt = "<task-notification>\n<task-id>bvjv4nome</task-id>\n</task-notification>"
    stamp = f"2026-12-26T10:06:{second:02}.139Z"
    return {
        "parentUuid": "699efb1f-138b-4998-9bd6-3cc916b05855",
        "isSidechain": False,
        "attachment": {
            "type": "queued_command",
            "prompt": prompt,
            "source_uuid": "7928c05a-8b72-46ff-a879-696415a42a46",
            "delivery_id": "854d2dd7-9eb4-4b80-9239-4bed6188213f",
            "commandMode": "task-notification",
            "origin": {"kind": "task-notification", "producer": "session-task"},
            "rowSource": "recorded",
            "timestamp": stamp,
        },
        "type": "attachment",
        "uuid": uuid,
        "timestamp": stamp,
        "rendered": [{"content": f"<system-reminder>{prompt}</system-reminder>"}],
        "renderedRole": "system",
        "sessionId": session,
    }


def _resumed_file() -> list[dict]:
    mine = _recorded("a1", SESSION, 5)
    return [
        _user("go", 1, uuid="u1", sessionId=SESSION),
        _recorded("a0", OTHER, 2),  # another session's row, copied in by a resume
        mine,
        mine,  # replayed
    ]


def test_real_row_shape_in_a_resumed_file_is_read_once_per_owner(tmp_path: Path) -> None:
    path = tmp_path / f"{SESSION}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in _resumed_file()))
    mine = read_transcript(path, owner=SESSION).messages
    assert [(m.role, m.origin, m.mid_turn) for m in mine] == [
        ("user", "human", False),
        ("system", "task-notification", True),
    ]
    assert mine[1].timestamp == "2026-12-26T10:06:05.139000+00:00"


def test_indexed_citations_count_mid_turn_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gptme_sessions import session_index

    claude = tmp_path / "claude"
    path = claude / "projects" / "-repo" / f"{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    rows = [{**r, "cwd": "/home/me/repo"} for r in _resumed_file() if r.get("sessionId") != OTHER]
    rows[0]["message"]["content"] = "go " * 3000  # short files are not indexed
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    for name in ("CODEX_HOME", "GPTME_LOGS_DIR", "COPILOT_STATE_DIR", "AGY_BRAIN_DIR"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(claude))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(tmp_path / "index" / "index.db"))
    assert session_index.build_index().indexed == 1
    _, found, _ = session_index.run_sql("SELECT seq, role FROM turns ORDER BY seq")
    assert found == [(0, "user"), (1, "system")], found

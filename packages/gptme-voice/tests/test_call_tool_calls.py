"""Call records carry turn timestamps and realtime tool calls (gptme-contrib#3221)."""

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from gptme_voice.realtime.server import (
    RecentCallRecord,
    TranscriptTurn,
    VoiceServer,
    _append_transcript_turn,
)
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


def test_tool_calls_record_name_arguments_status_and_result() -> None:
    vision = AsyncMock()
    vision.look.return_value = {"status": "ok", "description": "a room"}
    bridge = GptmeToolBridge(workspace="/fake/workspace", vision_bridge=vision)

    asyncio.run(bridge.handle_function_call("look", {"prompt": "Who?"}))
    asyncio.run(bridge.handle_function_call("look", {"prompt": "x" * 5000}))
    bridge.vision_bridge = None
    asyncio.run(bridge.handle_function_call("look", {}))

    calls = bridge.get_tool_calls()
    assert [c["name"] for c in calls] == ["look", "look", "look"]
    assert [c["status"] for c in calls] == ["ok", "ok", "error"]
    assert json.loads(str(calls[0]["arguments"])) == {"prompt": "Who?"}
    assert "a room" in str(calls[0]["result"])
    assert all(isinstance(c["duration_s"], float) for c in calls)
    assert all(str(c["at"]).endswith("+00:00") for c in calls)
    # bounded: a huge argument cannot bloat the record
    assert len(str(calls[1]["arguments"])) <= 2048
    # a copy: the caller cannot mutate the bridge's list
    calls[0]["name"] = "mutated"
    assert bridge.get_tool_calls()[0]["name"] == "look"


def test_tool_call_that_raises_is_recorded_as_error() -> None:
    vision = AsyncMock()
    vision.look.side_effect = RuntimeError("boom")
    bridge = GptmeToolBridge(workspace="/fake/workspace", vision_bridge=vision)
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.handle_function_call("look", {"prompt": "x"}))
    (call,) = bridge.get_tool_calls()
    assert call["status"] == "error"
    assert "duration_s" in call


def test_transcript_turns_get_a_start_time_kept_across_continuations() -> None:
    transcript: list[TranscriptTurn] = []
    _append_transcript_turn(transcript, "user", "Hello", item_id="a")
    first_at = transcript[0].at
    assert first_at is not None
    _append_transcript_turn(transcript, "user", "Hello there", item_id="a")
    assert transcript[0].text == "Hello there"
    assert transcript[0].at == first_at


def test_record_round_trips_tool_calls_and_turn_times_through_recent() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        caller = "+46700000012"
        tool_call = {
            "at": "2026-12-14T19:00:01.000+00:00",
            "name": "subagent",
            "arguments": '{"task": "check"}',
            "status": "ok",
            "duration_s": 0.01,
            "task_id": "task-1",
        }
        record = RecentCallRecord(
            caller_id=caller,
            source="twilio",
            ended_at=1_000.0,
            transcript=[
                TranscriptTurn(
                    role="user", text="Check it", at="2026-12-14T19:00:00.000+00:00"
                ),
                TranscriptTurn(role="assistant", text="Legacy turn"),
            ],
            metadata={},
            tool_calls=[tool_call],
        )
        path = server._save_recent_call(record)
        payload = json.loads(path.read_text())
        assert payload["tool_calls"] == [tool_call]
        # an untimed turn stays in the old shape
        assert "at" not in payload["transcript"][1]
        loaded = server._load_recent_call(caller)
        assert loaded is not None
        assert loaded.tool_calls == [tool_call]
        assert loaded.transcript[0].at == "2026-12-14T19:00:00.000+00:00"
        assert loaded.transcript[1].at is None


def test_record_without_tool_calls_keeps_the_old_payload_shape() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        record = RecentCallRecord(
            caller_id="+46700000013",
            source="twilio",
            ended_at=1_000.0,
            transcript=[TranscriptTurn(role="user", text="hi")],
            metadata={},
        )
        payload = json.loads(server._save_recent_call(record).read_text())
        assert "tool_calls" not in payload
        assert payload["transcript"] == [
            {"role": "user", "text": "hi", "item_id": None}
        ]

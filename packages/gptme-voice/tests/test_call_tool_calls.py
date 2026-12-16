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
from gptme_voice.realtime.tool_bridge import GptmeToolBridge, ToolResult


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


@pytest.mark.parametrize(
    "mode,expected_mode,conversation_bound",
    [
        (None, "fast", False),
        ("fast", "fast", False),
        ("smart", "smart", False),
        ("invalid", "fast", False),
        # A conversation-bound runner executes the subagent on the
        # conversation's own model, so neither configured model applies.
        (None, "fast", True),
        ("smart", "smart", True),
    ],
)
def test_subagent_dispatch_archives_resolved_mode_and_model(
    monkeypatch, tmp_path, mode, expected_mode, conversation_bound
) -> None:
    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_MODEL_FAST", "test/fast-model")
    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_MODEL_SMART", "test/smart-model")
    expected_model = (
        "conversation" if conversation_bound else f"test/{expected_mode}-model"
    )
    bridge = GptmeToolBridge(
        workspace="/fake/workspace",
        lookup_runner=AsyncMock() if conversation_bound else None,
    )
    if not conversation_bound:
        # Keep the real dispatch path; stub only the subprocess execution.
        bridge._execute = AsyncMock(return_value=ToolResult(success=True, output="ok"))

    async def exercise():
        arguments = {"task": "check one thing"}
        if mode is not None:
            arguments["mode"] = mode
        # Run the real dispatch/normalization, not a fabricated dispatch receipt.
        receipt = await bridge.handle_function_call("subagent", arguments)
        try:
            (call,) = bridge.get_tool_calls()
            assert call["task_id"] == receipt["task_id"]
            assert call["mode"] == expected_mode
            assert call["model"] == expected_model
            assert "mode" not in receipt and "model" not in receipt
            server = VoiceServer()
            server.state_dir = tmp_path
            record = RecentCallRecord(
                caller_id="test",
                source="local",
                ended_at=1000,
                transcript=[],
                metadata={},
                tool_calls=[call],
            )
            server._save_recent_call(record)
            loaded = server._load_recent_call("test")
            assert loaded is not None
            assert loaded.tool_calls == [call]
        finally:
            await bridge.handle_function_call(
                "subagent_cancel", {"task_id": receipt["task_id"]}
            )

    asyncio.run(exercise())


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


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("hangup", {}),
        ("handoff_to_agent", {"to_agent": "alice"}),
        ("subagent_cancel", {"task_id": "missing"}),
    ],
)
def test_dispatch_failure_status_is_not_archived_as_ok(name, arguments) -> None:
    bridge = GptmeToolBridge(workspace="/fake/workspace")
    result = asyncio.run(bridge.handle_function_call(name, arguments))
    assert result["status"] in {"not_supported", "not_found"}
    assert bridge.get_tool_calls()[0]["status"] == "error"


def test_real_handoff_callback_error_is_archived_as_error() -> None:
    server = VoiceServer()
    server._handoff_writer = object()
    bridge = GptmeToolBridge(workspace="/fake/workspace")
    bridge.on_handoff = server._make_handoff_callback([None], [])
    result = asyncio.run(
        bridge.handle_function_call("handoff_to_agent", {"to_agent": "alice"})
    )
    assert result["status"] == "error"
    assert bridge.get_tool_calls()[0]["status"] == "error"


def test_workspace_search_archive_omits_private_arguments_and_excerpts(
    tmp_path,
) -> None:
    rag = AsyncMock()
    rag.enabled = True
    rag.search.return_value = {"status": "ok", "results": [{"text": "PRIVATE_EXCERPT"}]}
    bridge = GptmeToolBridge(workspace="/fake/workspace", rag=rag)
    result = asyncio.run(
        bridge.handle_function_call(
            "workspace_search",
            {
                "query": "PRIVATE_QUERY",
                "include_paths": ["PRIVATE_PATH"],
                "exclude_paths": ["PRIVATE_EXCLUDE"],
                "n_results": 5,
            },
        )
    )
    assert "PRIVATE_EXCERPT" in str(result)
    server = VoiceServer()
    server.state_dir = tmp_path
    record = RecentCallRecord(
        caller_id="test",
        source="local",
        ended_at=1000,
        transcript=[],
        metadata={},
        tool_calls=bridge.get_tool_calls(),
    )
    for path in (server._save_recent_call(record), server._save_call_record(record)):
        text = path.read_text()
        assert "PRIVATE_" not in text
        assert json.loads(text)["tool_calls"][0]["status"] == "ok"


def test_large_tool_arguments_and_result_remain_parseable_json() -> None:
    vision = AsyncMock()
    vision.look.return_value = {"status": "ok", "description": '"\\\n雪' * 2000}
    bridge = GptmeToolBridge(workspace="/fake/workspace", vision_bridge=vision)
    asyncio.run(bridge.handle_function_call("look", {"prompt": '"\\\n雪' * 2000}))
    (call,) = bridge.get_tool_calls()
    for key, limit in (("arguments", 2048), ("result", 512)):
        assert len(call[key]) <= limit
        assert json.loads(call[key])["truncated"] is True


@pytest.mark.parametrize(
    "assistant_event",
    ["response.audio_transcript.done", "response.output_audio_transcript.done"],
)
def test_delayed_transcripts_use_provider_turn_start_times(
    monkeypatch, assistant_event
) -> None:
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    async def exercise():
        transcript = []
        ai, user, _ = VoiceServer()._make_transcript_callbacks(
            transcript=transcript, websocket=AsyncMock(), source="local", call_sid=None
        )
        client = OpenAIRealtimeClient(
            api_key="test-key", on_ai_transcript=ai, on_user_transcript=user
        )
        monkeypatch.setattr(
            "gptme_voice.realtime.call_record.utc_now_iso",
            lambda: "2026-12-14T19:00:00+00:00",
        )
        await client._handle_event(
            {"type": "input_audio_buffer.speech_started", "item_id": "user-1"}
        )
        monkeypatch.setattr(
            "gptme_voice.realtime.call_record.utc_now_iso",
            lambda: "2026-12-14T19:00:01+00:00",
        )
        await client._handle_event(
            {"type": "response.created", "response": {"id": "response-1"}}
        )
        bridge = GptmeToolBridge(workspace="/fake/workspace")
        await bridge.handle_function_call("subagent_status", {})
        monkeypatch.setattr(
            "gptme_voice.realtime.call_record.utc_now_iso",
            lambda: "2026-12-14T19:00:02+00:00",
        )
        await client._handle_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "user-1",
                "transcript": "Check it",
            }
        )
        await client._handle_event(
            {
                "type": assistant_event,
                "response_id": "response-1",
                "transcript": "Checking",
            }
        )
        assert transcript[0].at == "2026-12-14T19:00:00+00:00"
        assert transcript[1].at == "2026-12-14T19:00:01+00:00"
        await client._handle_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "user-1",
                "transcript": "Check it again",
            }
        )
        assert transcript[0].text == "Check it again"
        assert transcript[0].at == "2026-12-14T19:00:00+00:00"
        # A provider without start events falls back to arrival, not a stale turn.
        await client._handle_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "user-2",
                "transcript": "Another question",
            }
        )
        assert transcript[-1].at == "2026-12-14T19:00:02+00:00"

    asyncio.run(exercise())


def test_reconnect_does_not_reuse_prior_connection_turn_start(monkeypatch) -> None:
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    async def exercise():
        transcript = []
        _, user, _ = VoiceServer()._make_transcript_callbacks(
            transcript=transcript, websocket=AsyncMock(), source="local", call_sid=None
        )
        client = OpenAIRealtimeClient(api_key="test-key", on_user_transcript=user)
        monkeypatch.setattr(
            "gptme_voice.realtime.call_record.utc_now_iso", lambda: "old-session"
        )
        await client._handle_event(
            {"type": "input_audio_buffer.speech_started", "item_id": "reused"}
        )

        async def offline_connect(*args, **kwargs):
            raise OSError("offline test transport")

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", offline_connect
        )
        with pytest.raises(OSError, match="offline test transport"):
            await client.connect()
        monkeypatch.setattr(
            "gptme_voice.realtime.call_record.utc_now_iso", lambda: "new-session"
        )
        await client._handle_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "reused",
                "transcript": "A new connection",
            }
        )
        assert transcript[0].at == "new-session"

    asyncio.run(exercise())


def test_id_less_turn_starts_do_not_cross_contaminate(monkeypatch) -> None:
    """Two id-less provider turns must not share the ``("user", None)`` slot.

    Providers that omit ``item_id`` used to store every start under one key, so
    a delayed completion inherited the most recent unrelated start instead of
    falling back to its own arrival time.
    """
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    now = {"at": "2026-12-14T19:00:00+00:00"}
    monkeypatch.setattr(
        "gptme_voice.realtime.call_record.utc_now_iso", lambda: now["at"]
    )

    async def exercise():
        transcript = []
        _, user, _ = VoiceServer()._make_transcript_callbacks(
            transcript=transcript, websocket=AsyncMock(), source="local", call_sid=None
        )
        client = OpenAIRealtimeClient(api_key="test-key", on_user_transcript=user)
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        now["at"] = "2026-12-14T19:00:05+00:00"
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        now["at"] = "2026-12-14T19:00:09+00:00"
        await client._handle_event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "Late answer to the first speech",
            }
        )
        # A's completion falls back to its own arrival, not speech B's start.
        assert transcript[-1].at == "2026-12-14T19:00:09+00:00"

    asyncio.run(exercise())


def test_running_tool_call_is_archived_as_in_progress() -> None:
    """A call still running at snapshot time carries ``status: in_progress``.

    ``disconnect()`` waits only the cancel grace, so a slow tool (for example a
    ``subagent_cancel`` draining its process tree) is snapshotted before it
    returns. The record must not carry a status-less item.
    """
    bridge = GptmeToolBridge(workspace="/fake/workspace")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_dispatch(name: str, arguments: dict) -> dict:
        started.set()
        await release.wait()
        return {"status": "ok"}

    bridge._dispatch_function_call = slow_dispatch  # type: ignore[method-assign]

    async def exercise():
        task = asyncio.create_task(bridge.handle_function_call("look", {"prompt": "x"}))
        await started.wait()
        (running,) = bridge.get_tool_calls()
        assert running["status"] == "in_progress"
        assert "duration_s" not in running
        release.set()
        await task
        (done,) = bridge.get_tool_calls()
        assert done["status"] == "ok"

    asyncio.run(exercise())


@pytest.mark.parametrize("event_type", ["response.created", "response.done"])
@pytest.mark.parametrize("payload", [None, "resp-1", ["resp-1"]])
def test_non_dict_response_payload_does_not_crash_event_handling(
    event_type: str, payload: object
) -> None:
    """``_receive_loop`` awaits this inline; a raise would end the whole call."""
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    async def exercise():
        client = OpenAIRealtimeClient(api_key="test-key")
        await client._handle_event({"type": event_type, "response": payload})

    asyncio.run(exercise())


def test_subagent_status_archive_omits_subagent_output(tmp_path) -> None:
    """The model sees subagent answers; the call archive keeps only metadata."""
    bridge = GptmeToolBridge(workspace="/fake/workspace")
    bridge._recent_completions.append(
        {
            "task_id": "task-1",
            "task": "what is in the notes",
            "status": "ok",
            "returncode": 0,
            "elapsed_seconds": 1.0,
            "output": "PRIVATE_ANSWER",
        }
    )
    result = asyncio.run(bridge.handle_function_call("subagent_status", {}))
    assert "PRIVATE_ANSWER" in str(result)

    archived = json.loads(str(bridge.get_tool_calls()[0]["result"]))
    assert archived["recent_completions"] == [
        {
            "task_id": "task-1",
            "task": "what is in the notes",
            "status": "ok",
            "returncode": 0,
            "elapsed_seconds": 1.0,
        }
    ]
    server = VoiceServer()
    server.state_dir = tmp_path
    record = RecentCallRecord(
        caller_id="test",
        source="local",
        ended_at=1000,
        transcript=[],
        metadata={},
        tool_calls=bridge.get_tool_calls(),
    )
    for path in (server._save_recent_call(record), server._save_call_record(record)):
        assert "PRIVATE_" not in path.read_text()

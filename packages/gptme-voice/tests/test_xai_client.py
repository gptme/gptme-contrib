import asyncio
import base64
import json

import pytest
from gptme_voice.realtime.openai_client import SessionConfig
from gptme_voice.realtime.xai_client import XAIRealtimeClient


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def __aiter__(self) -> "_FakeWebSocket":
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def close(self) -> None:
        self.closed = True


def test_xai_client_uses_xai_defaults() -> None:
    client = XAIRealtimeClient(api_key="test-key", session_config=SessionConfig())

    assert client.session_config.voice == "rex"  # male voice for Bob persona
    assert client.session_config.model == "grok-voice-think-fast-1.0"
    assert client.session_config.vad_threshold == 0.55
    assert client.session_config.vad_silence_duration_ms == 500
    assert client.session_config.vad_prefix_padding_ms == 150
    assert (
        client._get_ws_url()
        == "wss://api.x.ai/v1/realtime?model=grok-voice-think-fast-1.0"
    )


def test_xai_client_respects_explicit_model() -> None:
    # Use a model that is NOT the xAI default to verify passthrough is genuine
    explicit_model = "grok-voice-think-1.0"
    cfg = SessionConfig(model=explicit_model)
    client = XAIRealtimeClient(api_key="test-key", session_config=cfg)

    assert client.session_config.model == explicit_model
    assert client._get_ws_url() == f"wss://api.x.ai/v1/realtime?model={explicit_model}"


def test_xai_client_treats_session_updated_as_ready_signal() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(
                api_key="test-key",
                session_config=SessionConfig(
                    instructions="You are Bob.",
                    initial_response_instructions="Say hello first.",
                ),
            )
            await client.connect()

            await client.send_audio(b"\x01\x02\x03")
            assert client._session_ready is not None
            assert not client._session_ready.is_set()

            await client._handle_event({"type": "session.updated"})

            assert client._session_ready.is_set()
            appends = [
                event
                for event in fake_ws.sent
                if event.get("type") == "input_audio_buffer.append"
            ]
            assert len(appends) == 1
            assert base64.b64decode(appends[0]["audio"]) == b"\x01\x02\x03"
            response_creates = [
                event
                for event in fake_ws.sent
                if event.get("type") == "response.create"
            ]
            assert response_creates == [
                {
                    "type": "response.create",
                    "response": {"instructions": "Say hello first."},
                }
            ]

            await client.disconnect()
            assert fake_ws.closed is True

    asyncio.run(_exercise())


def test_xai_client_ignores_openai_reasoning_config() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(
                api_key="test-key",
                session_config=SessionConfig(
                    instructions="You are Bob.",
                    reasoning_effort="low",
                ),
            )
            await client.connect()
            await asyncio.sleep(0)
            await client.disconnect()

        session_update = fake_ws.sent[0]
        assert "reasoning" not in session_update["session"]

    asyncio.run(_exercise())


def test_xai_session_update_keeps_legacy_flat_shape() -> None:
    """xAI is production on the flat (beta-style) shape — it must not change
    when the OpenAI client moves to the GA session shape."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(
                api_key="test-key",
                session_config=SessionConfig(
                    instructions="You are Bob.",
                    output_speed=1.1,
                    available_agents=[],
                ),
            )
            await client.connect()
            await client.disconnect()

        session = fake_ws.sent[0]["session"]
        assert {k: v for k, v in session.items() if k != "tools"} == {
            "modalities": ["text", "audio"],
            "instructions": "You are Bob.",
            "voice": "rex",
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.55,
                "silence_duration_ms": 500,
                "prefix_padding_ms": 150,
            },
            "output": {"speed": 1.1},
        }
        assert [t["name"] for t in session["tools"]] == [
            "subagent",
            "subagent_status",
            "subagent_cancel",
            "hangup",
        ]

    asyncio.run(_exercise())


def test_xai_g711_passthrough_keeps_legacy_format_strings() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(
                api_key="test-key",
                session_config=SessionConfig(g711_passthrough=True),
            )
            await client.connect()
            await client.disconnect()

        session = fake_ws.sent[0]["session"]
        assert session["input_audio_format"] == "g711_ulaw"
        assert session["output_audio_format"] == "g711_ulaw"
        assert "audio" not in session
        assert "type" not in session

    asyncio.run(_exercise())


def test_xai_still_treats_session_created_as_ready() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(api_key="test-key")
            await client.connect()
            await client._handle_event({"type": "session.created"})
            assert client._session_ready is not None
            assert client._session_ready.is_set()
            await client.disconnect()

    asyncio.run(_exercise())


def test_xai_error_keeps_historical_log_only_behaviour() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = XAIRealtimeClient(api_key="test-key")
            await client.connect()
            await client._handle_event(
                {"type": "error", "error": {"message": "x", "param": "session.foo"}}
            )
            assert client.session_error is None
            assert fake_ws.closed is False
            await client.disconnect()

    asyncio.run(_exercise())


@pytest.mark.parametrize("threshold", [0.65, 0.8, 0.85, 0.6])
def test_xai_client_preserves_explicit_vad_threshold(threshold: float) -> None:
    """Explicit non-default thresholds must survive construction and wire-up.

    The legacy Grok tuning used a ``>= 0.65`` blanket override that replaced
    every explicit threshold at or above that cutoff. Non-default profiles
    must pass through untouched.
    """
    client = XAIRealtimeClient(
        api_key="test-key",
        session_config=SessionConfig(vad_threshold=threshold),
    )

    assert client.session_config.vad_threshold == threshold
    params = client._build_session_params("You are Bob.", [])
    assert params["turn_detection"]["threshold"] == threshold


@pytest.mark.parametrize(
    ("field", "value", "wire_key"),
    [
        ("vad_silence_duration_ms", 800, "silence_duration_ms"),
        ("vad_prefix_padding_ms", 250, "prefix_padding_ms"),
    ],
)
def test_xai_client_preserves_explicit_vad_auxiliary(
    field: str, value: int, wire_key: str
) -> None:
    """Explicit silence/prefix survive independently of the threshold default.

    An explicit auxiliary value must not be clobbered just because the
    threshold still holds its shared default.
    """
    client = XAIRealtimeClient(
        api_key="test-key",
        session_config=SessionConfig(**{field: value}),
    )

    assert getattr(client.session_config, field) == value
    # The untouched threshold still falls back to the legacy Grok default.
    assert client.session_config.vad_threshold == 0.55
    params = client._build_session_params("You are Bob.", [])
    assert params["turn_detection"][wire_key] == value


def test_xai_client_preserves_full_explicit_vad_profile() -> None:
    """All three explicit VAD fields survive together and serialize unchanged."""
    client = XAIRealtimeClient(
        api_key="test-key",
        session_config=SessionConfig(
            vad_threshold=0.85,
            vad_silence_duration_ms=800,
            vad_prefix_padding_ms=250,
        ),
    )

    assert client.session_config.vad_threshold == 0.85
    assert client.session_config.vad_silence_duration_ms == 800
    assert client.session_config.vad_prefix_padding_ms == 250
    params = client._build_session_params("You are Bob.", [])
    assert params["turn_detection"] == {
        "type": "server_vad",
        "threshold": 0.85,
        "silence_duration_ms": 800,
        "prefix_padding_ms": 250,
    }


def test_xai_client_low_threshold_keeps_grok_prefix_default() -> None:
    """Field-wise default semantics: an explicit sub-cutoff threshold with an
    untouched prefix still picks up the Grok prefix default (150).

    The old ``>= 0.65`` blanket override applied Grok values to all three
    fields together; the field-wise repair applies each default independently.
    """
    client = XAIRealtimeClient(
        api_key="test-key",
        session_config=SessionConfig(vad_threshold=0.6),
    )

    params = client._build_session_params("You are Bob.", [])
    assert params["turn_detection"] == {
        "type": "server_vad",
        "threshold": 0.6,
        "silence_duration_ms": 500,
        "prefix_padding_ms": 150,
    }


def test_xai_speech_gate_uses_flat_shape() -> None:
    client = XAIRealtimeClient(
        api_key="test-key", session_config=SessionConfig(speech_gate=True)
    )
    params = client._build_session_params("You are Bob.", [])
    assert params["turn_detection"]["create_response"] is False
    gate = client._speech_gate_response_params("1")
    assert gate["modalities"] == ["text"]
    assert "output_modalities" not in gate
    assert gate["conversation"] == "none"


def test_xai_speech_gate_drops_gate_audio_and_deletes_its_item() -> None:
    """xAI speaks the gate answer into the conversation; none of it may reach
    the caller or the next reply's context."""

    async def _exercise() -> None:
        heard: list[bytes] = []
        said: list[str] = []
        client = XAIRealtimeClient(
            api_key="test-key",
            session_config=SessionConfig(speech_gate=True),
            on_audio=heard.append,
            on_ai_transcript=said.append,
        )
        ws = _FakeWebSocket()
        client._ws = ws  # type: ignore[assignment]
        await client._handle_event({"type": "input_audio_buffer.committed"})
        for _ in range(5):
            await asyncio.sleep(0)
        tag = ws.sent[0]["response"]["metadata"]["gptme_speech_gate"]
        gate = {"id": "r1", "metadata": {"gptme_speech_gate": tag}}
        await client._handle_event({"type": "response.created", "response": gate})
        await client._handle_event(
            {
                "type": "response.output_audio.delta",
                "response_id": "r1",
                "delta": base64.b64encode(b"\x01\x02").decode(),
            }
        )
        await client._handle_event(
            {
                "type": "response.output_audio_transcript.done",
                "response_id": "r1",
                "transcript": "SPEAK",
            }
        )
        await client._handle_event(
            {
                "type": "response.done",
                # xAI repeats the id at the top level (seen live 2026-12-17).
                "response_id": "r1",
                "response": {
                    **gate,
                    "status": "completed",
                    "output": [{"id": "item1", "content": [{"transcript": "SPEAK"}]}],
                },
            }
        )
        for _ in range(5):
            await asyncio.sleep(0)
        assert heard == [] and said == []
        assert [e["type"] for e in ws.sent[1:]] == [
            "conversation.item.delete",
            "response.create",
        ]
        assert ws.sent[1]["item_id"] == "item1"

    asyncio.run(_exercise())


def test_xai_gate_item_delete_is_bounded_when_the_send_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled item-delete send must not wedge the receive loop."""
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_CANCEL_WAIT_SECONDS", 0.05
    )

    class _StallingWebSocket(_FakeWebSocket):
        async def send(self, message: str) -> None:
            if json.loads(message)["type"] == "conversation.item.delete":
                await asyncio.sleep(30)
            await super().send(message)

    async def _exercise() -> None:
        client = XAIRealtimeClient(
            api_key="test-key", session_config=SessionConfig(speech_gate=True)
        )
        ws = _StallingWebSocket()
        client._ws = ws  # type: ignore[assignment]
        await client._handle_event({"type": "input_audio_buffer.committed"})
        for _ in range(5):
            await asyncio.sleep(0)
        tag = ws.sent[0]["response"]["metadata"]["gptme_speech_gate"]
        gate = {"id": "r1", "metadata": {"gptme_speech_gate": tag}}
        await client._handle_event({"type": "response.created", "response": gate})
        done = {
            "type": "response.done",
            "response": {
                **gate,
                "status": "completed",
                "output": [{"id": "item1", "content": [{"transcript": "SPEAK"}]}],
            },
        }
        # Returns within the bound instead of awaiting the 30s send.
        await asyncio.wait_for(client._handle_event(done), 2.0)

    asyncio.run(_exercise())


def test_xai_speech_gate_never_runs_tools_from_a_gate_response() -> None:
    """Seen live: xAI emitted hangup/subagent calls inside a gate response."""

    async def _exercise() -> None:
        calls: list[str] = []
        client = XAIRealtimeClient(
            api_key="test-key",
            session_config=SessionConfig(speech_gate=True),
            on_function_call=lambda name, args: calls.append(name),
        )
        assert client._speech_gate_response_params("1")["tool_choice"] == "none"
        client._speech_gate_response_ids.add("r1")
        ws = _QueuedWebSocket()
        client._ws = ws  # type: ignore[assignment]
        await ws.feed(
            {
                "type": "response.function_call_arguments.done",
                "response_id": "r1",
                "call_id": "c1",
                "name": "hangup",
                "arguments": "{}",
            }
        )
        await ws.close()
        await client._receive_loop()
        await asyncio.sleep(0)
        assert calls == [] and client._tool_tasks == set()

    asyncio.run(_exercise())


class _QueuedWebSocket(_FakeWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def feed(self, event: dict) -> None:
        await self._incoming.put(json.dumps(event))

    def __aiter__(self) -> "_QueuedWebSocket":
        return self

    async def __anext__(self) -> str:
        message = await self._incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def close(self) -> None:
        await self._incoming.put(None)

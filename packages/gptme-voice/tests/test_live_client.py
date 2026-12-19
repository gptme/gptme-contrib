import asyncio
import base64
import json

import pytest
from gptme_voice.realtime import live_client
from gptme_voice.realtime.live_client import GPTLiveClient
from gptme_voice.realtime.openai_client import SessionConfig


class _QueueWebSocket:
    """Fake socket: the test pushes provider events, the client's sends are kept."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.inbox: asyncio.Queue[str | None] = asyncio.Queue()

    def push(self, event: dict) -> None:
        self.inbox.put_nowait(json.dumps(event))

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def __aiter__(self) -> "_QueueWebSocket":
        return self

    async def __anext__(self) -> str:
        message = await self.inbox.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def close(self) -> None:
        self.inbox.put_nowait(None)

    def types(self) -> list[str]:
        return [event["type"] for event in self.sent]


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _connected(mp: pytest.MonkeyPatch, cfg: SessionConfig | None = None):
    ws = _QueueWebSocket()

    async def _fake_connect(*_args, **_kwargs):
        return ws

    mp.setattr(live_client.OpenAIRealtimeClient, "_build_tools", lambda self: [])
    mp.setattr("gptme_voice.realtime.openai_client.websockets.connect", _fake_connect)
    client = GPTLiveClient(api_key="test-key", session_config=cfg or SessionConfig())
    await client.connect()
    return client, ws


def test_session_start_replaces_session_update() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            assert ws.types() == ["session.start"]
            session = ws.sent[0]["session"]
            assert session["model"] == "gpt-live-1.2"
            assert session["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
            assert session["delegation"] == {
                "type": "responses",
                "responses": {"model": "gpt-5.4-mini"},
            }
            # Only documented fields: GPT-Live rejects unknown ones.
            assert set(session) == {"model", "instructions", "audio", "delegation"}
            await client.disconnect()

    asyncio.run(_run())


def test_twilio_ulaw_maps_to_pcmu_and_tools_go_to_the_delegate() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            tool = {"type": "function", "name": "get_time", "parameters": {}}
            mp.setattr(
                live_client.OpenAIRealtimeClient, "_build_tools", lambda self: [tool]
            )
            ws = _QueueWebSocket()

            async def _fake_connect(*_args, **_kwargs):
                return ws

            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            cfg = SessionConfig(
                input_format="g711_ulaw",
                output_format="g711_ulaw",
                input_sample_rate=8000,
                output_sample_rate=8000,
            )
            client = GPTLiveClient(api_key="k", session_config=cfg, delegate_model="m")
            await client.connect()
            session = ws.sent[0]["session"]
            assert session["audio"]["format"] == {"type": "audio/pcmu", "rate": 8000}
            assert session["delegation"]["responses"] == {"model": "m", "tools": [tool]}
            await client.disconnect()

    asyncio.run(_run())


def test_audio_waits_for_session_started_and_is_translated() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            received: list[bytes] = []
            client.on_audio = received.append
            await client.send_audio(b"\x01\x02")  # before ready: buffered
            assert ws.types() == ["session.start"]

            ws.push({"type": "session.started", "session": {"id": "live_1"}})
            ws.push(
                {
                    "type": "session.output_audio.delta",
                    "delta": base64.b64encode(b"out").decode(),
                }
            )
            await _settle()
            assert ws.sent[1] == {
                "type": "session.input_audio.append",
                "audio": base64.b64encode(b"\x01\x02").decode(),
            }
            assert received == [b"out"]
            await client.disconnect()

    asyncio.run(_run())


def test_tool_output_waits_for_delegate_completion_then_continues() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            calls: list[tuple[str, dict]] = []

            def _on_call(name: str, args: dict) -> dict:
                calls.append((name, args))
                return {"time": "10:42"}

            client.on_function_call = _on_call
            ws.push({"type": "session.started", "session": {}})
            ws.push({"type": "response.event", "event": {"type": "response.created"}})
            ws.push(
                {
                    "type": "response.event",
                    "delegation_id": "item_1",
                    "event": {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "get_time",
                            "arguments": '{"tz": "CET"}',
                        },
                    },
                }
            )
            await _settle()
            assert calls == [("get_time", {"tz": "CET"})]
            # Sent before the delegate run completes, the output is ignored.
            assert "response.item.create" not in ws.types()

            ws.push({"type": "response.event", "event": {"type": "response.completed"}})
            await _settle()
            assert ws.types()[-2:] == ["response.item.create", "response.create"]
            assert ws.sent[-2]["item"] == {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": json.dumps({"time": "10:42"}),
            }
            await client.disconnect()

    asyncio.run(_run())


def test_transcripts_are_segmented_by_turn() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            users: list[tuple[str, str]] = []
            ais: list[str] = []
            deltas: list[str] = []
            speech: list[bool] = []
            client.on_user_transcript = lambda text, item_id: users.append(
                (text, item_id)
            )
            client.on_ai_transcript = ais.append
            client.on_transcript = deltas.append
            client.on_speech_started = lambda: speech.append(True)
            ws.push({"type": "session.started", "session": {}})
            for delta in (" Hi", " there"):
                ws.push({"type": "session.input_transcript.delta", "delta": delta})
            for delta in (" Hello", "."):
                ws.push({"type": "session.output_transcript.delta", "delta": delta})
            ws.push({"type": "session.input_transcript.delta", "delta": " Bye"})
            await _settle()
            assert users == [("Hi there", "live_user_1")]
            assert ais == ["Hello."]
            assert deltas == [" Hello", "."]
            assert speech == [True, True]

            # No done events: the open turn is delivered at disconnect.
            await client.disconnect()
            assert users[-1] == ("Bye", "live_user_2")

    asyncio.run(_run())


def test_unsupported_events_dropped_and_injected_text_becomes_commentary() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            await _settle()
            await client._send_event("response.cancel", {})
            await client._send_event("input_audio_buffer.commit", {})
            await client.inject_message("build passed")
            assert ws.types() == ["session.start", "session.commentary.append"]
            assert ws.sent[-1]["content"] == "[Subagent result]: build passed"
            assert ws.sent[-1]["delegation_id"] is None

            await client._send_event(
                "response.create", {"response": {"instructions": "Greet the caller."}}
            )
            assert ws.sent[-1] == {
                "type": "session.instructions.append",
                "content": "Greet the caller.",
                "delegation_id": None,
            }
            await client.disconnect()

    asyncio.run(_run())


def test_server_refuses_gpt_live_with_gateway_billing(monkeypatch) -> None:
    from gptme_voice.realtime import server

    real_env = server._get_config_env
    monkeypatch.setattr(
        server,
        "_get_config_env",
        lambda name: "https://bill.example/usage"
        if name == "GPTME_VOICE_GATEWAY_USAGE_URL"
        else real_env(name),
    )
    with pytest.raises(ValueError, match="gpt-live"):
        server.VoiceServer(openai_api_key="k", provider="gpt-live")

"""The phone is answered once the greeting is ready, not before."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from gptme_voice.realtime import server as server_mod
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig
from gptme_voice.realtime.pickup import CallContext, PreparedGreeting

from .test_server import _DummyToolBridge, _DummyTwilioWebSocket
from .voice_fakes import _FakeRealtimeClient

PHONE = "+15551212"
PLAN = {
    "plan_id": "standup-1",
    "purpose": "Daily standup",
    "context": {"text": "PRIVATE BRIEF"},
}


class _Client(_FakeRealtimeClient):
    """Speaks *delay* seconds after connecting; never, when it is None."""

    NEEDS_INPUT_TO_SPEAK = False

    def __init__(self, config=None, delay=0.0, error=None) -> None:
        super().__init__()
        self.session_config = config or SessionConfig()
        self.delay = delay
        self.error = error

    async def wait_until_ready(self) -> None:
        if self.error:
            raise RuntimeError(self.error)

    async def connect(self) -> None:
        self.spoken = asyncio.create_task(self._speak())

    async def _speak(self) -> None:
        if self.delay is None:
            return
        await asyncio.sleep(self.delay)
        self.on_response_start()
        self.on_audio(b"\x01\x02" * 240)

    async def disconnect(self, **kwargs) -> None:
        self.disconnect_kwargs = kwargs


def _prepare(client, **kwargs) -> PreparedGreeting:
    return PreparedGreeting(
        client, **{"greets": True, "context": CallContext()} | kwargs
    )


def test_held_events_play_in_order_with_ones_arriving_during_playback() -> None:
    async def exercise() -> None:
        client = _Client()
        prepared = _prepare(client)
        client.on_response_start()
        client.on_audio(b"1")
        client.on_audio(b"2")
        heard: list = []

        async def on_audio(chunk: bytes) -> None:
            await asyncio.sleep(0)
            heard.append(chunk)
            if chunk == b"1":
                client.on_audio(b"3")  # the provider keeps talking

        callbacks = {
            "on_audio": on_audio,
            "on_response_start": lambda: heard.append("start"),
        }
        await prepared.release(callbacks)
        assert heard == ["start", b"1", b"2", b"3"]
        assert client.on_audio is on_audio

    asyncio.run(exercise())


@pytest.mark.parametrize("needs_input", [True, False])
def test_silence_is_fed_only_to_a_session_that_needs_it(needs_input) -> None:
    async def exercise() -> None:
        client = _Client()
        client.NEEDS_INPUT_TO_SPEAK = needs_input
        prepared = _prepare(client)
        prepared.start()
        await asyncio.sleep(0.05)
        await prepared.release({})
        fed = len(client.sent_audio)
        assert bool(fed) is needs_input
        assert all(chunk == bytes(960) for chunk in client.sent_audio)
        await asyncio.sleep(0.05)
        assert len(client.sent_audio) == fed

    asyncio.run(exercise())


def test_tool_call_before_pickup_waits_for_the_calls_handler(monkeypatch) -> None:
    async def exercise() -> None:
        client = OpenAIRealtimeClient(api_key="test")
        sent = AsyncMock()
        monkeypatch.setattr(client, "_send_event", sent)
        prepared = _prepare(client)
        event = {
            "type": "response.function_call_arguments.done",
            "call_id": "call_1",
            "name": "subagent",
            "arguments": "{}",
        }
        tool = asyncio.create_task(client._handle_event(event))
        # Answer now: the greeting may depend on this tool's result.
        await asyncio.wait_for(prepared.ready.wait(), 1)
        assert not sent.called

        client.on_function_call = lambda name, arguments: {"ran": name}
        client._tool_response_lock = asyncio.Lock()
        client._response_idle = asyncio.Event()
        client._response_idle.set()
        await prepared.release({})
        await asyncio.wait_for(tool, 1)
        item = sent.call_args_list[0].args[1]["item"]
        assert item["call_id"] == "call_1"
        assert json.loads(item["output"]) == {"ran": "subagent"}

    asyncio.run(exercise())


@pytest.fixture
def phone(monkeypatch, tmp_path):
    """A server whose signed webhook and media stream can be driven in turn."""
    env = {"TWILIO_AUTH_TOKEN": "test-token", "TWILIO_CALLER_ALLOWLIST": PHONE}
    monkeypatch.setattr(server_mod, "_get_config_env", env.get)
    monkeypatch.setattr(server_mod, "GptmeToolBridge", _DummyToolBridge)
    monkeypatch.setattr(
        "twilio.request_validator.RequestValidator.validate", lambda *a: True
    )
    server = server_mod.VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path / "state"
    ended: list = []

    async def on_call_end(*args, **kwargs) -> None:
        ended.append((args, kwargs))

    monkeypatch.setattr(server, "_on_call_end", on_call_end)

    class Request:
        headers = {"host": "voice.example", "X-Twilio-Signature": "ok"}

        async def form(self):
            return {"From": PHONE, "CallSid": "CA1"}

    async def ring() -> tuple[float, dict]:
        started = time.monotonic()
        response = await server.handle_incoming_call(Request())
        import re

        params = re.findall(
            r'<Parameter name="([^"]+)" value="([^"]+)"', response.body.decode()
        )
        return time.monotonic() - started, dict(params)

    async def stream(params: dict) -> _DummyTwilioWebSocket:
        start = {"streamSid": "MZ1", "callSid": "CA1", "customParameters": params}
        websocket = _DummyTwilioWebSocket(
            [{"event": "start", "start": start}, {"event": "stop"}]
        )
        await server.handle_twilio_websocket(websocket)
        return websocket

    return server, ring, stream, ended


def test_call_rings_until_greeting_is_ready_then_plays_it(phone, monkeypatch) -> None:
    server, ring, stream, _ = phone
    made: list[_Client] = []

    async def load_context(_caller, _direction="inbound"):
        return CallContext(pending_plans=[PLAN])

    monkeypatch.setattr(server, "_load_call_context", load_context)
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_Client(cfg, delay=0.2)) or made[-1],
    )

    async def exercise() -> None:
        waited, params = await ring()
        assert waited >= 0.2
        websocket = await stream(params)
        # A pending plan no longer means a cold start: same session, with it.
        assert len(made) == 1
        assert "PRIVATE BRIEF" in made[0].session_config.instructions
        tools = [t["name"] for t in made[0].session_config.extra_tools]
        assert "fulfill_planned_call" in tools
        events = [json.loads(message)["event"] for message in websocket.messages]
        assert events[0] == "media"
        assert made[0].activate_session_count == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "client_args,limit",
    [({"delay": None}, 0.4), ({"delay": None, "error": "rejected"}, 5.0)],
    ids=["slow", "failed"],
)
def test_call_is_answered_when_preparation_is_slow_or_fails(
    phone, monkeypatch, client_args, limit
) -> None:
    server, ring, _, _ = phone
    server._answer_wait_seconds = 0.2 if limit < 1 else 60.0
    monkeypatch.setattr(
        server, "_make_client", lambda cfg, **kw: _Client(cfg, **client_args)
    )
    waited, params = asyncio.run(ring())
    assert waited < limit
    assert params["from_number"] == PHONE


def test_private_context_is_not_handed_to_a_stream_without_the_grant(
    phone, monkeypatch
) -> None:
    server, ring, stream, _ = phone
    made: list[_Client] = []

    async def load_context(_caller, _direction="inbound"):
        return CallContext(pending_plans=[PLAN])

    monkeypatch.setattr(server, "_load_call_context", load_context)
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_Client(cfg, delay=None if made else 0.0))
        or made[-1],
    )
    # Even with no privileged tools on the session, which skips the older guard.
    monkeypatch.setattr(
        server, "_prewarm_advertises_privileged_tools", lambda **kw: False
    )

    async def exercise() -> None:
        _, params = await ring()
        server._twilio_body_grants.clear()
        await stream(params)
        await asyncio.sleep(0)
        assert len(made) == 2
        assert made[0].disconnect_kwargs is not None
        assert "PRIVATE BRIEF" in made[0].session_config.instructions
        assert "PRIVATE BRIEF" not in made[1].session_config.instructions

    asyncio.run(exercise())


def test_dropped_session_is_no_longer_fed(phone) -> None:
    server, *_ = phone

    async def exercise() -> None:
        client = _Client()
        client.NEEDS_INPUT_TO_SPEAK = True
        prepared = _prepare(client)
        client.prepared_greeting = prepared
        prepared.start()
        await asyncio.sleep(0.05)
        await server._disconnect_realtime_client(client)
        fed = len(client.sent_audio)
        assert fed
        await asyncio.sleep(0.05)
        assert len(client.sent_audio) == fed

    asyncio.run(exercise())

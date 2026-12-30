"""A call we place has its greeting prepared while the callee's phone rings."""

import asyncio
import contextlib
import json
import re
import time
from html import unescape
from types import SimpleNamespace

import httpx
import pytest
from gptme_voice.realtime import outbound_pickup, pickup, twilio_integration
from gptme_voice.realtime import server as server_mod
from gptme_voice.realtime.twilio_integration import (
    OutboundCallSettings,
    create_outbound_call,
    sign_stream_params,
)

from .test_pickup import PHONE, _Client
from .test_server import _DummyToolBridge, _DummyTwilioWebSocket

BRIEF = "PRIVATE STANDUP BRIEF"


class _Placed:
    """What Twilio and the voice server were sent for one outbound call."""

    def __init__(
        self,
        monkeypatch,
        custom_params=None,
        unreachable=False,
        stream_url="wss://voice.example/twilio",
    ) -> None:
        self.prepare: dict = {}
        self.twilio: dict = {}

        def create(**kwargs):
            self.twilio = kwargs
            return SimpleNamespace(sid="CA1")

        def urlopen(request, timeout):
            self.url, self.prepare = request.full_url, json.loads(request.data)
            if unreachable:
                raise OSError("connection refused")
            return contextlib.nullcontext()

        monkeypatch.setattr(twilio_integration.urllib.request, "urlopen", urlopen)
        self.sid = create_outbound_call(
            PHONE,
            OutboundCallSettings(
                account_sid="AC1",
                auth_token="test-token",
                from_number="+15550000",
                stream_url=stream_url,
                custom_params=custom_params,
            ),
            client_cls=lambda *a: SimpleNamespace(calls=SimpleNamespace(create=create)),
        )

    @property
    def stream_params(self) -> dict:
        found = re.findall(
            r'<Parameter name="([^"]+)" value="([^"]*)"', self.twilio["twiml"]
        )
        return {name: unescape(value) for name, value in found}


@pytest.fixture
def server(monkeypatch, tmp_path):
    env = {"TWILIO_AUTH_TOKEN": "test-token", "TWILIO_CALLER_ALLOWLIST": PHONE}
    monkeypatch.setattr(server_mod, "_get_config_env", env.get)
    monkeypatch.setattr(outbound_pickup, "_get_config_env", env.get)
    monkeypatch.setattr(server_mod, "GptmeToolBridge", _DummyToolBridge)
    server = server_mod.VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path / "state"
    server.made = []
    server.client_args = {}

    async def on_call_end(*args, **kwargs) -> None:
        server.metadata = next(a for a in args if isinstance(a, dict))

    def make_client(config, **callbacks):
        client = _Client(config, **server.client_args)
        for name, callback in callbacks.items():
            setattr(client, name, callback)
        server.made.append(client)
        return client

    monkeypatch.setattr(server, "_on_call_end", on_call_end)
    monkeypatch.setattr(server, "_make_client", make_client)
    return server


async def _post(server, path: str, **kwargs) -> int:
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://voice.example"
    ) as http:
        return (await http.post(path, **kwargs)).status_code


async def _status(
    server, call_sid="CA1", signed=True, base="https://voice.example"
) -> int:
    from twilio.request_validator import RequestValidator

    form = {"CallSid": call_sid, "CallStatus": "no-answer"}
    signature = RequestValidator("test-token").compute_signature(
        f"{base}/outbound/status", form
    )
    headers = {"X-Twilio-Signature": signature if signed else "wrong"}
    return await _post(server, "/outbound/status", data=form, headers=headers)


async def _answer(server, params: dict, call_sid="CA1") -> list[str]:
    start = {"streamSid": "MZ1", "callSid": call_sid, "customParameters": params}
    websocket = _DummyTwilioWebSocket(
        [{"event": "start", "start": start}, {"event": "stop"}]
    )
    await server.handle_twilio_websocket(websocket)
    return [json.loads(message)["event"] for message in websocket.messages]


def _closed(client) -> bool:
    return client.disconnect_kwargs is not None


@pytest.mark.parametrize("params", [{"standup_brief": BRIEF}, None])
def test_greeting_is_ready_when_the_callee_answers(server, monkeypatch, params) -> None:
    placed = _Placed(monkeypatch, params)
    assert placed.url == "https://voice.example/outbound/prepare"
    assert placed.twilio["status_callback"] == "https://voice.example/outbound/status"

    async def exercise() -> None:
        assert await _post(server, "/outbound/prepare", json=placed.prepare) == 202
        await asyncio.sleep(0.05)
        events = await _answer(server, placed.stream_params)
        assert events[0] == "media"
        assert len(server.made) == 1
        config = server.made[0].session_config
        assert (BRIEF in config.instructions) is bool(params)
        assert config.initial_response_instructions
        assert int(server.metadata["answer_to_first_audio_ms"]) < 50
        assert server._prewarm_call_sids == {}

    asyncio.run(exercise())


def test_session_outlives_the_inbound_limit_while_the_phone_rings(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})
    server._prewarm_ttl_seconds = 0

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        server._evict_stale_prewarms()
        await _answer(server, placed.stream_params)
        assert len(server.made) == 1

    asyncio.run(exercise())


def test_unanswered_call_closes_its_session(server, monkeypatch) -> None:
    placed = _Placed(monkeypatch)

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        assert await _status(server, signed=False) == 403
        assert await _status(server, call_sid="CA2") == 200
        assert not _closed(server.made[0])
        assert await _status(server) == 200
        await asyncio.sleep(0)
        assert _closed(server.made[0])
        assert server._prewarm_sessions == server._prewarm_call_sids == {}

    asyncio.run(exercise())


def test_preparation_that_stalls_is_given_up_without_a_status(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch)
    monkeypatch.setattr(server_mod, "OUTBOUND_TTL_SECONDS", 0.1)

    async def stall(self) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(_Client, "connect", stall)

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        assert not _closed(server.made[0])
        await asyncio.sleep(0.1)
        assert _closed(server.made[0])
        assert server._prewarm_tasks == server._prewarm_call_sids == {}

    asyncio.run(exercise())


def test_call_that_ended_before_the_request_is_not_prepared(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch)

    async def exercise() -> None:
        assert await _status(server) == 200
        assert await _post(server, "/outbound/prepare", json=placed.prepare) == 200
        await asyncio.sleep(0.05)
        assert server.made == []

    asyncio.run(exercise())


def test_status_with_a_malformed_host_is_refused(server) -> None:
    async def exercise() -> None:
        path = "/outbound/status"
        assert await _post(server, path, headers={"Host": "["}) == 403

    asyncio.run(exercise())


def test_status_is_accepted_for_a_public_url_with_a_path(server, monkeypatch) -> None:
    base = "https://proxy.example/voice"
    assert (
        twilio_integration.server_url("wss://proxy.example/voice/twilio", "/x")
        == f"{base}/x"
    )

    async def exercise() -> None:
        assert await _status(server, base=base) == 403
        env = {"TWILIO_AUTH_TOKEN": "test-token", "GPTME_VOICE_PUBLIC_BASE_URL": base}
        monkeypatch.setattr(outbound_pickup, "_get_config_env", env.get)
        assert await _status(server, base=base) == 200
        assert await _status(server) == 200

    asyncio.run(exercise())


def test_call_that_ends_during_preparation_leaves_no_session(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch)

    async def slow(self) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(_Client, "connect", slow)

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        await _status(server)
        await asyncio.sleep(0.01)
        assert _closed(server.made[0])
        assert server._prewarm_tasks == server._prewarm_call_sids == {}

    asyncio.run(exercise())


@pytest.mark.parametrize("problem", ["not-asked", "rejected", "closed-while-ringing"])
def test_call_without_a_usable_session_starts_after_pickup(
    server, monkeypatch, problem
) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})
    if problem == "rejected":
        server.client_args = {"delay": None, "error": "rejected"}

    async def exercise() -> None:
        if problem != "not-asked":
            await _post(server, "/outbound/prepare", json=placed.prepare)
            await asyncio.sleep(0.05)
        if problem == "closed-while-ringing":
            server.made[0]._receive_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)
        prepared = list(server.made)
        await _answer(server, placed.stream_params)
        assert len(server.made) == len(prepared) + 1
        assert BRIEF in server.made[-1].session_config.instructions
        await asyncio.sleep(0)
        assert all(_closed(client) for client in prepared)

    asyncio.run(exercise())


def test_request_that_arrives_after_pickup_opens_no_session(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})
    statuses: list[int] = []

    async def connect(self) -> None:
        # The stream is still connecting: it is not in _connections yet.
        statuses.append(await _post(server, "/outbound/prepare", json=placed.prepare))

    monkeypatch.setattr(_Client, "connect", connect)

    async def exercise() -> None:
        await _answer(server, placed.stream_params)
        await asyncio.sleep(0.05)
        assert statuses == [200]
        assert len(server.made) == 1

    asyncio.run(exercise())


def test_inbound_call_does_not_get_the_brief(server, monkeypatch) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})
    inbound = sign_stream_params(
        {"from_number": PHONE, "remote_party": PHONE}, "test-token"
    )

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        await _answer(server, inbound, call_sid="CA2")
        assert len(server.made) == 2
        assert BRIEF not in server.made[1].session_config.instructions
        # The call we placed still gets its own.
        await _answer(server, placed.stream_params)
        assert len(server.made) == 2

    asyncio.run(exercise())


@pytest.mark.parametrize("inbound_first", [True, False])
def test_call_placed_while_the_same_person_calls_us_keeps_both_greetings(
    server, monkeypatch, inbound_first
) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})
    inbound = sign_stream_params(
        {"from_number": PHONE, "remote_party": PHONE}, "test-token"
    )

    async def exercise() -> None:
        if inbound_first:
            server._register_prewarm_task(PHONE, call_sid="CA2")
            await asyncio.sleep(0.05)
        await _post(server, "/outbound/prepare", json=placed.prepare)
        await asyncio.sleep(0.05)
        if not inbound_first:
            server._register_prewarm_task(PHONE, call_sid="CA2")
            await asyncio.sleep(0.05)
        assert len(server.made) == 2
        assert not any(_closed(client) for client in server.made)
        await _answer(server, inbound, call_sid="CA2")
        ours = server.made[1 if inbound_first else 0]
        assert not _closed(ours)
        await _answer(server, placed.stream_params)
        assert _closed(ours)
        assert len(server.made) == 2

    monkeypatch.setattr(
        server, "_prewarm_advertises_privileged_tools", lambda **kwargs: False
    )
    asyncio.run(exercise())


def test_placed_call_is_forgotten_once_its_request_has_expired(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch)
    monkeypatch.setattr(server_mod, "STREAM_TOKEN_TTL_SECONDS", -60.9)

    async def exercise() -> None:
        await _post(server, "/outbound/prepare", json=placed.prepare)
        assert server._outbound_call_sids == {"CA1"}
        await asyncio.sleep(0.2)
        assert server._outbound_call_sids == set()

    asyncio.run(exercise())


def test_only_a_signed_request_for_a_new_call_opens_a_session(
    server, monkeypatch
) -> None:
    placed = _Placed(monkeypatch)
    handoff = _Placed(monkeypatch, {"handoff_id": "h1"})
    forged = {**placed.prepare, "remote_party": "+15559999"}

    async def exercise() -> None:
        # The TwiML's own parameters are signed too, but not for this.
        for body in (forged, placed.stream_params, [], "x"):
            assert await _post(server, "/outbound/prepare", json=body) == 403
        assert await _post(server, "/outbound/prepare", content=b"{") == 403
        assert await _post(server, "/outbound/prepare", json=handoff.prepare) == 200
        assert await _post(server, "/outbound/prepare", json=placed.prepare) == 202
        assert await _post(server, "/outbound/prepare", json=placed.prepare) == 200
        await asyncio.sleep(0.05)
        assert len(server.made) == 1

    asyncio.run(exercise())


def test_prepare_request_does_not_open_a_stream(server, monkeypatch) -> None:
    placed = _Placed(monkeypatch, {"standup_brief": BRIEF})

    async def exercise() -> None:
        assert await _answer(server, placed.prepare) == []
        assert server.made == []

    asyncio.run(exercise())


def test_parameters_are_not_sent_without_encryption(monkeypatch) -> None:
    placed = _Placed(monkeypatch, stream_url="ws://voice.example/twilio")
    assert placed.sid == "CA1"
    assert placed.prepare == {}


def test_call_is_placed_when_the_voice_server_is_unreachable(monkeypatch) -> None:
    placed = _Placed(monkeypatch, unreachable=True)
    assert placed.prepare["call_sid"] == placed.sid == "CA1"


def test_silence_stops_once_the_greeting_is_said(monkeypatch) -> None:
    """More of it makes the session ask whether anyone is there."""
    monkeypatch.setattr(pickup, "_FRAME_SECONDS", 0.001)

    async def exercise() -> None:
        client = _Client()
        client.NEEDS_INPUT_TO_SPEAK = True
        prepared = pickup.PreparedGreeting(
            client, greets=True, context=pickup.CallContext()
        )
        prepared.start()
        client.on_response_end()  # a turn without audio is not the greeting
        await asyncio.sleep(0.02)
        assert not prepared._task.done()
        client.on_audio(b"hi")
        client.on_response_end()
        await asyncio.wait_for(prepared._task, 1)

    started = time.monotonic()
    asyncio.run(exercise())
    assert time.monotonic() - started < pickup._FEED_LIMIT_SECONDS

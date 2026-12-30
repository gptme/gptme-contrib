"""The phone is answered once the greeting is ready, not before."""

import asyncio
import inspect
import json
import time

import pytest
from gptme_voice.realtime import server as server_mod
from gptme_voice.realtime.call_record import current_transcript_start, transcript_start
from gptme_voice.realtime.live_client import GPTLiveClient
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig
from gptme_voice.realtime.pickup import CallContext, PreparedGreeting

from .test_live_client import _call, _delegate, _QueueWebSocket, _settle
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
        # After pickup the server's callback is a coroutine function: run it.
        if inspect.isawaitable(sent := self.on_audio(b"\x01\x02" * 240)):
            await sent

    async def disconnect(self, **kwargs) -> None:
        self.disconnect_kwargs = kwargs


def _prepare(client, **kwargs) -> PreparedGreeting:
    return PreparedGreeting(
        client, **{"greets": True, "context": CallContext()} | kwargs
    )


def test_greeting_that_ends_without_audio_does_not_keep_the_phone_ringing() -> None:
    async def exercise() -> None:
        client = _Client()
        prepared = _prepare(client)
        client.on_response_start()
        assert not prepared.ready.is_set()
        client.on_response_end()
        assert prepared.ready.is_set()

    asyncio.run(exercise())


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


def test_greeting_generated_after_pickup_reaches_the_call() -> None:
    async def exercise() -> None:
        client = _Client(delay=0.05)
        prepared = _prepare(client)
        heard: list = []

        async def on_audio(chunk: bytes) -> None:
            heard.append(chunk)

        await prepared.release(
            {"on_audio": on_audio, "on_response_start": lambda: None}
        )
        await client.connect()
        await client.spoken
        assert heard == [b"\x01\x02" * 240]

    asyncio.run(exercise())


def test_held_greeting_is_dated_when_it_was_said() -> None:
    async def exercise() -> None:
        client = _Client()
        prepared = _prepare(client)
        said_at = "2026-12-30T08:33:16.500+00:00"
        with transcript_start(said_at):
            client.on_ai_transcript("Hi Erik.")
        turns: list = []

        async def on_ai_transcript(text: str) -> None:
            await asyncio.sleep(0)
            turns.append((text, current_transcript_start()))

        await prepared.release({"on_ai_transcript": on_ai_transcript})
        assert turns == [("Hi Erik.", said_at)]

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


_OPENAI_TOOL_TURN = [
    {"type": "session.updated", "session": {}},
    {"type": "response.created", "response": {}},
    {
        "type": "response.function_call_arguments.done",
        "call_id": "call_1",
        "name": "get_time",
        "arguments": "{}",
    },
    {"type": "response.done", "response": {"status": "completed"}},
]
_LIVE_TOOL_TURN = [
    {"type": "session.started", "session": {}},
    _delegate("response.created"),
    _call("call_1", "get_time"),
    _delegate("response.completed"),
]


@pytest.mark.parametrize(
    "client_class,turn,output_event",
    [
        (OpenAIRealtimeClient, _OPENAI_TOOL_TURN, "conversation.item.create"),
        (GPTLiveClient, _LIVE_TOOL_TURN, "response.item.create"),
    ],
    ids=["openai", "gpt-live"],
)
def test_tool_call_before_pickup_is_answered_by_the_calls_handler(
    monkeypatch, client_class, turn, output_event
) -> None:
    """Through the real receive loop, which has to keep reading meanwhile."""

    async def exercise() -> None:
        ws = _QueueWebSocket()

        async def connect(*_args, **_kwargs):
            return ws

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", connect
        )
        client = client_class(api_key="test")
        prepared = _prepare(client)
        await client.connect()
        for event in turn:
            ws.push(event)
        # Answer now: the greeting may depend on this tool's result.
        await asyncio.wait_for(prepared.ready.wait(), 1)
        await _settle()
        assert ws.inbox.empty(), "the receive loop is blocked"
        assert output_event not in ws.types()

        client.on_function_call = lambda name, arguments: {"ran": name}
        await prepared.release({})
        await _settle()
        output = next(e for e in ws.sent if e["type"] == output_event)
        assert output["item"]["call_id"] == "call_1"
        assert json.loads(output["item"]["output"]) == {"ran": "get_time"}
        # The provider is asked to go on, or the caller would hear nothing.
        assert ws.types()[-1] == "response.create"
        await client.disconnect()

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


def test_redial_while_ringing_closes_the_first_prepared_session(
    phone, monkeypatch
) -> None:
    server, ring, *_ = phone
    made: list[_Client] = []
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_Client(cfg)) or made[-1],
    )

    async def exercise() -> None:
        await ring()
        await ring()
        await asyncio.sleep(0)
        assert made[0].disconnect_kwargs is not None
        assert made[1].disconnect_kwargs is None
        assert server._prewarm_sessions[PHONE][0] is made[1]

    asyncio.run(exercise())


def test_redial_drops_a_first_preparation_that_is_still_running(
    phone, monkeypatch
) -> None:
    """The first call's session must not replace the second's by finishing last."""
    server, ring, *_ = phone
    first_may_connect = asyncio.Event()
    made: list[_Client] = []

    class _SlowFirst(_Client):
        async def connect(self) -> None:
            if self is made[0]:
                await first_may_connect.wait()
            await super().connect()

    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_SlowFirst(cfg)) or made[-1],
    )

    async def exercise() -> None:
        first = asyncio.create_task(ring())
        while not made:
            await asyncio.sleep(0)
        await ring()
        first_may_connect.set()
        await first
        await asyncio.sleep(0.01)
        assert len(made) == 2
        assert made[0].disconnect_kwargs is not None
        assert made[1].disconnect_kwargs is None
        assert server._prewarm_sessions[PHONE][0] is made[1]

    asyncio.run(exercise())


def test_call_whose_preparation_a_redial_dropped_starts_cold(
    phone, monkeypatch
) -> None:
    server, *_ = phone

    async def never(*_args) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_prewarm_for_inbound", never)

    async def exercise() -> None:
        server._register_prewarm_task(PHONE)
        claim = asyncio.create_task(server._claim_prewarm(PHONE))
        await asyncio.sleep(0)
        server._register_prewarm_task(PHONE)
        newer = server._prewarm_tasks[PHONE]
        assert await asyncio.wait_for(claim, 1) is None
        assert not newer.done()
        newer.cancel()

    asyncio.run(exercise())


def test_session_whose_preparation_failed_is_not_handed_to_the_call(
    phone, monkeypatch
) -> None:
    server, ring, stream, _ = phone
    made: list[_Client] = []

    def make(cfg, **kw):
        # Only the first session fails to get ready; the cold one is fine.
        made.append(_Client(cfg, delay=0.0, error=None if made else "rejected"))
        return made[-1]

    monkeypatch.setattr(server, "_make_client", make)

    async def exercise() -> None:
        _, params = await ring()
        await stream(params)
        await asyncio.sleep(0)
        assert len(made) == 2
        assert made[0].disconnect_kwargs is not None
        assert made[0].activate_session_count == 0
        assert made[1].activate_session_count == 0  # cold: connect(), no activation

    asyncio.run(exercise())


def test_stream_of_an_earlier_call_does_not_take_a_later_calls_session(
    phone, monkeypatch
) -> None:
    """Two calls from one number: each stream gets its own preparation only."""
    server, ring, stream, _ = phone
    made: list[_Client] = []
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_Client(cfg, delay=0.0)) or made[-1],
    )
    sids = iter(["CA1", "CA2"])

    class Request:
        headers = {"host": "voice.example", "X-Twilio-Signature": "ok"}

        async def form(self):
            return {"From": PHONE, "CallSid": next(sids)}

    async def exercise() -> None:
        # Call 1 is answered, then call 2 rings in before call 1's stream starts.
        await server.handle_incoming_call(Request())
        second = await server.handle_incoming_call(Request())
        assert server._prewarm_sessions[PHONE][0] is made[1]
        # Call 1's stream (callSid CA1) must not take call 2's session.
        assert await server._claim_prewarm(PHONE, call_sid="CA1") is None
        assert server._prewarm_sessions[PHONE][0] is made[1]
        assert await server._claim_prewarm(PHONE, call_sid="CA2") is made[1]
        assert second is not None

    asyncio.run(exercise())


def test_stream_waiting_for_its_preparation_does_not_take_a_redials_session(
    phone, monkeypatch
) -> None:
    """Call 1's preparation finishes, call 2 rings in, then call 1's stream resumes."""
    server, *_ = phone
    first_done = asyncio.Event()
    stored: list[_Client] = []

    async def prepare(number, *_args) -> None:
        client = _Client()
        stored.append(client)
        if len(stored) == 1:
            await first_done.wait()
        server._prewarm_sessions[number] = (client, time.monotonic())

    monkeypatch.setattr(server, "_prewarm_for_inbound", prepare)

    async def exercise() -> None:
        server._register_prewarm_task(PHONE, call_sid="CA1")
        await asyncio.sleep(0)
        claim = asyncio.create_task(
            server._claim_prewarm(PHONE, wait_seconds=5, call_sid="CA1")
        )
        await asyncio.sleep(0)
        first_done.set()
        await asyncio.sleep(0)  # the first preparation ends; the claim has not resumed
        server._register_prewarm_task(PHONE, call_sid="CA2")  # the redial
        assert await asyncio.wait_for(claim, 1) is None
        await asyncio.sleep(0)
        assert server._prewarm_sessions[PHONE][0] is stored[1]
        assert await server._claim_prewarm(PHONE, call_sid="CA2") is stored[1]

    asyncio.run(exercise())


def test_stream_timing_out_does_not_reap_a_redials_session(phone, monkeypatch) -> None:
    """Call 1 gives up on its preparation while call 2 rings in and finishes."""
    server, *_ = phone
    stored: list[_Client] = []

    async def prepare(number, *_args) -> None:
        client = _Client()
        stored.append(client)
        if len(stored) == 1:
            try:
                await asyncio.Event().wait()
            finally:
                # The cancellation unwinds while the redial's preparation lands.
                server._register_prewarm_task(PHONE, call_sid="CA2")
                await asyncio.sleep(0.01)
            return
        server._prewarm_sessions[number] = (client, time.monotonic())

    monkeypatch.setattr(server, "_prewarm_for_inbound", prepare)

    async def exercise() -> None:
        server._register_prewarm_task(PHONE, call_sid="CA1")
        await asyncio.sleep(0)
        assert (
            await server._claim_prewarm(PHONE, wait_seconds=0.01, call_sid="CA1")
            is None
        )
        await asyncio.sleep(0.05)
        assert server._prewarm_sessions[PHONE][0] is stored[1]
        assert await server._claim_prewarm(PHONE, call_sid="CA2") is stored[1]

    asyncio.run(exercise())


def test_call_sid_of_a_preparation_is_forgotten_once_it_is_over(
    phone, monkeypatch
) -> None:
    """One entry per caller number must not outlive the call it was kept for."""
    server, ring, stream, _ = phone
    made: list[_Client] = []
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda cfg, **kw: made.append(_Client(cfg, delay=0.0)) or made[-1],
    )

    async def exercise() -> None:
        # Claimed by its stream.
        _, params = await ring()
        assert server._prewarm_call_sids == {PHONE: "CA1"}
        await stream(params)
        assert server._prewarm_call_sids == {}
        # Never claimed: reaped by the eviction.
        await ring()
        assert server._prewarm_call_sids == {PHONE: "CA1"}
        server._prewarm_ttl_seconds = -1
        server._evict_stale_prewarms()
        assert server._prewarm_call_sids == {}
        # A preparation that dies before it stores anything.
        monkeypatch.setattr(
            server, "_load_call_context", lambda *a, **k: (_ for _ in ()).throw(OSError)
        )
        server._register_prewarm_task(PHONE, load_context=True, call_sid="CA3")
        await asyncio.sleep(0.01)
        assert server._prewarm_call_sids == {}

    asyncio.run(exercise())


def test_call_sid_is_forgotten_when_the_session_lands_as_the_claim_times_out(
    phone,
) -> None:
    """The preparation finishes (cleanup already ran) just before the claim gives up."""
    server, *_ = phone

    async def exercise() -> None:
        client = _Client()
        task = asyncio.create_task(asyncio.Event().wait())
        server._prewarm_tasks[PHONE] = task
        server._prewarm_call_sids[PHONE] = "CA1"

        def land() -> None:
            server._prewarm_tasks.pop(PHONE)
            server._prewarm_sessions[PHONE] = (client, time.monotonic())

        asyncio.get_running_loop().call_later(0.02, land)
        claimed = await server._claim_prewarm(PHONE, wait_seconds=0.05, call_sid="CA1")
        assert claimed is client
        assert server._prewarm_call_sids == {}
        task.cancel()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "preparation_cancelled",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                not hasattr(asyncio.Task, "cancelling"),
                reason="distinguishing simultaneous cancellation needs Task.cancelling (3.11+)",
            ),
        ),
    ],
)
def test_cancelling_the_stream_while_it_waits_is_not_swallowed(
    phone, monkeypatch, preparation_cancelled
) -> None:
    """Server shutdown cancels the handler and the preparation alike."""
    server, *_ = phone

    async def never(*_args) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_prewarm_for_inbound", never)

    async def exercise() -> None:
        server._register_prewarm_task(PHONE, call_sid="CA1")
        preparation = server._prewarm_tasks[PHONE]
        claim = asyncio.create_task(server._claim_prewarm(PHONE, call_sid="CA1"))
        await asyncio.sleep(0)
        if preparation_cancelled:
            preparation.cancel()
        claim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await claim
        assert claim.cancelled()
        preparation.cancel()

    asyncio.run(exercise())

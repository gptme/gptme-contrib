"""Tests for browser (webui) calls: conversation binding, typed messages, probes."""

import asyncio
import base64
import json
import logging
import socket
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import uvicorn
import websockets
from gptme_voice.realtime.server import (
    TranscriptTurn,
    VoiceServer,
)
from starlette.datastructures import Headers

from .voice_fakes import (
    _DummyBrowserWebSocket,
    _DummyToolBridge,
    _FakeRealtimeClient,
    _PeerWebSocket,
)


def test_local_probe_reports_text_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    server = VoiceServer()

    class _RecordingPeer(_PeerWebSocket):
        messages: list[str] = []

        async def send_text(self, message: str) -> None:
            self.messages.append(message)

    websocket = _RecordingPeer(
        "127.0.0.1", incoming=[{"type": "text", "text": "probe hello"}]
    )
    websocket.messages = []
    websocket.query_params = {"probe": "1"}

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        return "You are Bob."

    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", lambda *_a, **_k: _FakeRealtimeClient())
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_local_websocket(websocket))

    sent = [json.loads(m) for m in websocket.messages]
    assert {"type": "transcript", "role": "user", "text": "probe hello"} in sent


def _run_browser_call(
    monkeypatch: pytest.MonkeyPatch,
    server: VoiceServer,
    websocket,
    fake_client: _FakeRealtimeClient,
) -> dict:
    """Drive handle_browser_websocket with fakes; return what _on_call_end saw."""
    seen: dict = {}

    async def _fake_build_session_instructions(
        *, caller_id: str, handoff_id: str | None
    ) -> str:
        return "You are Bob."

    async def _fake_on_call_end(caller_id, source, transcript, *args, **kwargs):
        seen.update(caller_id=caller_id, transcript=list(transcript))

    monkeypatch.setattr(
        server, "_build_session_instructions", _fake_build_session_instructions
    )
    monkeypatch.setattr(server, "_make_client", lambda _cfg, **_kw: fake_client)
    monkeypatch.setattr(server, "_on_call_end", _fake_on_call_end)
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    return seen


def test_browser_typed_message_goes_to_the_call_and_the_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Text typed into the chat during a call is a user turn of the call."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "  use the other file  "}),
            },
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": " "}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    fake_client = _FakeRealtimeClient()

    seen = _run_browser_call(monkeypatch, server, websocket, fake_client)

    assert fake_client.sent_typed == ["use the other file"]
    assert [(t.role, t.text) for t in seen["transcript"]] == [
        ("user", "use the other file")
    ]
    # Playback is always cleared: the provider may have finished streaming a
    # reply the browser is still playing.
    assert {"type": "clear"} in [json.loads(m) for m in websocket.text_messages]


@pytest.mark.parametrize("path", ["/voice", "/local"])
@pytest.mark.parametrize(
    ("peer", "secret", "admitted"),
    [
        ("127.0.0.1", "", True),
        ("::ffff:127.0.0.1", "", True),
        ("203.0.113.7", "", False),
        (None, "", False),
        # A configured secret still has to match, whatever the peer.
        ("127.0.0.1", "s3cret", False),
    ],
)
def test_browser_call_without_credentials_is_loopback_only(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    peer: str | None,
    secret: str,
    admitted: bool,
) -> None:
    if path == "/local" and secret:
        pytest.skip("/local has no secret")
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = secret
    fake_client = _FakeRealtimeClient()
    if path == "/local":
        websocket = _PeerWebSocket(peer)
        monkeypatch.setattr(
            server, "handle_browser_websocket", server.handle_local_websocket
        )
    else:
        websocket = _DummyBrowserWebSocket([], host=peer)
    websocket.query_params = {"caller_id": "+15550100"}

    seen = _run_browser_call(monkeypatch, server, websocket, fake_client)

    assert websocket.accepted is admitted
    assert websocket.close_code == (None if admitted else 1008)
    assert bool(seen) is admitted


@pytest.mark.parametrize("path", ["/voice", "/local"])
@pytest.mark.parametrize(
    ("origin", "admitted"),
    [
        ("http://127.0.0.1:8080", True),
        ("http://localhost:5700", True),
        ("http://[::1]:8080", True),
        ("https://example.com", False),
        ("http://localhost.example.com:8080", False),
        # Sandboxed frames of any site say this.
        ("null", False),
        ("http://[broken", False),
    ],
)
def test_a_web_page_from_elsewhere_cannot_call_through_the_browser(
    monkeypatch: pytest.MonkeyPatch, path: str, origin: str, admitted: bool
) -> None:
    """The operator's browser is a loopback peer for every page it shows."""
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = ""
    websocket: _PeerWebSocket | _DummyBrowserWebSocket
    if path == "/local":
        websocket = _PeerWebSocket("127.0.0.1")
        monkeypatch.setattr(
            server, "handle_browser_websocket", server.handle_local_websocket
        )
    else:
        websocket = _DummyBrowserWebSocket([], host="127.0.0.1")
    websocket.headers = {"origin": origin}

    seen = _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())

    assert websocket.accepted is admitted
    assert bool(seen) is admitted


@pytest.mark.parametrize("path", ["/voice", "/local"])
@pytest.mark.parametrize(
    ("headers", "admitted"),
    [
        ([("X-Forwarded-For", "203.0.113.7")], False),
        # The caller wrote the first address, the tunnel added its own after it.
        ([("x-forwarded-for", "127.0.0.1, 203.0.113.7")], False),
        ([("x-forwarded-for", "203.0.113.7"), ("x-forwarded-for", "::1")], False),
        ([("x-real-ip", "203.0.113.7")], False),
        ([("cf-connecting-ip", "2001:db8::7")], False),
        ([("forwarded", "for=203.0.113.7;proto=https")], False),
        ([("x-forwarded-for", "127.0.0.1, ::1"), ("x-real-ip", "127.0.0.1")], True),
    ],
)
def test_a_caller_behind_a_tunnel_on_this_machine_is_not_local(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    headers: list[tuple[str, str]],
    admitted: bool,
) -> None:
    """ngrok and the like connect from this machine for everyone on the internet."""
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = ""
    websocket: _PeerWebSocket | _DummyBrowserWebSocket
    if path == "/local":
        websocket = _PeerWebSocket("::1")
        monkeypatch.setattr(
            server, "handle_browser_websocket", server.handle_local_websocket
        )
    else:
        websocket = _DummyBrowserWebSocket([], host="::1")
    websocket.headers = Headers(
        raw=[(name.lower().encode(), value.encode()) for name, value in headers]
    )

    seen = _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())

    assert websocket.accepted is admitted
    assert bool(seen) is admitted


def test_browser_typed_message_during_a_reply_clears_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "stop, wrong file"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    fake_client = _FakeRealtimeClient()
    fake_client.typed_interrupts = True

    _run_browser_call(monkeypatch, server, websocket, fake_client)

    assert {"type": "clear"} in [json.loads(m) for m in websocket.text_messages]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Not connected to OpenAI Realtime API"),
        asyncio.TimeoutError(),  # session never became ready
    ],
)
def test_browser_typed_message_not_delivered_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A provider hiccup drops the message, not the call, and nothing is posted."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "lost message"}),
            },
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "second try"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    fake_client = _FakeRealtimeClient()
    fake_client.typed_error = error

    seen = _run_browser_call(monkeypatch, server, websocket, fake_client)

    # The call survived the failed send: the next message went through, and
    # only that one is in the transcript.
    assert fake_client.sent_typed == ["second try"]
    assert [(t.role, t.text) for t in seen["transcript"]] == [("user", "second try")]


def test_browser_audio_keeps_flowing_while_a_typed_message_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Typed delivery can wait for an interrupted reply to end; microphone
    audio sent meanwhile is forwarded at once, not queued behind it."""
    server = VoiceServer(enable_browser_transport=True)
    events: list[str] = []

    class _SlowTypedClient(_FakeRealtimeClient):
        async def send_typed_message(
            self, text: str, before_reply=None, on_delivered=None
        ) -> bool:
            events.append("typed:start")
            await asyncio.sleep(0.2)  # waiting for response.done
            events.append("typed:sent")
            return await super().send_typed_message(text, before_reply, on_delivered)

        async def send_audio(self, audio_data: bytes) -> None:
            events.append("audio")
            await super().send_audio(audio_data)

    class _PacedSocket(_DummyBrowserWebSocket):
        async def receive(self) -> dict[str, object]:
            await asyncio.sleep(0.01)  # frames arrive over time, as in a call
            return await super().receive()

    websocket = _PacedSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "stop"}),
            },
            {"type": "websocket.receive", "bytes": b"\x00\x00" * 160},
            {"type": "websocket.disconnect"},
        ]
    )
    fake_client = _SlowTypedClient()

    seen = _run_browser_call(monkeypatch, server, websocket, fake_client)

    assert events == ["typed:start", "audio", "typed:sent"]
    # Teardown waited for the in-flight typed message to be delivered.
    assert [(t.role, t.text) for t in seen["transcript"]] == [("user", "stop")]


def _typed_frames(texts: list[str]) -> list[dict[str, object]]:
    frames: list[dict[str, object]] = [
        {"type": "websocket.receive", "text": json.dumps({"type": "text", "text": t})}
        for t in texts
    ]
    frames.append({"type": "websocket.disconnect"})
    return frames


def test_browser_typed_messages_queue_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller sending typed frames faster than they are delivered cannot pile
    up waiting tasks: past the cap, extra messages are dropped."""
    monkeypatch.setattr("gptme_voice.realtime.server._MAX_PENDING_TYPED_MESSAGES", 3)
    server = VoiceServer(enable_browser_transport=True)
    sent: list[str] = []

    class _StuckTypedClient(_FakeRealtimeClient):
        async def send_typed_message(
            self, text: str, before_reply=None, on_delivered=None
        ) -> bool:
            sent.append(text)
            await asyncio.sleep(0.05)
            return await super().send_typed_message(text, before_reply, on_delivered)

    websocket = _DummyBrowserWebSocket(_typed_frames([f"m{i}" for i in range(10)]))
    seen = _run_browser_call(monkeypatch, server, websocket, _StuckTypedClient())

    assert sent == ["m0", "m1", "m2"]
    assert [t.text for t in seen["transcript"]] == ["m0", "m1", "m2"]


def test_browser_typed_message_is_capped_before_it_is_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The waiting task holds the capped text, not the whole oversized frame."""
    server = VoiceServer(enable_browser_transport=True)
    queued: list[dict] = []

    async def _spy(server_, lock, *args) -> None:
        queued.append(args[-2])  # the ``data`` argument

    monkeypatch.setattr("gptme_voice.realtime.browser_call._typed_in_order", _spy)
    huge = "x" * 5_000_000
    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": huge, "pad": huge}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())

    assert queued == [{"text": "x" * 8000}]


def test_browser_session_decision_queue_is_bounded_and_strips_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """session_decision frames are capped in flight and stripped of extra payload."""
    monkeypatch.setattr("gptme_voice.realtime.server._MAX_PENDING_TYPED_MESSAGES", 3)
    monkeypatch.setenv("GPTME_VOICE_OPERATOR", '{"conversation": "conv-op"}')
    seen_decisions: list[dict] = []

    class _FakeOperator:
        conversation = "conv-op"

        def __init__(self, raw: str, emit) -> None:
            pass

        async def decide(self, data: dict) -> None:
            seen_decisions.append(data)
            await asyncio.sleep(0.05)

    monkeypatch.setattr(
        "gptme_voice.realtime.session_operator.SessionOperator", _FakeOperator
    )

    async def _fake_fetch(_url: str, _key: str, _cid: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            loaded=True,
            workspace=None,
            workspace_known=True,
            instructions="",
            summary="",
            messages=[],
            recent_turns=[],
        )

    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fake_fetch
    )
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "sec"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "valid-key"
    huge = "x" * 5_000_000
    frames = [
        {
            "type": "websocket.receive",
            "text": json.dumps(
                {
                    "type": "session_decision",
                    "id": f"d{i}",
                    "approve": i == 0,
                    "pad": huge if i == 0 else "",
                }
            ),
        }
        for i in range(10)
    ]
    frames.append({"type": "websocket.disconnect"})
    websocket = _DummyBrowserWebSocket(frames)
    websocket.query_params = {"conversation_id": "conv-op"}
    websocket.headers = Headers({"x-gptme-voice-secret": "sec"})

    _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())

    assert seen_decisions == [
        {"id": "d0", "approve": True},
        {"id": "d1", "approve": False},
        {"id": "d2", "approve": False},
    ]


def test_voice_server_run_bounds_websocket_frame_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uvicorn's default 16 MiB frame limit lets one caller hold the gateway's memory."""
    captured: dict = {}
    monkeypatch.setattr(
        "gptme_voice.realtime.server.uvicorn.run",
        lambda app, **kwargs: captured.update(kwargs),
    )
    VoiceServer().run()
    assert captured["ws_max_size"] == 6 * 1024 * 1024
    assert captured["access_log"] is False


def test_voice_server_run_keeps_websocket_credentials_out_of_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """uvicorn logs websocket URLs to uvicorn.error, whatever access_log says."""
    # uvicorn.Config reconfigures these process-wide, as in production; the
    # filter has to survive that, and later tests must not inherit it.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        log = logging.getLogger(name)
        monkeypatch.setattr(log, "handlers", list(log.handlers))
        monkeypatch.setattr(log, "filters", list(log.filters))
        monkeypatch.setattr(log, "propagate", log.propagate)
        monkeypatch.setattr(log, "level", log.level)
    uvicorn_log = logging.getLogger("uvicorn.error")
    captured: dict = {}
    monkeypatch.setattr(
        "gptme_voice.realtime.server.uvicorn.run",
        lambda app, **kwargs: captured.update(kwargs, app=app),
    )
    voice = VoiceServer(enable_browser_transport=True)
    voice.gateway_redeem_url = "http://127.0.0.1:1/redeem"  # nothing listens
    voice.gateway_token = "svc"
    voice.run()

    async def _connect() -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(**{**captured, "lifespan": "off"}))
        uvicorn_log.addHandler(caplog.handler)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                await asyncio.sleep(0.01)
            url = f"ws://127.0.0.1:{sock.getsockname()[1]}/voice"
            with pytest.raises(websockets.InvalidStatus):  # redeem fails: 403
                await websockets.connect(f"{url}?ticket=SECRET&resumable=1")
            ws = await websockets.connect(f"{url}?resume=SECRET")  # accepted first
            with pytest.raises(websockets.ConnectionClosed):
                await ws.recv()
        finally:
            uvicorn_log.removeHandler(caplog.handler)
            server.should_exit = True
            await task

    asyncio.run(asyncio.wait_for(_connect(), 15))
    lines = [m for m in caplog.messages if "WebSocket /voice" in m]
    assert [line.split('"', 1)[1] for line in lines] == [
        'WebSocket /voice" 403',
        'WebSocket /voice" [accepted]',
    ]
    assert "SECRET" not in caplog.text


def test_ws_frame_limit_admits_a_max_size_vision_frame() -> None:
    """/local vision_look_result carries a base64 image of up to _MAX_IMAGE_BYTES."""
    from gptme_voice.realtime.server import _WS_MAX_FRAME_BYTES
    from gptme_voice.vision import _MAX_IMAGE_BYTES

    frame = json.dumps(
        {
            "type": "vision_look_result",
            "request_id": "r" * 16,
            "media_type": "image/jpeg",
            "image": base64.b64encode(b"\0" * _MAX_IMAGE_BYTES).decode(),
        }
    )
    assert len(frame.encode()) <= _WS_MAX_FRAME_BYTES


def test_probe_call_leaves_no_call_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """?probe=1 calls skip all post-call bookkeeping."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "hi"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    websocket.query_params = {"probe": "1"}
    seen = _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())
    assert seen == {}  # _on_call_end never ran
    assert server._pending_call_groups == {}

    normal = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    seen = _run_browser_call(monkeypatch, server, normal, _FakeRealtimeClient())
    assert seen["caller_id"] == "local"


def test_probe_call_never_touches_the_conversation_or_a_real_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe gets no conversation link (no context fetch, no transcript posts)
    and a caller id of its own (no resume record of a real caller consumed)."""
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"
    fetched: list[str] = []

    async def _fetch(*args, **kwargs):
        fetched.append(args[2])
        raise AssertionError("probe fetched conversation context")

    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    seen_callers: list[str] = []

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        seen_callers.append(caller_id)
        return "You are Bob."

    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "hi"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    websocket.query_params = {"probe": "1", "conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))

    assert fetched == []
    assert len(seen_callers) == 1 and seen_callers[0].startswith("probe-")


def test_probe_keeps_handoffs_and_reports_typed_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe never consumes a real caller's pending handoff, and a typed
    message it sends is reported back like a spoken turn."""
    server = VoiceServer(enable_browser_transport=True)
    handoffs: list[str | None] = []

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        handoffs.append(handoff_id)
        return "You are Bob."

    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "probe question"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    websocket.query_params = {"probe": "1", "handoff_id": "real-pending-handoff"}
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))

    assert handoffs == [None]
    sent = [json.loads(m) for m in websocket.text_messages]
    assert {"type": "transcript", "role": "user", "text": "probe question"} in sent


def test_conversation_bound_call_end_is_not_promoted_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turns were posted live to the real conversation; the end-of-call
    promotion (keyed by caller id, i.e. webui:<id>) must not repost them."""
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"

    async def _fetch(*args, **kwargs):
        return ConversationContext(instructions=None, workspace=None)

    ended: list[dict] = []

    async def _on_call_end(caller_id, source, transcript, metadata, **kwargs):
        ended.append(metadata)

    callers: list[str | None] = []

    async def _build(*, caller_id: str | None, handoff_id: str | None) -> str:
        callers.append(caller_id)
        return "You are Bob."

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_on_call_end", _on_call_end)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    bridges = []

    class RecordingBridge(_DummyToolBridge):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            bridges.append((self, kwargs))

    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", RecordingBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    bridge, bridge_kwargs = bridges[0]
    assert bridge_kwargs["on_tool_calls_changed"].__self__.tool_calls.__self__ is bridge
    assert ended and ended[0].get("transcript_posted_live") == "1"
    # The conversation already holds the earlier calls' turns: no resume.
    assert callers == [None]

    posted: list[str] = []
    monkeypatch.setattr(
        "gptme_voice.realtime.server.urllib.request.urlopen",
        lambda *a, **k: posted.append("posted"),
    )
    server._promote_transcript_to_gptme(
        "webui:conv-1",
        [TranscriptTurn(role="user", text="hi")],
        {"call_sid": "x", "transcript_posted_live": "1"},
    )
    assert posted == []


@pytest.mark.parametrize("outcome", ["ok", "error", "cancelled"])
def test_bound_call_posts_tool_completion_after_hangup(monkeypatch, outcome) -> None:
    """Use the browser's real bridge/sink wiring and teardown order."""
    import httpx
    from gptme_voice.realtime import conversation_link
    from gptme_voice.realtime.conversation_link import ConversationContext
    from gptme_voice.realtime.tool_bridge import GptmeToolBridge

    async def run() -> None:
        posts: asyncio.Queue = asyncio.Queue()
        release = asyncio.Event()
        client_type = httpx.AsyncClient
        clients = []

        def handler(request):
            posts.put_nowait(json.loads(request.content)["turns"])
            return httpx.Response(200, json={})

        def make_client(**kwargs):
            client = client_type(transport=httpx.MockTransport(handler), **kwargs)
            clients.append(client)
            return client

        async def fetch(*args, **kwargs):
            return ConversationContext(instructions=None, workspace=None)

        async def instructions(**kwargs):
            return "You are Bob."

        async def end(*args, **kwargs):
            pass

        async def dispatch(self, name, arguments):
            assert (name, arguments) == ("look", {"prompt": "Who?"})
            await release.wait()
            if outcome == "error":
                raise RuntimeError("tool failed")
            return {"status": "ok"}

        class Provider(_FakeRealtimeClient):
            async def connect(self):
                self.task = asyncio.create_task(
                    self.on_function_call("look", {"prompt": "Who?"})
                )
                first = await asyncio.wait_for(posts.get(), timeout=3)
                assert first[0]["tool_call"]["status"] == "in_progress"

            async def disconnect(self, **kwargs):
                # Simulate the documented survivor of the cancellation grace.
                assert not self.task.done()

        server = VoiceServer(enable_browser_transport=True)
        server.browser_secret = "s3cret"
        server.gptme_server_url = "http://server"
        server.gptme_server_key = "k"
        provider = Provider()
        websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
        websocket.query_params = {"conversation_id": "conv-1"}
        websocket.headers = {"x-gptme-voice-secret": "s3cret"}
        websocket.client = None
        monkeypatch.setattr(conversation_link.httpx, "AsyncClient", make_client)
        monkeypatch.setattr(
            "gptme_voice.realtime.server.fetch_conversation_context", fetch
        )
        monkeypatch.setattr(server, "_build_session_instructions", instructions)
        monkeypatch.setattr(server, "_on_call_end", end)
        monkeypatch.setattr(server, "_make_client", lambda *a, **k: provider)
        monkeypatch.setattr(GptmeToolBridge, "_dispatch_function_call", dispatch)
        try:
            await server.handle_browser_websocket(websocket)
            assert all(c.is_closed for c in clients)
            if outcome == "cancelled":
                provider.task.cancel()
            else:
                release.set()
            await asyncio.gather(provider.task, return_exceptions=True)
            final = await asyncio.wait_for(posts.get(), timeout=1)
            assert final[0]["tool_call"]["status"] == outcome
            assert final[0]["turn_id"].endswith(":tool:0")
            # POST cleanup runs just after MockTransport returns the response.
            await asyncio.sleep(0)
            assert len(clients) == 2 and all(c.is_closed for c in clients)
        finally:
            provider.task.cancel()
            await asyncio.gather(provider.task, return_exceptions=True)

    asyncio.run(run())


def test_teardown_survives_a_failing_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the provider disconnect raises (e.g. a late callback on the closed
    browser socket), the call is still recorded."""
    server = VoiceServer(enable_browser_transport=True)

    class _BrokenDisconnect(_FakeRealtimeClient):
        async def disconnect(self, **kwargs: object) -> None:
            raise RuntimeError("Cannot call send once a close message has been sent")

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    seen = _run_browser_call(monkeypatch, server, websocket, _BrokenDisconnect())
    assert seen.get("caller_id") == "local"


def test_browser_clear_on_a_closed_socket_is_harmless() -> None:
    server = VoiceServer(enable_browser_transport=True)

    class _Closed:
        async def send_text(self, _message: str) -> None:
            raise RuntimeError("Cannot call send once a close message has been sent")

    asyncio.run(server._send_browser_clear(_Closed()))  # does not raise


def test_conversation_in_another_workspace_gets_no_workspace_search_or_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """workspace_search covers the server's workspace; a call bound to another
    workspace must not search (and leak) it."""
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path / "a"))
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"
    sentinel_rag = object()
    monkeypatch.setattr(server, "_rag_for_websocket", lambda *a, **k: sentinel_rag)

    async def _fetch(*args, **kwargs):
        return ConversationContext(instructions=None, workspace=str(tmp_path / "b"))

    bridges: list[dict] = []

    class _RecordingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs) -> None:
            bridges.append(kwargs)

    built: list[dict] = []

    async def _build(**kwargs) -> str:
        built.append(kwargs)
        return "You are Bob."

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _RecordingBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    assert bridges[0]["rag"] is None
    assert bridges[0]["workspace"] == str(tmp_path / "b")
    # Nor the server workspace's activity digest / call history.
    assert built[0].get("workspace_context") is False


def test_bootstrap_without_workspace_context_skips_digest_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = VoiceServer(enable_browser_transport=True)
    monkeypatch.setattr(
        "gptme_voice.realtime.server._load_voice_digest", lambda _ws: "DIGEST-A"
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.server.load_callback_history_index", lambda _ws: "CALLS-A"
    )

    async def _run(workspace_context: bool) -> str:
        return await server._build_session_instructions(
            caller_id=None, workspace_context=workspace_context
        )

    with_ctx = asyncio.run(_run(True))
    without = asyncio.run(_run(False))
    assert "DIGEST-A" in with_ctx and "CALLS-A" in with_ctx
    assert "DIGEST-A" not in without and "CALLS-A" not in without


def test_typed_turn_is_recorded_before_its_answer_and_survives_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The typed turn is recorded when the provider has it: before an answer
    that streams in during the acknowledgement wait, and even if teardown
    cancels that wait."""
    monkeypatch.setattr("gptme_voice.realtime.server._TYPED_DRAIN_TIMEOUT_SECONDS", 0.1)
    server = VoiceServer(enable_browser_transport=True)
    callbacks: dict = {}

    class _AnswersDuringAck(_FakeRealtimeClient):
        async def send_typed_message(
            self, text: str, before_reply=None, on_delivered=None
        ) -> bool:
            on_delivered()
            await callbacks["on_ai_transcript"]("the answer")
            await asyncio.sleep(10)  # stuck waiting for response.created
            return False

    client = _AnswersDuringAck()

    def _make(_cfg, **kwargs):
        callbacks.update(kwargs)
        return client

    seen: dict = {}

    async def _on_call_end(caller_id, source, transcript, *args, **kwargs):
        seen["transcript"] = list(transcript)

    async def _build(**_kwargs) -> str:
        return "You are Bob."

    websocket = _DummyBrowserWebSocket(
        [
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "text", "text": "the question"}),
            },
            {"type": "websocket.disconnect"},
        ]
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", _make)
    monkeypatch.setattr(server, "_on_call_end", _on_call_end)
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)

    asyncio.run(server.handle_browser_websocket(websocket))
    assert [(t.role, t.text) for t in seen["transcript"]] == [
        ("user", "the question"),
        ("assistant", "the answer"),
    ]


def test_unknown_conversation_workspace_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Config unreadable: the workspace is unknown, not assumed to be the
    server's, so no digest/history/workspace_search from the server's."""
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"
    monkeypatch.setattr(server, "_rag_for_websocket", lambda *a, **k: object())

    async def _fetch(*args, **kwargs):
        return ConversationContext(
            instructions=None, workspace=None, workspace_known=False
        )

    built: list[dict] = []
    bridges: list[dict] = []

    async def _build(**kwargs) -> str:
        built.append(kwargs)
        return "You are Bob."

    class _RecordingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs) -> None:
            bridges.append(kwargs)

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _RecordingBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    assert built[0].get("workspace_context") is False
    assert bridges[0]["rag"] is None
    # Lookups get an empty private directory, not the server's workspace,
    # and the default prompt rather than the server workspace's project files.
    tools_dir = bridges[0]["workspace"]
    assert tools_dir != str(tmp_path) and "gptme-voice-unknown-ws-" in tools_dir
    assert not Path(tools_dir).exists()  # cleaned up at the end of the call
    assert built[0]["base_instructions"] == server._base_instructions(None)


def test_call_about_another_workspace_gets_that_workspaces_project_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gptme_voice.realtime.conversation_link import ConversationContext

    for name in ("a", "b"):
        ws = tmp_path / name
        ws.mkdir()
        (ws / "gptme.toml").write_text('files = ["ABOUT.md"]\n')
        (ws / "ABOUT.md").write_text(f"PROJECT-{name.upper()}-SECRET\n")
    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path / "a"))
    assert "PROJECT-A-SECRET" in server._instructions
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"

    async def _fetch(*args, **kwargs):
        return ConversationContext(instructions=None, workspace=str(tmp_path / "b"))

    built: list[dict] = []

    async def _build(**kwargs) -> str:
        built.append(kwargs)
        return "x"

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))

    base = built[0]["base_instructions"]
    assert "PROJECT-B-SECRET" in base and "PROJECT-A-SECRET" not in base


def test_probe_reporting_sends_transcript_and_tool_events() -> None:
    from gptme_voice.realtime.server import _probe_reporting

    sent: list[dict] = []
    ai_turns: list[str] = []
    user_turns: list[str] = []
    injected: list[str] = []

    class _Socket:
        async def send_text(self, message: str) -> None:
            sent.append(json.loads(message))

    async def _on_ai(text: str) -> None:
        ai_turns.append(text)

    def _on_user(text: str, item_id: str | None = None) -> None:
        user_turns.append(text)

    async def _inject(text: str) -> None:
        injected.append(text)

    async def _exercise() -> None:
        ai, user, wrap_result = _probe_reporting(_Socket(), _on_ai, _on_user)
        user("what time is it")
        await ai("Checking.")
        await wrap_result(_inject)("It is noon.")
        await asyncio.sleep(0)

    asyncio.run(_exercise())
    assert ai_turns == ["Checking."] and user_turns == ["what time is it"]
    assert injected == ["It is noon."]
    assert {"type": "transcript", "role": "assistant", "text": "Checking."} in sent
    assert {"type": "transcript", "role": "user", "text": "what time is it"} in sent
    assert {"type": "tool_result", "text": "It is noon."} in sent


def test_browser_websocket_requires_sidecar_secret_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As gptme-server's sidecar, /voice only accepts the server's tunnel."""
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"

    class _SecretSocket(_DummyBrowserWebSocket):
        def __init__(self, secret: str | None) -> None:
            super().__init__([{"type": "websocket.disconnect"}])
            self.headers = {"x-gptme-voice-secret": secret} if secret else {}
            self.close_code: int | None = None
            self.client = None

        async def close(self, code: int = 1000) -> None:
            self.close_code = code

    for bad in (None, "wrong"):
        sock = _SecretSocket(bad)
        asyncio.run(server.handle_browser_websocket(sock))
        assert sock.close_code == 1008
        assert not sock.accepted

    good = _SecretSocket("s3cret")
    _run_browser_call(monkeypatch, server, good, _FakeRealtimeClient())
    assert good.accepted


def test_sidecar_secret_check_handles_non_ascii_and_missing_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    for headers in ({"x-gptme-voice-secret": "s\u00e9cret"}, None):
        websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
        if headers is not None:
            websocket.headers = headers
        closed: list[int] = []

        async def _close(code: int = 1000) -> None:
            closed.append(code)

        websocket.close = _close
        asyncio.run(server.handle_browser_websocket(websocket))  # no TypeError
        assert closed == [1008] and websocket.accepted is False


def test_speech_completion_after_a_typed_turn_updates_the_partial() -> None:
    """Typing while a speech partial is last: the later completion of that
    speech still updates the partial in place instead of adding a duplicate."""
    from gptme_voice.realtime.server import _append_transcript_turn

    transcript: list[TranscriptTurn] = []
    _append_transcript_turn(transcript, "user", "Hello, use", item_id="speech-1")
    _append_transcript_turn(
        transcript, "user", "stop", item_id="typed-1", allow_continuation=False
    )
    _append_transcript_turn(
        transcript, "user", "Hello, use the other file", item_id="speech-1"
    )
    assert [(t.text, t.item_id) for t in transcript] == [
        ("Hello, use the other file", "speech-1"),
        ("stop", "typed-1"),
    ]


def test_unloaded_conversation_gets_no_transcript_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"

    async def _fetch(*args, **kwargs):
        return ConversationContext(
            instructions=None, workspace=None, workspace_known=False, loaded=False
        )

    sinks: list[object] = []

    class _NoSink:
        def __init__(self, *args, **kwargs) -> None:
            sinks.append(self)

    async def _build(**_kwargs) -> str:
        return "x"

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "missing"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr("gptme_voice.realtime.server.LiveTranscriptSink", _NoSink)
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    assert sinks == []


def test_non_object_json_frames_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """`null`, `[]`, `1`, `"commit"`: ignored like malformed JSON, call goes on."""
    server = VoiceServer(enable_browser_transport=True)
    frames = [
        {"type": "websocket.receive", "text": text}
        for text in ("null", "[]", "1", '"commit"')
    ]
    frames.append(
        {
            "type": "websocket.receive",
            "text": json.dumps({"type": "text", "text": "hi"}),
        }
    )
    frames.append({"type": "websocket.disconnect"})
    fake_client = _FakeRealtimeClient()
    seen = _run_browser_call(
        monkeypatch, server, _DummyBrowserWebSocket(frames), fake_client
    )
    assert fake_client.sent_typed == ["hi"]
    assert [(t.role, t.text) for t in seen["transcript"]] == [("user", "hi")]


def test_call_about_another_workspace_leaves_no_call_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path / "a"))
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"
    (tmp_path / "b").mkdir()

    async def _fetch(*args, **kwargs):
        return ConversationContext(instructions=None, workspace=str(tmp_path / "b"))

    ended: list[str] = []

    async def _on_call_end(caller_id, *args, **kwargs):
        ended.append(caller_id)

    async def _build(**_kwargs) -> str:
        return "x"

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_on_call_end", _on_call_end)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))
    assert ended == []
    assert server._pending_call_groups == {}


@pytest.mark.parametrize(
    ("mode", "expect_runner"),
    [(None, True), ("conversation", True), ("subagent", False)],
)
def test_conversation_bound_call_runs_lookups_in_the_conversation(
    monkeypatch: pytest.MonkeyPatch, mode: str | None, expect_runner: bool
) -> None:
    from gptme_voice.realtime.conversation_link import (
        ConversationContext,
        ConversationLookup,
    )

    if mode is None:
        monkeypatch.delenv("GPTME_VOICE_LOOKUP_MODE", raising=False)
    else:
        monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", mode)
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"

    async def _fetch(*args, **kwargs):
        return ConversationContext(instructions=None, workspace=None)

    bridges: list[dict] = []

    class _RecordingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs) -> None:
            bridges.append(kwargs)

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        return "You are Bob."

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _RecordingBridge)
    asyncio.run(server.handle_browser_websocket(websocket))

    runner = bridges[0]["lookup_runner"]
    if expect_runner:
        assert isinstance(runner, ConversationLookup)
        assert runner._conversation_id == "conv-1"
    else:
        assert runner is None


class _BoomBrowserWebSocket(_DummyBrowserWebSocket):
    async def receive(self) -> dict[str, object]:
        raise RuntimeError("boom")


class _BoomPeerWebSocket(_PeerWebSocket):
    def iter_text(self):
        async def _gen():
            raise RuntimeError("boom")
            yield ""  # pragma: no cover

        return _gen()


def test_browser_probe_call_does_not_swallow_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe branch of the teardown must not discard an error in flight."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _BoomBrowserWebSocket([])
    websocket.query_params = {"probe": "1"}
    with pytest.raises(RuntimeError, match="boom"):
        _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())


def test_local_probe_call_does_not_swallow_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = VoiceServer()
    websocket = _BoomPeerWebSocket("127.0.0.1")
    websocket.query_params = {"probe": "1"}

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        return "You are Bob."

    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", lambda *_a, **_k: _FakeRealtimeClient())
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(server.handle_local_websocket(websocket))


def test_loaded_conversation_starts_new_group_after_deadline(monkeypatch, tmp_path):
    import time

    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
    server.state_dir = tmp_path
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    caller = "webui:conv-1"
    old_record = tmp_path / "old.json"
    server._pending_call_groups[caller] = "old-group"
    server._pending_archive_records[caller] = [old_record]
    server._write_call_group_manifest(
        caller_id=caller,
        call_group_id="old-group",
        record_paths=[old_record],
        closes_at=time.time() - 1,
    )

    async def fetch(*args, **kwargs):
        return ConversationContext(
            instructions=None, workspace=str(tmp_path), loaded=True
        )

    monkeypatch.setattr("gptme_voice.realtime.server.fetch_conversation_context", fetch)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    _run_browser_call(monkeypatch, server, websocket, _FakeRealtimeClient())
    assert server._pending_call_groups[caller] != "old-group"
    assert caller not in server._pending_archive_records


def test_loaded_conversation_cancels_followup_before_provider_connect(
    monkeypatch, tmp_path
):
    from gptme_voice.realtime.conversation_link import ConversationContext

    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
    server.state_dir = tmp_path
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    caller = "webui:conv-1"
    server._pending_call_groups[caller] = "resumed-group"
    server._pending_post_calls[caller] = "previous-unit"
    server._write_call_group_manifest(
        caller_id=caller, call_group_id="resumed-group", record_paths=[]
    )
    import threading

    cancelled = []
    loop_thread = threading.get_ident()

    def cancel(unit):
        assert threading.get_ident() != loop_thread
        cancelled.append(unit)

    monkeypatch.setattr(server, "_cancel_post_call_schedule", cancel)

    async def fetch(*args, **kwargs):
        return ConversationContext(
            instructions=None, workspace=str(tmp_path), loaded=True
        )

    class Client(_FakeRealtimeClient):
        async def connect(self):
            assert cancelled == ["previous-unit"]
            assert caller not in server._pending_post_calls
            await super().connect()

    monkeypatch.setattr("gptme_voice.realtime.server.fetch_conversation_context", fetch)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    _run_browser_call(monkeypatch, server, websocket, Client())
    assert cancelled == ["previous-unit"]


@pytest.mark.parametrize("mode", ["call_scoped", "Call_Scoped", "call_scoped \n"])
def test_call_scoped_resume_routes_to_rejoin_for_any_mode_spelling(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The resume path must use the same mode parsing as the lookup adapter.

    ``call_scoped_enabled()`` strips and lowercases the env value, so a
    ``call_scoped `` line from an env file still installs the call-scoped
    adapter. The browser transport must agree, or a transient drop ends the
    call and closes admission instead of rejoining.
    """
    monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", mode)
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    rejoined: list[str] = []

    async def _rejoin(_server, _websocket, token: str) -> None:
        rejoined.append(token)

    monkeypatch.setattr("gptme_voice.realtime.browser_call._rejoin", _rejoin)
    websocket = _DummyBrowserWebSocket([])
    websocket.query_params = {"resume": "tok-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    asyncio.run(server.handle_browser_websocket(websocket))
    assert rejoined == ["tok-1"]


@pytest.mark.parametrize(
    "conversation,key,probe",
    [
        ("other", "authenticated", False),
        ("operator", "auth-disabled", False),
        ("operator", "authenticated", True),
    ],
)
def test_operator_rejects_unbound_calls(monkeypatch, conversation, key, probe):
    """The operator is never a fallback for other conversations or probes."""
    monkeypatch.setenv(
        "GPTME_VOICE_OPERATOR",
        json.dumps(
            {
                "owner": "Local",
                "conversation": "operator",
                "targets": {"codex:abc": "Amber"},
            }
        ),
    )
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "fixture"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = key
    ws = _PeerWebSocket("127.0.0.1")
    ws.send_text = _DummyBrowserWebSocket([]).send_text
    ws.headers = {"x-gptme-voice-secret": "fixture"}
    ws.query_params = {"conversation_id": conversation}
    if probe:
        ws.query_params["probe"] = "1"
    monkeypatch.setattr(
        server, "_make_client", lambda *_a, **_kw: pytest.fail("unexpected provider")
    )
    asyncio.run(server.handle_browser_websocket(ws))
    assert ws.close_code == 1008


@pytest.mark.parametrize(
    "config",
    ["not-json", "{}", '{"conversation":"c","owner":"me","targets":{"codex:abc":42}}'],
)
def test_operator_invalid_config_closes_explicitly(monkeypatch, config):
    monkeypatch.setenv("GPTME_VOICE_OPERATOR", config)
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "fixture"
    server.gptme_server_key = "authenticated"
    ws = _PeerWebSocket("127.0.0.1")
    ws.send_text = _DummyBrowserWebSocket([]).send_text
    ws.headers = {"x-gptme-voice-secret": "fixture"}
    ws.query_params = {"conversation_id": "c"}
    asyncio.run(server.handle_browser_websocket(ws))
    assert ws.close_code == 1011


def test_plain_browser_call_sends_its_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not only probes: the /browser page shows spoken turns as they happen."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    callbacks: dict = {}

    class _SpeakingClient(_FakeRealtimeClient):
        async def connect(self) -> None:
            await callbacks["on_ai_transcript"]("Hi there")
            callbacks["on_user_transcript"]("hello", None)
            callbacks["on_user_transcript"]("hello again", "item-1")
            await asyncio.sleep(0)

    def _make_client(_cfg, **kw):
        callbacks.update(kw)
        return _SpeakingClient()

    async def _build(*, caller_id: str, handoff_id: str | None) -> str:
        return "You are Bob."

    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", _make_client)
    monkeypatch.setattr(server, "_on_call_end", AsyncMock())
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(websocket))

    sent = [json.loads(m) for m in websocket.text_messages]
    assert {"type": "transcript", "role": "assistant", "text": "Hi there"} in sent
    assert {"type": "transcript", "role": "user", "text": "hello"} in sent
    again = {"type": "transcript", "role": "user", "text": "hello again"}
    assert again | {"id": "item-1"} in sent
    assert not any(m.get("type") == "tool_result" for m in sent)


@pytest.mark.parametrize(
    ("when", "reason"),
    [
        ("connect", "received 3000 (registered) invalid_request_error.invalid_api_key"),
        ("connect", "server rejected WebSocket connection: HTTP 401"),
        ("after_connect", "Incorrect API key provided: sk-secret."),
        ("runtime_error", "Incorrect API key provided: sk-secret."),
        ("runtime_error", "Not connected to OpenAI Realtime API"),
    ],
)
def test_a_refused_key_is_said_on_the_page(
    monkeypatch: pytest.MonkeyPatch, when: str, reason: str
) -> None:
    """OpenAI refuses a wrong key only after the handshake, others during it."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])

    class _RefusedClient(_FakeRealtimeClient):
        on_session_failed = None

        async def connect(self) -> None:
            if when == "runtime_error":
                raise RuntimeError(reason)
            if when == "connect":
                raise ConnectionError(reason)
            await self.on_session_failed(reason)

    expected = (
        pytest.raises(RuntimeError)
        if when == "runtime_error" and "Not connected" not in reason
        else nullcontext()
    )
    with expected:
        _run_browser_call(monkeypatch, server, websocket, _RefusedClient())

    errors = [
        m for m in map(json.loads, websocket.text_messages) if m["type"] == "error"
    ]
    assert len(errors) == 1
    if "Not connected to OpenAI" not in reason:
        assert "refused the API key" in errors[0]["message"]
    assert "sk-secret" not in errors[0]["message"]


def test_a_provider_drop_is_in_the_server_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The page says "the server log says why", so the log at INFO must say it."""
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])

    class _DroppedClient(_FakeRealtimeClient):
        async def connect(self) -> None:
            raise RuntimeError("Not connected to OpenAI Realtime API")

    with caplog.at_level(logging.INFO):
        _run_browser_call(monkeypatch, server, websocket, _DroppedClient())

    errors = [
        m for m in map(json.loads, websocket.text_messages) if m["type"] == "error"
    ]
    assert [e["message"] for e in errors] == [
        "The call failed. The server log says why."
    ]
    assert any(
        r.levelno >= logging.INFO and "Not connected to OpenAI" in r.getMessage()
        for r in caplog.records
    )


def test_other_failures_do_not_show_their_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = VoiceServer(enable_browser_transport=True)
    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])

    class _BrokenClient(_FakeRealtimeClient):
        async def connect(self) -> None:
            raise OSError("cannot read /home/me/secret")

    _run_browser_call(monkeypatch, server, websocket, _BrokenClient())
    assert "The call failed" in websocket.text_messages[-1]
    assert "/home/me" not in "".join(websocket.text_messages)

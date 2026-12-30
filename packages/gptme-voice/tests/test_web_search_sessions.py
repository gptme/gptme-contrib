"""Web search is independent of RAG on the real transport call handlers."""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from gptme_voice.realtime.server import (
    RecentCallRecord,
    SessionBootstrap,
    TranscriptTurn,
    VoiceServer,
)

from .test_server import _DummyTwilioWebSocket, _fake_config_env
from .voice_fakes import (
    _DummyBrowserWebSocket,
    _DummyToolBridge,
    _FakeRealtimeClient,
    _PeerWebSocket,
)


@pytest.mark.parametrize(
    "transport", ["local", "browser", "browser-resumable", "twilio", "twilio-prewarm"]
)
@pytest.mark.parametrize("enabled", [True, False])
def test_web_search_without_rag_on_trusted_call_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str, enabled: bool
) -> None:
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1" if enabled else "0")
    from unittest.mock import Mock

    config = Mock()
    config.get_env.return_value = "1" if enabled else "0"
    monkeypatch.setattr("gptme.config.get_config", lambda: config)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    configs = []
    permissions = []

    class CapturingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs):
            permissions.append(kwargs.get("web_search_allowed", False))

    async def exercise():
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            server, "_build_session_instructions", AsyncMock(return_value="Test")
        )
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(return_value=SessionBootstrap("Test")),
        )
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", CapturingBridge
        )
        client = _FakeRealtimeClient()

        def make_client(config, **kwargs):
            configs.append(config)
            for name, value in kwargs.items():
                setattr(client, name, value)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        if transport == "local":
            await server.handle_local_websocket(_PeerWebSocket("127.0.0.1"))
        elif transport in ("browser", "browser-resumable"):
            websocket = _DummyBrowserWebSocket([])
            websocket.client = type("Peer", (), {"host": "127.0.0.1"})()
            if transport == "browser-resumable":
                # The resumable wrapper hides the peer: it must be read first.
                monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", "call_scoped")
                # Nobody reconnects here, so don't sit out the 30 s grace.
                monkeypatch.setattr(
                    "gptme_voice.realtime.resumable.RESUME_GRACE_SECONDS", 0.05
                )
                server.browser_secret = "s3cret"
                websocket.headers = {"x-gptme-voice-secret": "s3cret"}
                websocket.query_params = {"resumable": "1"}
            await server.handle_browser_websocket(websocket)
        else:
            if transport == "twilio-prewarm":
                await server._prewarm_for_inbound(
                    "+15551212", include_web_search=enabled
                )
            token = server._mint_twilio_body_grant("+15551212", "CA123")
            websocket = _DummyTwilioWebSocket(
                [
                    {
                        "event": "start",
                        "start": {
                            "streamSid": "MZ123",
                            "callSid": "CA123",
                            "customParameters": {
                                "from_number": "+15551212",
                                "body_grant": token,
                            },
                        },
                    },
                    {"event": "stop"},
                ]
            )
            await server.handle_twilio_websocket(websocket)
        assert configs
        assert all(
            ("web_search" in [t["name"] for t in cfg.extra_tools]) == enabled
            for cfg in configs
        )
        # The bridge permission is the caller grant alone: the operator switch
        # is applied at advertisement (asserted above) and re-checked at
        # execution, so a disabled switch still reports the caller as permitted.
        # `test_web_search_permission_follows_the_caller_allowlist` pins the
        # other half, that an unauthorized caller reports False.
        assert permissions == [True]
        if transport == "twilio-prewarm":
            assert len(configs) == 1, "Expected the real prewarmed session to be reused"

    asyncio.run(exercise())


def _hermetic_web_search_config(
    monkeypatch: pytest.MonkeyPatch, enabled: bool = True
) -> None:
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1" if enabled else "0")
    config = Mock()
    config.get_env.return_value = "1" if enabled else "0"
    monkeypatch.setattr("gptme.config.get_config", lambda: config)


def test_prewarm_registered_when_it_advertises_nothing_privileged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unsigned allowlisted /incoming still prewarms when web_search defaults on."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})

    class Request:
        headers = {"host": "voice.example"}

        async def form(self):
            return {"From": "+15551212", "CallSid": "CA123"}

    async def exercise():
        server = VoiceServer(workspace=str(tmp_path))
        registered = []
        monkeypatch.setattr(
            server,
            "_register_prewarm_task",
            lambda num, **kw: registered.append((num, kw)),
        )
        response = await server.handle_incoming_call(Request())
        assert response.status_code == 200
        # No body or RAG, and unsigned inbound omits web_search (no grant to
        # dispatch it), so this prewarm advertises no caller-scoped tool.
        assert registered == [
            (
                "+15551212",
                {
                    "include_web_search": False,
                    "load_context": False,
                    "call_sid": "CA123",
                },
            )
        ]

    asyncio.run(exercise())


def test_web_search_permission_follows_the_caller_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unauthorized caller gets neither the tool nor the bridge permission."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1")
    from unittest.mock import Mock

    config = Mock()
    config.get_env.return_value = "1"
    monkeypatch.setattr("gptme.config.get_config", lambda: config)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15559999"})
    configs = []
    permissions = []

    class CapturingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs):
            permissions.append(kwargs.get("web_search_allowed", False))

    async def exercise():
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            server, "_build_session_instructions", AsyncMock(return_value="Test")
        )
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(return_value=SessionBootstrap("Test")),
        )
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", CapturingBridge
        )
        client = _FakeRealtimeClient()

        def make_client(session_config, **kwargs):
            configs.append(session_config)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        websocket = _DummyTwilioWebSocket(
            [
                {
                    "event": "start",
                    "start": {
                        "streamSid": "MZ123",
                        "callSid": "CA123",
                        "customParameters": {"from_number": "+15551212"},
                    },
                },
                {"event": "stop"},
            ]
        )
        await server.handle_twilio_websocket(websocket)

    asyncio.run(exercise())
    assert configs
    assert all(
        "web_search" not in [t["name"] for t in cfg.extra_tools] for cfg in configs
    )
    assert permissions == [False]


def test_unsigned_allowlisted_incoming_does_not_consume_resume_in_prewarm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a grant, a privileged prewarm is withheld so resume stays intact."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})

    class Request:
        headers = {"host": "voice.example"}

        async def form(self):
            return {"From": "+15551212", "CallSid": "CA123"}

    async def exercise():
        server = VoiceServer(workspace=str(tmp_path))
        server.body_adapter = object()  # privileged: unsigned must not prewarm
        server.state_dir = tmp_path / "state"
        server.state_dir.mkdir()
        resume_path = server._save_recent_call(
            RecentCallRecord(
                caller_id="+15551212",
                source="twilio",
                ended_at=1_000.0,
                transcript=[TranscriptTurn(role="user", text="Hello again")],
                metadata={"from_number": "+15551212"},
            )
        )
        registered = []
        monkeypatch.setattr(
            server,
            "_register_prewarm_task",
            lambda num, **kw: registered.append((num, kw)),
        )
        response = await server.handle_incoming_call(Request())
        assert response.status_code == 200
        assert not registered
        assert resume_path.exists()

    asyncio.run(exercise())


def test_unsigned_prewarm_omits_web_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unsigned prewarm must not advertise a tool the stream cannot dispatch."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    configs: list = []

    async def exercise():
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(return_value=SessionBootstrap("Test")),
        )
        client = _FakeRealtimeClient()

        def make_client(config, **kwargs):
            configs.append(config)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        await server._prewarm_for_inbound("+15551212")

    asyncio.run(exercise())
    assert configs
    assert all(
        "web_search" not in [t["name"] for t in cfg.extra_tools] for cfg in configs
    )


def _twilio_start(grant: str | None) -> _DummyTwilioWebSocket:
    params = {"from_number": "+15551212"}
    if grant:
        params["body_grant"] = grant
    return _DummyTwilioWebSocket(
        [
            {
                "event": "start",
                "start": {
                    "streamSid": "MZ123",
                    "callSid": "CA123",
                    "customParameters": params,
                },
            },
            {"event": "stop"},
        ]
    )


def _twilio_start_without_grant() -> _DummyTwilioWebSocket:
    return _twilio_start(None)


@pytest.mark.parametrize("stored", [True, False])
def test_stream_without_grant_never_gets_a_prewarm_that_offers_web_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stored: bool
) -> None:
    """The prewarm's own tool list decides, not a flag a later /incoming rewrote.

    Review of gptme/gptme-contrib#3629: a grantless /incoming set the caller's
    flag to False after a signed one had prepared a web_search session, so a
    grantless start claimed that session with a bridge that refuses the tool.
    ``stored`` covers a prewarm already stored and one still connecting.
    """
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    monkeypatch.setattr(
        "gptme_voice.realtime.web_search.web_search_backend_available", lambda: True
    )
    cold_configs: list = []
    permissions: list = []

    class CapturingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs):
            permissions.append(kwargs.get("web_search_allowed", False))

    async def exercise() -> _FakeRealtimeClient:
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(return_value=SessionBootstrap("Test")),
        )
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", CapturingBridge
        )
        prepared = _FakeRealtimeClient()
        prepared.session_config = server._build_session_config(  # type: ignore[attr-defined]
            "Test", include_body_tools=False, include_web_search=True
        )
        assert "web_search" in [t["name"] for t in prepared.session_config.extra_tools]  # type: ignore[attr-defined]
        # The old side flag, as a later grantless /incoming left it.
        server.__dict__["_prewarm_web_search"] = {"+15551212": False}
        if stored:
            server._prewarm_sessions["+15551212"] = (prepared, time.monotonic())
        else:
            monkeypatch.setattr(
                server, "_claim_prewarm", AsyncMock(return_value=prepared)
            )
        cold = _FakeRealtimeClient()

        def make_client(config, **kwargs):
            cold_configs.append(config)
            return cold

        monkeypatch.setattr(server, "_make_client", make_client)
        await server.handle_twilio_websocket(_twilio_start_without_grant())
        return prepared

    prepared = asyncio.run(exercise())
    assert prepared.activate_session_count == 0, "the web_search prewarm was used"
    assert cold_configs, "expected a cold session"
    assert all(
        "web_search" not in [t["name"] for t in cfg.extra_tools] for cfg in cold_configs
    )
    assert permissions == [False]


def _save_resume_record(server: VoiceServer, tmp_path: Path) -> Path:
    server.state_dir = tmp_path / "state"
    return server._save_recent_call(
        RecentCallRecord(
            caller_id="+15551212",
            source="twilio",
            ended_at=time.time(),
            transcript=[TranscriptTurn(role="user", text="Hello again")],
            metadata={"from_number": "+15551212"},
        )
    )


@pytest.mark.parametrize("prewarm", ["connecting", "stored", "switched-off"])
def test_refused_prewarm_leaves_the_resume_record_for_the_cold_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prewarm: str
) -> None:
    """gptme/gptme-contrib#3876: a refused prewarm must not cost the resume.

    The record used to be consumed when the prewarm connected, so a stream that
    could not use that session started cold and greeted the caller afresh.
    """
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    configs: list = []

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge
        )
        resume_path = _save_resume_record(server, tmp_path)
        connecting = asyncio.Event()
        may_connect = asyncio.Event()

        class SlowClient(_FakeRealtimeClient):
            async def connect(self) -> None:
                connecting.set()
                await may_connect.wait()
                await super().connect()

        clients = [SlowClient(), _FakeRealtimeClient()]

        def make_client(config, **kwargs):
            client = clients[len(configs)]
            client.session_config = config  # type: ignore[attr-defined]
            configs.append(config)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        server._register_prewarm_task("+15551212", include_web_search=True)
        task = server._prewarm_tasks["+15551212"]
        await connecting.wait()
        websocket = _twilio_start_without_grant()
        if prewarm == "connecting":
            # The stream is already waiting for the session when it connects.
            asyncio.get_running_loop().call_later(0.05, may_connect.set)
        else:
            may_connect.set()
            await task
            assert "+15551212" in server._prewarm_sessions
        if prewarm == "switched-off":
            _hermetic_web_search_config(monkeypatch, enabled=False)
            websocket = _twilio_start(
                server._mint_twilio_body_grant("+15551212", "CA123")
            )
        assert resume_path.exists()
        await server.handle_twilio_websocket(websocket)
        assert clients[0].activate_session_count == 0, "refused prewarm was used"
        assert not resume_path.exists(), "the cold start consumes the record"

    asyncio.run(exercise())
    assert len(configs) == 2, "expected a cold session after the refused prewarm"
    assert "Hello again" in configs[1].instructions
    assert not configs[1].initial_response_instructions


def test_accepted_prewarm_consumes_the_resume_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record is kept until a stream takes the session, then consumed once."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    configs: list = []

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge
        )
        resume_path = _save_resume_record(server, tmp_path)
        client = _FakeRealtimeClient()

        def make_client(config, **kwargs):
            client.session_config = config  # type: ignore[attr-defined]
            configs.append(config)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        await server._prewarm_for_inbound("+15551212", include_web_search=True)
        assert resume_path.exists(), "nobody has taken the prewarm yet"
        await server.handle_twilio_websocket(
            _twilio_start(server._mint_twilio_body_grant("+15551212", "CA123"))
        )
        assert client.activate_session_count == 1
        assert not resume_path.exists()

    asyncio.run(exercise())
    assert len(configs) == 1
    assert "Hello again" in configs[0].instructions


@pytest.mark.parametrize(("age_at_ring", "consumed"), [(270, True), (290, False)])
def test_post_call_job_is_only_cancelled_inside_the_resume_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, age_at_ring: int, consumed: bool
) -> None:
    """The 300 s window may end between the ring and the stream's start.

    The previous call's post-call job starts when the window ends. From then on
    it must not be stopped, even if this session's prompt resumes that call.
    """
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=False)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    configs: list = []
    cancelled: list = []

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        server.resume_window_seconds = 300
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        monkeypatch.setattr(server, "_cancel_post_call_schedule", cancelled.append)
        monkeypatch.setattr(
            "gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge
        )
        resume_path = _save_resume_record(server, tmp_path)
        server._pending_post_calls["+15551212"] = "post-call-unit"
        client = _FakeRealtimeClient()

        def make_client(config, **kwargs):
            configs.append(config)
            return client

        monkeypatch.setattr(server, "_make_client", make_client)
        real_time, offset = time.time, age_at_ring
        monkeypatch.setattr(time, "time", lambda: real_time() + offset)
        await server._prewarm_for_inbound("+15551212")
        offset += 20
        await server.handle_twilio_websocket(_twilio_start_without_grant())
        assert client.activate_session_count == 1
        assert resume_path.exists() is not consumed

    asyncio.run(exercise())
    assert "Hello again" in configs[0].instructions
    assert cancelled == (["post-call-unit"] if consumed else [])


def test_record_saved_after_the_prewarm_was_built_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An overlapping call may end between the ring and the stream's start."""
    server = VoiceServer(workspace=str(tmp_path))
    cancelled: list = []
    monkeypatch.setattr(server, "_cancel_post_call_schedule", cancelled.append)
    resume_path = _save_resume_record(server, tmp_path)
    server._pending_post_calls["+15551212"] = "post-call-unit"
    record = server._load_recent_call("+15551212")
    assert record is not None

    consumed = asyncio.run(
        server._consume_recent_call("+15551212", as_of=record.ended_at - 5)
    )

    assert consumed is None
    assert resume_path.exists()
    assert server._pending_post_calls == {"+15551212": "post-call-unit"}
    assert cancelled == []


def test_failed_resume_consume_still_closes_the_claimed_prewarm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Once claimed, only the stream handler can close the provider session."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=False)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    closed: list = []

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(server, "_on_call_end", AsyncMock())
        prepared = _FakeRealtimeClient()
        server._prewarm_sessions["+15551212"] = (prepared, time.monotonic())
        monkeypatch.setattr(
            server,
            "_consume_recent_call",
            AsyncMock(side_effect=FileNotFoundError("systemctl")),
        )

        async def disconnect(client) -> None:
            closed.append(client)

        monkeypatch.setattr(server, "_disconnect_realtime_client", disconnect)
        await server.handle_twilio_websocket(_twilio_start_without_grant())
        assert closed == [prepared]

    asyncio.run(exercise())


def test_prewarm_offers_web_search_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prewarm started without the flag never falls back to the caller check."""
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.delenv("GPTME_VOICE_BODY_URL", raising=False)
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})
    monkeypatch.setattr(
        "gptme_voice.realtime.web_search.web_search_backend_available", lambda: True
    )
    configs: list = []

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(return_value=SessionBootstrap("Test")),
        )

        def make_client(config, **kwargs):
            configs.append(config)
            return _FakeRealtimeClient()

        monkeypatch.setattr(server, "_make_client", make_client)
        # A missing per-number flag (popped by another call's claim) used to
        # default to the allowlist check, so this prewarm advertised the tool.
        await server._prewarm_for_inbound("+15551212")
        await server._prewarm_for_inbound("+15551212", include_web_search=True)

    asyncio.run(exercise())
    assert [("web_search" in [t["name"] for t in c.extra_tools]) for c in configs] == [
        False,
        True,
    ]


def test_no_backend_session_advertises_no_web_search(monkeypatch) -> None:
    """No key and no lynx: the tool and its 'skip the subagent' prompt are absent."""
    monkeypatch.setenv("GPTME_VOICE_BODY_URL", "null")
    monkeypatch.setenv("GPTME_VOICE_RAG", "0")
    monkeypatch.setenv("GPTME_VOICE_WEB_SEARCH", "1")
    monkeypatch.setattr(
        "gptme_voice.realtime.web_search.web_search_backend_available", lambda: False
    )
    config = Mock()
    config.get_env.side_effect = (
        lambda name: "1" if name == "GPTME_VOICE_WEB_SEARCH" else None
    )
    monkeypatch.setattr("gptme.config.get_config", lambda: config)
    session = VoiceServer()._build_session_config(
        "You are Bob.", include_body_tools=False, include_web_search=True
    )
    assert [t["name"] for t in session.extra_tools] == []
    assert "WEB SEARCH:" not in session.instructions

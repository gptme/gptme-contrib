"""Web search is independent of RAG on the real transport call handlers."""

import asyncio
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


@pytest.mark.parametrize("transport", ["local", "browser", "twilio", "twilio-prewarm"])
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
        elif transport == "browser":
            websocket = _DummyBrowserWebSocket([])
            websocket.client = type("Peer", (), {"host": "127.0.0.1"})()
            await server.handle_browser_websocket(websocket)
        else:
            if transport == "twilio-prewarm":
                await server._prewarm_for_inbound("+15551212")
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
        monkeypatch.setattr(server, "_register_prewarm_task", registered.append)
        response = await server.handle_incoming_call(Request())
        assert response.status_code == 200
        # No body or RAG, and unsigned inbound omits web_search (no grant to
        # dispatch it), so this prewarm advertises no caller-scoped tool.
        assert registered == ["+15551212"]
        assert server._prewarm_web_search["+15551212"] is False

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
        monkeypatch.setattr(server, "_register_prewarm_task", registered.append)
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
        server._prewarm_web_search["+15551212"] = False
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


def test_stale_eviction_keeps_a_replacement_web_search_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Evicting a stale prewarm must not drop the flag the replacement just set."""
    import time

    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        server._prewarm_sessions["+15551212"] = (
            _FakeRealtimeClient(),
            time.monotonic() - 100,
        )
        server._prewarm_web_search["+15551212"] = False
        server._prewarm_tasks["+15551212"] = object()  # type: ignore[assignment]
        server._evict_stale_prewarms()
        assert server._prewarm_web_search["+15551212"] is False

    asyncio.run(exercise())


def test_failed_prewarm_does_not_drop_a_replacement_web_search_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed older prewarm must leave the replacement's flag in place."""
    _hermetic_web_search_config(monkeypatch, enabled=True)
    _fake_config_env(monkeypatch, {"TWILIO_CALLER_ALLOWLIST": "+15551212"})

    async def exercise() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        server._prewarm_web_search["+15551212"] = False
        replacement = object()
        server._prewarm_tasks["+15551212"] = replacement  # type: ignore[assignment]
        monkeypatch.setattr(
            server,
            "_build_session_bootstrap",
            AsyncMock(side_effect=RuntimeError("connect failed")),
        )
        await server._prewarm_for_inbound("+15551212")
        assert server._prewarm_web_search["+15551212"] is False
        assert server._prewarm_tasks["+15551212"] is replacement

    asyncio.run(exercise())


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

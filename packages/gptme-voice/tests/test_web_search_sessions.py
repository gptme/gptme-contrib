"""Web search is independent of RAG on the real transport call handlers."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from gptme_voice.realtime.server import SessionBootstrap, VoiceServer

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
        assert permissions == [True]
        if transport == "twilio-prewarm":
            assert len(configs) == 1, "Expected the real prewarmed session to be reused"

    asyncio.run(exercise())


def test_unsigned_allowlisted_incoming_does_not_consume_resume_in_prewarm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a grant the stream must use cold bootstrap, leaving resume intact."""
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
        assert not registered

    asyncio.run(exercise())

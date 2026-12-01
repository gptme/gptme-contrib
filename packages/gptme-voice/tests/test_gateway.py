"""Tests for gateway mode: ticket redemption, heartbeat, tenant isolation."""

import asyncio
import json

import httpx
import pytest
from gptme_voice.realtime import gateway as gw
from gptme_voice.realtime.conversation_link import (
    ConversationContext,
    ConversationLookup,
)
from gptme_voice.realtime.server import VoiceServer

from .voice_fakes import _DummyBrowserWebSocket, _DummyToolBridge, _FakeRealtimeClient

_CALL = gw.GatewayCall(
    server_url="https://inst-1.gptme.ai", token="inst-tok", conversation_id="conv-1"
)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_redeem_ticket_posts_the_ticket_with_the_service_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "instanceUrl": "https://inst-1.gptme.ai",
                "instanceToken": "inst-tok",
                "conversationId": "conv-1",
            },
        )

    async def _run() -> gw.GatewayCall:
        async with _client(handler) as c:
            return await gw.redeem_ticket("http://fo/redeem", "svc", "t1", client=c)

    assert asyncio.run(_run()) == _CALL
    assert json.loads(seen[0].content) == {"ticket": "t1"}
    assert seen[0].headers["authorization"] == "Bearer svc"
    assert "inst-tok" not in repr(_CALL)


@pytest.mark.parametrize(
    ("ticket", "status", "body"),
    [
        ("", 200, {}),  # no ticket: never even asked
        ("t1", 403, {}),  # already used or expired
        ("t1", 200, ["not", "an", "object"]),
        ("t1", 200, {"instanceUrl": "https://i", "instanceToken": "x"}),
        (
            "t1",
            200,
            {"instanceUrl": "file:///etc", "instanceToken": "x", "conversationId": "c"},
        ),
        (
            "t1",
            200,
            {"instanceUrl": "https://i", "instanceToken": "", "conversationId": "c"},
        ),
    ],
)
def test_redeem_ticket_rejects(ticket: str, status: int, body: object) -> None:
    async def _run() -> None:
        async with _client(lambda _r: httpx.Response(status, json=body)) as c:
            await gw.redeem_ticket("http://fo/redeem", "svc", ticket, client=c)

    with pytest.raises(gw.TicketRejected):
        asyncio.run(_run())


@pytest.mark.parametrize("revoked", [401, 403, 404])
def test_heartbeat_keeps_going_through_errors_and_ends_on_revocation(
    revoked: int,
) -> None:
    statuses = iter([200, 503, revoked])
    paths: list[str] = []
    ended: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["authorization"] == "Bearer inst-tok"
        return httpx.Response(next(statuses))

    async def _on_revoked() -> None:
        ended.append(True)

    async def _run() -> None:
        async with _client(handler) as c:
            await gw.heartbeat(_CALL, _on_revoked, interval=0, client=c)

    asyncio.run(_run())
    assert ended == [True]
    assert paths == ["/api/v2/conversations/conv-1"] * 3


class _ClosingSocket(_DummyBrowserWebSocket):
    def __init__(self, query: dict[str, str]) -> None:
        super().__init__([{"type": "websocket.disconnect"}])
        self.query_params = query
        self.headers: dict[str, str] = {}
        self.client = None
        self.close_code: int | None = None

    async def close(self, code: int = 1000) -> None:
        self.close_code = code


def _gateway_server(monkeypatch: pytest.MonkeyPatch, tmp_path) -> VoiceServer:
    server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
    server.gateway_redeem_url = "http://fleet-operator/internal/voice/redeem"
    server.gateway_token = "svc"
    # The process's own sidecar config must not leak into a gateway call.
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "local-key"
    return server


def test_gateway_call_binds_only_to_the_redeemed_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Even if an operator set subagent lookups, a gateway never runs them here.
    monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", "subagent")
    server = _gateway_server(monkeypatch, tmp_path)
    redeemed: list[str] = []
    fetched: list[tuple] = []
    built: list[dict] = []
    bridges: list[dict] = []
    ended: list[str] = []
    beats: list[gw.GatewayCall] = []

    async def _redeem(url: str, token: str, ticket: str) -> gw.GatewayCall:
        redeemed.append(ticket)
        return _CALL

    async def _fetch(server_url, api_key, conversation_id):
        fetched.append((server_url, api_key, conversation_id))
        # The instance's workspace path happens to equal ours: still not ours.
        return ConversationContext(instructions=None, workspace=str(tmp_path))

    async def _build(**kwargs) -> str:
        built.append(kwargs)
        return "You are Bob."

    class _RecordingBridge(_DummyToolBridge):
        def __init__(self, *args, **kwargs) -> None:
            bridges.append(kwargs)

    async def _on_call_end(caller_id, *args, **kwargs) -> None:
        ended.append(caller_id)

    def _heartbeat(call, on_revoked):
        beats.append(call)  # recorded when the task is created
        return asyncio.sleep(3600)  # cancelled at call end

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "heartbeat", _heartbeat)
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_on_call_end", _on_call_end)
    monkeypatch.setattr(server, "_make_client", lambda _c, **_k: _FakeRealtimeClient())
    monkeypatch.setattr(
        server,
        "_body_adapter_for_websocket",
        lambda *_a, **_k: pytest.fail("gateway calls get no body tools"),
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _RecordingBridge)

    websocket = _ClosingSocket(
        {
            "ticket": "t1",
            "conversation_id": "someone-elses",
            "caller_id": "operator",
            "handoff_id": "h1",
            "probe": "1",
        }
    )
    asyncio.run(server.handle_browser_websocket(websocket))

    assert websocket.accepted and websocket.close_code is None
    assert redeemed == ["t1"]
    assert fetched == [("https://inst-1.gptme.ai", "inst-tok", "conv-1")]
    # No resume, handoff, digest or call history from this process.
    assert built[0]["caller_id"] is None and built[0]["handoff_id"] is None
    assert built[0]["workspace_context"] is False
    bridge = bridges[0]
    assert isinstance(bridge["lookup_runner"], ConversationLookup)
    assert bridge["lookup_runner"]._conversation_id == "conv-1"
    assert bridge["on_handoff"] is None
    assert bridge["body_adapter"] is None and bridge["rag"] is None
    assert bridge["workspace"] != str(tmp_path)
    assert beats == [_CALL]
    assert ended == []  # no call record in the gateway


@pytest.mark.parametrize("token", ["svc", ""])
def test_gateway_refuses_calls_it_cannot_redeem(
    monkeypatch: pytest.MonkeyPatch, tmp_path, token: str
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)
    server.gateway_token = token

    async def _redeem(*_a) -> gw.GatewayCall:
        raise gw.TicketRejected("used")

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    websocket = _ClosingSocket({"ticket": "t1"})
    asyncio.run(server.handle_browser_websocket(websocket))
    assert not websocket.accepted
    assert websocket.close_code == (1008 if token else 1011)


def test_gateway_ends_the_call_when_the_conversation_cannot_be_loaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)

    async def _redeem(*_a) -> gw.GatewayCall:
        return _CALL

    async def _fetch(*_a, **_k):
        return ConversationContext(
            instructions=None, workspace=None, workspace_known=False, loaded=False
        )

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda *_a, **_k: pytest.fail("no provider session without a conversation"),
    )
    websocket = _ClosingSocket({"ticket": "t1"})
    asyncio.run(server.handle_browser_websocket(websocket))
    assert websocket.close_code == 1011

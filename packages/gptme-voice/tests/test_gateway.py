"""Tests for gateway mode: ticket redemption, heartbeat, tenant isolation."""

import asyncio
import dataclasses
import hashlib
import json
from unittest.mock import patch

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

    assert asyncio.run(_run()) == dataclasses.replace(
        _CALL, call_id=gw.call_id_for_ticket("t1")
    )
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


@pytest.mark.parametrize("lookup_mode", ["subagent", "call_scoped"])
def test_gateway_call_binds_only_to_the_redeemed_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path, lookup_mode: str
) -> None:
    # Even if an operator set subprocess or call-scoped lookups, a gateway
    # never runs them here and never writes companion receipts.
    monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", lookup_mode)
    server = _gateway_server(monkeypatch, tmp_path)
    redeemed: list[str] = []
    fetched: list[tuple] = []
    built: list[dict] = []
    bridges: list[dict] = []
    ended: list[str] = []
    beats: list[gw.GatewayCall] = []

    async def _redeem(
        url: str, token: str, ticket: str, *, require_call_id: bool
    ) -> gw.GatewayCall:
        assert require_call_id is False  # no usage URL configured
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

    async def _redeem(*_a, **_k) -> gw.GatewayCall:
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

    async def _redeem(*_a, **_k) -> gw.GatewayCall:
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


_USAGE_CALL = gw.GatewayCall(
    server_url="https://inst-1.gptme.ai",
    token="inst-tok",
    conversation_id="conv-1",
    call_id="call-1",
)
_GA_USAGE = {
    "total_tokens": 160,
    "input_tokens": 100,
    "output_tokens": 60,
    "input_token_details": {"text_tokens": 30, "audio_tokens": 70, "cached_tokens": 20},
    "output_token_details": {"text_tokens": 10, "audio_tokens": 50},
}


def test_redeem_requires_a_call_id_when_usage_is_reported() -> None:
    body = {"instanceUrl": "https://i", "instanceToken": "x", "conversationId": "c"}

    async def _run(data: dict, require: bool) -> gw.GatewayCall:
        async with _client(lambda _r: httpx.Response(200, json=data)) as c:
            return await gw.redeem_ticket(
                "http://fo/redeem", "svc", "t1", require_call_id=require, client=c
            )

    t1_id = gw.call_id_for_ticket("t1")
    with pytest.raises(gw.TicketRejected):
        asyncio.run(_run(body, True))
    assert asyncio.run(_run({**body, "callId": t1_id}, True)).call_id == t1_id
    # Without usage reporting the call still carries the derived id.
    assert asyncio.run(_run(body, False)).call_id == t1_id
    with pytest.raises(gw.TicketRejected) as mismatch:
        asyncio.run(_run({**body, "callId": "call-9"}, False))
    assert mismatch.value.call_id == t1_id  # redeem succeeded: release it
    assert asyncio.run(_run({**body, "callId": None}, False)).call_id == t1_id
    for garbled in (42, "", ["x"]):  # present but not the derived id
        with pytest.raises(gw.TicketRejected) as bad:
            asyncio.run(_run({**body, "callId": garbled}, False))
        assert bad.value.call_id == t1_id


def test_call_id_is_the_sha256_of_the_ticket_hex_string() -> None:
    ticket = "9f" * 32
    assert gw.call_id_for_ticket(ticket) == hashlib.sha256(ticket.encode()).hexdigest()
    assert (
        gw.call_id_for_ticket(ticket)
        != hashlib.sha256(bytes.fromhex(ticket)).hexdigest()
    )


@pytest.mark.parametrize(
    ("response", "released"),
    [
        (httpx.Response(403), False),  # refused: nothing was admitted
        (httpx.Response(404), False),
        (httpx.Response(408), True),  # timed out after admission is possible
        (httpx.Response(429), True),  # throttled response is not a ticket refusal
        (httpx.Response(503), True),  # may have committed before failing
        (httpx.Response(200, content=b"not json"), True),
        (httpx.Response(200, json={"instanceUrl": "https://i"}), True),
        (httpx.ReadTimeout("slow"), True),
    ],
)
def test_redeem_failure_names_the_call_to_release_only_if_it_may_be_admitted(
    response: httpx.Response | Exception, released: bool
) -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        if isinstance(response, Exception):
            raise response
        return response

    async def _run() -> None:
        async with _client(handler) as c:
            await gw.redeem_ticket("http://fo/redeem", "svc", "t1", client=c)

    with pytest.raises(gw.TicketRejected) as rejected:
        asyncio.run(_run())
    assert rejected.value.call_id == (gw.call_id_for_ticket("t1") if released else None)


def test_end_url_defaults_to_the_usage_sibling() -> None:
    usage = "http://fleet-operator:8080/internal/voice/usage"
    assert gw.end_url_for("", usage) == "http://fleet-operator:8080/internal/voice/end"
    assert gw.end_url_for("http://x/end", usage) == "http://x/end"
    assert gw.end_url_for("", "http://x/bill") == ""
    assert gw.end_url_for("", "") == ""


def _report_end(handler, **kwargs) -> bool:
    async def _run() -> bool:
        async with _client(handler) as c:
            return await gw.report_call_end(
                "http://fo/end", "svc", "call-1", client=c, retry_delay=0, **kwargs
            )

    return asyncio.run(_run())


def test_report_call_end_retries_5xx_and_transport_errors_until_a_200() -> None:
    seen: list[httpx.Request] = []
    answers: list[httpx.Response | Exception] = [
        httpx.Response(503),
        httpx.ConnectError("down"),
        httpx.Response(429),
        httpx.Response(200, json={"status": "cancelled"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert _report_end(handler) is True
    assert len(seen) == 4
    assert all(json.loads(r.content) == {"callId": "call-1"} for r in seen)
    assert seen[0].headers["authorization"] == "Bearer svc"


def test_report_call_end_stops_on_a_refusal() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404)

    assert _report_end(handler) is False
    assert len(seen) == 1


def test_report_call_end_gives_up_after_its_retry_window() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(502)

    assert _report_end(handler, retry_for=0) is False
    assert len(seen) == 1


def test_report_call_end_gives_up_when_the_loop_clock_stands_still() -> None:
    """uvloop caches its time per tick, and importing mavsdk installs uvloop."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        # Ends the test instead of hanging it if the closed window is ignored.
        return httpx.Response(502 if len(seen) < 5 else 200)

    async def _run() -> bool:
        running = asyncio.get_running_loop()
        now = running.time()
        with patch.object(running, "time", lambda: now):
            async with _client(handler) as c:
                return await gw.report_call_end(
                    "http://fo/end",
                    "svc",
                    "call-1",
                    client=c,
                    retry_delay=0,
                    retry_for=0,
                )

    loop = asyncio.SelectorEventLoop()
    try:
        assert loop.run_until_complete(_run()) is False
    finally:
        loop.close()
    assert len(seen) == 1


@pytest.mark.parametrize(
    "outcome", ["conversation_unloaded", "setup_failed", "redeem_timeout"]
)
def test_gateway_releases_the_call_however_it_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path, outcome: str
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)
    server.gateway_usage_url = "http://fleet-operator/internal/voice/usage"
    server.gateway_end_url = "http://fleet-operator/internal/voice/end"
    call = dataclasses.replace(_USAGE_CALL, call_id=gw.call_id_for_ticket("t1"))
    released: list[tuple[str, str, str]] = []

    async def _redeem(*_a, **_k) -> gw.GatewayCall:
        if outcome == "redeem_timeout":
            raise gw.TicketRejected("redeem failed", call_id=call.call_id)
        return call

    async def _fetch(*_a, **_k):
        if outcome == "setup_failed":
            raise ConnectionError("instance unreachable")
        return ConversationContext(
            instructions=None, workspace=None, workspace_known=False, loaded=False
        )

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "schedule_call_end", lambda *a: released.append(a))
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(
        server,
        "_make_client",
        lambda *_a, **_k: pytest.fail("no provider session for this call"),
    )
    asyncio.run(server.handle_browser_websocket(_ClosingSocket({"ticket": "t1"})))
    assert released == [(server.gateway_end_url, "svc", call.call_id)]


@pytest.mark.parametrize(
    "failure", ["cancelled", "invalid_url", "http_408", "http_429"]
)
@pytest.mark.parametrize("billed", [False, True])
def test_gateway_releases_when_redemption_is_interrupted_or_unusable(
    monkeypatch: pytest.MonkeyPatch, tmp_path, failure: str, billed: bool
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)
    server.gateway_usage_url = (
        "http://fleet-operator/internal/voice/usage" if billed else ""
    )
    server.gateway_end_url = "http://fleet-operator/internal/voice/end"
    ticket = "9f" * 32
    call_id = gw.call_id_for_ticket(ticket)
    released: list[tuple] = []
    real_redeem = gw.redeem_ticket
    websocket = _ClosingSocket({"ticket": ticket})

    async def _run() -> None:
        admitted = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            assert request.url == server.gateway_redeem_url
            assert json.loads(request.content) == {"ticket": ticket}
            assert request.headers["authorization"] == "Bearer svc"
            # Admission has happened, but the response may not arrive intact.
            admitted.set()
            if failure == "cancelled":
                await asyncio.Event().wait()
            if failure.startswith("http_"):
                return httpx.Response(int(failure.removeprefix("http_")))
            return httpx.Response(
                200,
                json={
                    "instanceUrl": "https://[",
                    "instanceToken": "x",
                    "conversationId": "c",
                    "callId": call_id,
                },
            )

        async with _client(handler) as client:

            async def redeem(*args, **kwargs):
                return await real_redeem(*args, **kwargs, client=client)

            monkeypatch.setattr(gw, "redeem_ticket", redeem)
            monkeypatch.setattr(gw, "schedule_call_end", lambda *a: released.append(a))
            task = asyncio.create_task(server.handle_browser_websocket(websocket))
            await asyncio.wait_for(admitted.wait(), timeout=1)
            if failure == "cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
                assert websocket.close_code == 1008

    asyncio.run(_run())
    assert not websocket.accepted
    assert released == [(server.gateway_end_url, "svc", call_id)]


def test_gateway_does_not_release_a_refused_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)
    server.gateway_end_url = "http://fleet-operator/internal/voice/end"
    released: list[tuple] = []

    async def _redeem(*_a, **_k) -> gw.GatewayCall:
        raise gw.TicketRejected("redeem refused: HTTP 403")

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "schedule_call_end", lambda *a: released.append(a))
    asyncio.run(server.handle_browser_websocket(_ClosingSocket({"ticket": "t1"})))
    assert released == []


def test_schedule_call_end_dedupes_and_caps_pending_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redeem outage turns every arbitrary ?ticket= into a release: bound it."""
    started: list[str] = []

    async def _run() -> None:
        gate = asyncio.Event()

        async def _report(url: str, token: str, call_id: str, **_k) -> bool:
            started.append(call_id)
            await gate.wait()
            return True

        monkeypatch.setattr(gw, "report_call_end", _report)
        monkeypatch.setattr(gw, "MAX_PENDING_ENDS", 3)
        gw._pending_ends.clear()
        for cid in ["a", "a", "b", "c", "d", "e"]:
            gw.schedule_call_end("http://op/end", "svc", cid)
        await asyncio.sleep(0)
        assert sorted(gw._pending_ends) == ["a", "b", "c"]  # "a" once; d, e dropped
        assert sorted(started) == ["a", "b", "c"]
        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert gw._pending_ends == {}
        gw.schedule_call_end("http://op/end", "svc", "d")  # capacity is back
        assert list(gw._pending_ends) == ["d"]
        gate.set()
        await asyncio.sleep(0)

    asyncio.run(_run())


def test_usage_counts_splits_audio_and_text_and_tolerates_totals_only() -> None:
    assert gw.usage_counts(_GA_USAGE) == {
        "input_tokens": 100,
        "output_tokens": 60,
        "input_text_tokens": 30,
        "input_audio_tokens": 70,
        "input_cached_tokens": 20,
        "output_text_tokens": 10,
        "output_audio_tokens": 50,
    }
    totals = gw.usage_counts(
        {"input_tokens": 5, "output_tokens": True, "input_token_details": "x"}
    )
    assert totals["input_tokens"] == 5
    assert all(v == 0 for k, v in totals.items() if k != "input_tokens")


def _run_reporter(
    statuses: list, responses: list[dict]
) -> tuple[list[dict], list[httpx.Request], list[str]]:
    """Feed *responses* through a reporter whose endpoint answers *statuses*."""
    replies = iter(statuses)
    seen: list[httpx.Request] = []
    ended: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply if isinstance(reply, tuple) else (reply, None)
        return httpx.Response(status, json=body)

    async def _on_end(reason: str) -> None:
        ended.append(reason)

    async def _run() -> None:
        async with _client(handler) as c:
            reporter = gw.UsageReporter(
                "http://fo/usage",
                "svc",
                _USAGE_CALL,
                provider="openai",
                model="gpt-realtime-2",
                on_end=_on_end,
                client=c,
                retry_delay=0,
            )
            for response in responses:
                reporter.report(response)
            await reporter.aclose()

    asyncio.run(_run())
    return [json.loads(r.content) for r in seen], seen, ended


def test_usage_reporter_posts_each_reply_in_order_with_the_service_token() -> None:
    payloads, seen, ended = _run_reporter(
        [200, (200, {"continue": True})],
        [
            {"id": "resp_1", "status": "completed", "usage": _GA_USAGE},
            {"id": "resp_2", "status": "cancelled", "usage": {"input_tokens": 3}},
            {"id": "resp_3"},  # no usage: nothing to bill
        ],
    )
    assert [p["responseId"] for p in payloads] == ["resp_1", "resp_2"]
    assert payloads[0] == {
        "callId": "call-1",
        "conversationId": "conv-1",
        "provider": "openai",
        "model": "gpt-realtime-2",
        "responseId": "resp_1",
        "status": "completed",
        "usage": gw.usage_counts(_GA_USAGE),
    }
    assert all(r.headers["authorization"] == "Bearer svc" for r in seen)
    assert "inst-tok" not in json.dumps(payloads)
    assert ended == []


@pytest.mark.parametrize("stop", [402, (200, {"continue": False})])
def test_usage_reporter_ends_the_call_once_when_billing_says_stop(stop) -> None:
    payloads, _seen, ended = _run_reporter(
        [stop, 402],
        [{"id": f"r{i}", "usage": {"output_tokens": 1}} for i in range(2)],
    )
    # The reply already given is still reported; the call ends once.
    assert len(payloads) == 2
    assert ended == [gw.REASON_CREDITS]


def test_usage_reporter_retries_transient_failures_with_the_same_response_id() -> None:
    payloads, _seen, ended = _run_reporter(
        [503, httpx.ConnectError("down"), 200],
        [{"usage": {"output_tokens": 1}}],  # no provider id: one is made up
    )
    assert len(payloads) == 3
    assert len({p["responseId"] for p in payloads}) == 1
    assert payloads[0]["responseId"].startswith("gw-")
    assert ended == []


def test_usage_reporter_ends_the_call_when_billing_stays_unreachable() -> None:
    n = gw.MAX_UNREPORTED_REPLIES
    # A rejected report (400) is not retried; each reply counts once.
    payloads, _seen, ended = _run_reporter(
        [400] * n, [{"id": f"r{i}", "usage": {}} for i in range(n)]
    )
    assert len(payloads) == n
    assert ended == [gw.REASON_BILLING_UNAVAILABLE]


def test_usage_reporter_success_resets_the_unreported_count() -> None:
    n = gw.MAX_UNREPORTED_REPLIES
    statuses = [400] * (n - 1) + [200] + [400] * (n - 1)
    _payloads, _seen, ended = _run_reporter(
        statuses, [{"id": f"r{i}", "usage": {}} for i in range(len(statuses))]
    )
    assert ended == []


def test_realtime_client_hands_finished_responses_to_the_usage_hook() -> None:
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    got: list[dict] = []
    client = OpenAIRealtimeClient(api_key="k")
    client.on_response_usage = got.append

    async def _run() -> None:
        response = {"id": "resp_1", "status": "completed", "usage": _GA_USAGE}
        await client._handle_event({"type": "response.done", "response": response})
        await client._handle_event({"type": "response.done", "response": {"id": "x"}})

    asyncio.run(_run())
    assert [r["id"] for r in got] == ["resp_1"]


def test_gateway_call_reports_usage_and_tells_the_browser_when_billing_ends_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    server = _gateway_server(monkeypatch, tmp_path)
    server.gateway_usage_url = "http://fleet-operator/internal/voice/usage"
    redeem_kwargs: list[dict] = []
    reporters: list[gw.UsageReporter] = []
    closed: list[bool] = []
    lifecycle: list[str] = []
    server.gateway_end_url = "http://fleet-operator/internal/voice/end"

    class _ConnectedClient(_FakeRealtimeClient):
        async def connect(self) -> None:
            lifecycle.append("connected")

        async def disconnect(self, **kwargs) -> None:
            lifecycle.append("disconnected")
            await super().disconnect(**kwargs)

    client = _ConnectedClient()

    async def _redeem(*_a, **kwargs) -> gw.GatewayCall:
        redeem_kwargs.append(kwargs)
        return _USAGE_CALL

    async def _fetch(*_a, **_k):
        return ConversationContext(instructions=None, workspace="/workspace")

    async def _build(**_k) -> str:
        return "You are Bob."

    real_reporter = gw.UsageReporter

    class _RecordingReporter(real_reporter):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            reporters.append(self)

        async def aclose(self, timeout: float = gw.USAGE_FLUSH_SECONDS) -> None:
            closed.append(True)
            await super().aclose(timeout)
            lifecycle.append("usage_flushed")

    def _release(url, token, call_id):
        assert (url, token, call_id) == (server.gateway_end_url, "svc", "call-1")
        lifecycle.append("released")

    monkeypatch.setattr(gw, "schedule_call_end", _release)
    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "heartbeat", lambda *_a: asyncio.sleep(3600))
    monkeypatch.setattr(gw, "UsageReporter", _RecordingReporter)
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", lambda _c, **_k: client)
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)

    websocket = _ClosingSocket({"ticket": "t1"})
    asyncio.run(server.handle_browser_websocket(websocket))

    assert redeem_kwargs == [{"require_call_id": True}]
    (reporter,) = reporters
    assert client.on_response_usage == reporter.report
    assert closed == [True]  # flushed at call end
    assert json.loads(websocket.text_messages[0])["type"] == "ready"
    assert lifecycle == ["connected", "disconnected", "usage_flushed", "released"]

    # Billing ends the call: the browser learns why before the close.
    asyncio.run(reporter._on_end(gw.REASON_CREDITS))
    assert json.loads(websocket.text_messages[-1]) == {
        "type": "ended",
        "reason": gw.REASON_CREDITS,
    }
    assert websocket.close_code == 1008


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, gw.DEFAULT_MAX_REPLY_MS),
        ("", gw.DEFAULT_MAX_REPLY_MS),
        ("abc", gw.DEFAULT_MAX_REPLY_MS),
        ("0", gw.DEFAULT_MAX_REPLY_MS),
        ("-5", gw.DEFAULT_MAX_REPLY_MS),
        ("30000", 30_000),
    ],
)
def test_max_reply_ms_falls_back_to_the_default(raw, expected) -> None:
    assert gw.max_reply_ms(raw) == expected


def test_reply_audio_byte_budget_by_format() -> None:
    assert gw.reply_audio_byte_budget(1000, "pcm16", 24000) == 48_000
    assert gw.reply_audio_byte_budget(1000, "g711_ulaw", 8000) == 8_000
    assert gw.reply_audio_byte_budget(1000, "g711_alaw", 8000) == 8_000
    # Unknown formats use the smallest supported sample width.
    assert gw.reply_audio_byte_budget(1000, "opus", 8000) == 8_000


@pytest.mark.parametrize("output_format", ["audio/pcmu", "audio/pcma"])
def test_unknown_one_byte_format_does_not_double_reply_duration(output_format) -> None:
    # Provider-format aliases pass through _audio_format_config unchanged.
    # At 8 kHz, 60 s of one-byte samples must not get a 120 s byte ceiling.
    assert gw.reply_audio_byte_budget(60_000, output_format, 8000) == 480_000


def test_gateway_call_sets_the_reply_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("GPTME_VOICE_GATEWAY_MAX_REPLY_MS", "2000")
    server = _gateway_server(monkeypatch, tmp_path)
    clients: list[_FakeRealtimeClient] = []

    async def _redeem(url, token, ticket, *, require_call_id):
        return _CALL

    async def _fetch(*_a):
        return ConversationContext(instructions=None, workspace=None)

    async def _build(**_k) -> str:
        return "You are Bob."

    def _make(_c, **_k):
        clients.append(_FakeRealtimeClient())
        return clients[-1]

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "heartbeat", lambda *_a: asyncio.sleep(3600))
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", _make)
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    websocket = _ClosingSocket({"ticket": "t1"})
    asyncio.run(server.handle_browser_websocket(websocket))
    # 2 s of the browser transport's 24 kHz PCM16 output.
    assert clients[0].max_reply_audio_bytes == 2 * 24000 * 2


def test_gateway_call_sets_the_token_caps(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("GPTME_VOICE_GATEWAY_MAX_OUTPUT_TOKENS", "1000")
    monkeypatch.setenv("GPTME_VOICE_GATEWAY_MAX_INPUT_TOKENS", "not-a-number")
    server = _gateway_server(monkeypatch, tmp_path)
    configs: list = []

    async def _redeem(url, token, ticket, *, require_call_id):
        return _CALL

    async def _fetch(*_a):
        return ConversationContext(instructions=None, workspace=None)

    async def _build(**_k) -> str:
        return "You are Bob."

    def _make(cfg, **_k):
        configs.append(cfg)
        return _FakeRealtimeClient()

    monkeypatch.setattr(gw, "redeem_ticket", _redeem)
    monkeypatch.setattr(gw, "heartbeat", lambda *_a: asyncio.sleep(3600))
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(server, "_make_client", _make)
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _DummyToolBridge)
    asyncio.run(server.handle_browser_websocket(_ClosingSocket({"ticket": "t1"})))
    assert configs[0].max_output_tokens == 1000
    # An invalid value falls back to the default rather than lifting the cap.
    assert configs[0].input_token_limit == gw.DEFAULT_MAX_INPUT_TOKENS


def test_gateway_output_token_cap_is_clamped_to_the_provider_maximum(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # An operator raising the cap past OpenAI's 1..4096 range must not make
    # session.update fail (the client fails closed and hangs up every call).
    monkeypatch.setenv("GPTME_VOICE_GATEWAY_MAX_OUTPUT_TOKENS", "8192")
    server = _gateway_server(monkeypatch, tmp_path)
    assert server.gateway_max_output_tokens == gw.PROVIDER_MAX_OUTPUT_TOKENS
    assert gw.positive_int("100", 4096, maximum=4096) == 100
    assert gw.positive_int("-5", 4096, maximum=4096) == 4096

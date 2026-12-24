"""Tests for rejoining a gateway call after a browser disconnect."""

import asyncio
import json
import socket

import pytest
import uvicorn
import websockets
from gptme_voice.realtime import gateway as gw
from gptme_voice.realtime import resumable
from gptme_voice.realtime.conversation_link import ConversationContext
from gptme_voice.realtime.server import VoiceServer
from starlette.websockets import WebSocketDisconnect

from .voice_fakes import _DummyToolBridge, _FakeRealtimeClient


class _Socket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[dict] = asyncio.Queue()
        self.sent: list[str] = []
        self.close_codes: list[int] = []

    async def receive(self) -> dict:
        return await self.incoming.get()

    async def send_text(self, message: str) -> None:
        self.sent.append(message)

    async def close(self, code: int = 1000) -> None:
        self.close_codes.append(code)

    def drop(self, code: int) -> None:
        self.incoming.put_nowait({"type": "websocket.disconnect", "code": code})


def _run(coro_fn, grace: float = 5.0):
    async def _main():
        first, registry = _Socket(), {}
        call = resumable.ResumableSocket(first, registry, grace)
        await asyncio.wait_for(coro_fn(call, first, registry), 10)

    asyncio.run(_main())


@pytest.mark.parametrize("code", [1000, 1001, 1012])
def test_a_deliberate_close_ends_the_call_at_once(code: int) -> None:
    async def _case(call, first, registry) -> None:
        call.issue_token()
        first.drop(code)
        assert (await call.receive())["type"] == "websocket.disconnect"
        assert call.ended and registry == {}

    _run(_case)


@pytest.mark.parametrize("code", [1005, 1006, 1011])
def test_a_lost_browser_is_replaced_and_output_meanwhile_is_dropped(code: int) -> None:
    async def _case(call, first, registry) -> None:
        call.issue_token()
        first.drop(code)
        receiving = asyncio.create_task(call.receive())
        # Wait until receive() has seen the loss; a fixed sleep raced on slow CI
        # and sent "nobody hears this" to the still-attached first socket.
        while call._link is not None:
            await asyncio.sleep(0.001)
        assert not receiving.done()
        await call.send_text("nobody hears this")
        second = _Socket()
        assert call.attach(second) is not None
        second.incoming.put_nowait({"type": "websocket.receive", "text": "hi"})
        assert (await receiving)["text"] == "hi"
        await call.send_text("again")
        assert first.sent == [] and second.sent == ["again"]

    _run(_case)


def test_the_call_ends_when_nobody_rejoins() -> None:
    async def _case(call, first, registry) -> None:
        call.issue_token()
        first.drop(1006)
        assert (await call.receive())["type"] == "websocket.disconnect"
        assert call.ended and registry == {}
        assert call.attach(_Socket()) is None
        with pytest.raises(RuntimeError):
            call.issue_token()
        assert registry == {}

    _run(_case, grace=0.02)


def test_the_server_can_end_the_call_while_nobody_is_connected() -> None:
    async def _case(call, first, registry) -> None:
        call.issue_token()
        first.drop(1006)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.01)
        await call.close(code=1008)  # e.g. access revoked, credits exhausted
        assert (await receiving)["type"] == "websocket.disconnect"
        assert registry == {} and call.attach(_Socket()) is None

    _run(_case)


def test_a_rejoin_takes_over_from_a_connection_that_still_looks_alive() -> None:
    async def _case(call, first, registry) -> None:
        stuck = asyncio.Event()

        async def _blocked(_message: str) -> None:
            await stuck.wait()  # full send buffer on a dead connection

        first.send_text = _blocked
        receiving = asyncio.create_task(call.receive())
        sending = asyncio.create_task(call.send_text("x"))
        await asyncio.sleep(0.01)
        second = _Socket()
        call.attach(second)
        await asyncio.wait_for(sending, 1)  # not held up by the old one
        second.incoming.put_nowait({"type": "websocket.receive", "text": "hi"})
        assert (await receiving)["text"] == "hi"
        assert first.close_codes == [1000] and not call.ended

    _run(_case)


@pytest.mark.parametrize("code", [1000, 1006])
def test_a_disconnect_completed_during_takeover_cannot_end_or_detach_the_new_link(
    code: int,
) -> None:
    async def _case(call, first, registry) -> None:
        token = call.issue_token()
        second = _Socket()
        second.incoming.put_nowait({"type": "websocket.receive", "text": "hi"})
        consumed = []

        async def _disconnect_during_takeover() -> dict:
            # Both receive completion and link release are ready before
            # _receive_from wakes up: it must return the old disconnect.
            message = await first.incoming.get()
            assert call.attach(second) is not None
            consumed.append(message)
            return message

        first.receive = _disconnect_during_takeover
        first.drop(code)
        assert (await asyncio.wait_for(call.receive(), 1))["text"] == "hi"
        assert consumed == [{"type": "websocket.disconnect", "code": code}]
        assert not call.ended and registry[token] is call
        await call.send_text("still connected")
        assert second.sent == ["still connected"]
        call.end()

    _run(_case)


def test_a_failing_send_does_not_fail_the_call() -> None:
    async def _case(call, first, registry) -> None:
        async def _broken(_message: str) -> None:
            raise RuntimeError("already closed")

        first.send_text = _broken
        await call.send_text("x")
        assert not call.ended

    _run(_case)


# --- over real websockets, where uvicorn decides the close codes ---


class _Live:
    """A gateway VoiceServer on a real port, with a fake provider."""

    def __init__(self, monkeypatch, tmp_path, grace: float) -> None:
        self.clients: list[_FakeRealtimeClient] = []
        self.redeemed: list[str] = []
        monkeypatch.setattr(resumable, "RESUME_GRACE_SECONDS", grace)
        self.server = VoiceServer(
            enable_browser_transport=True, workspace=str(tmp_path)
        )
        self.server.gateway_redeem_url = "http://fo/redeem"
        self.server.gateway_token = "svc"

        async def _redeem(_url, _token, ticket, **_k) -> gw.GatewayCall:
            if ticket in self.redeemed or not ticket:
                raise gw.TicketRejected("used")
            self.redeemed.append(ticket)
            return gw.GatewayCall("https://i", "tok", f"conv-{ticket}")

        async def _fetch(*_a, **_k) -> ConversationContext:
            return ConversationContext(instructions=None, workspace="/workspace")

        async def _build(**_k) -> str:
            return "You are Bob."

        def _client(_config, **_k) -> _FakeRealtimeClient:
            self.clients.append(_FakeRealtimeClient())
            return self.clients[-1]

        monkeypatch.setattr(gw, "redeem_ticket", _redeem)
        monkeypatch.setattr(gw, "heartbeat", lambda *_a: asyncio.sleep(3600))
        srv = "gptme_voice.realtime.server."
        monkeypatch.setattr(srv + "fetch_conversation_context", _fetch)
        monkeypatch.setattr(srv + "GptmeToolBridge", _DummyToolBridge)
        monkeypatch.setattr(self.server, "_build_session_instructions", _build)
        monkeypatch.setattr(self.server, "_make_client", _client)

    def run(self, case) -> None:
        async def _main() -> None:
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            self.url = f"ws://127.0.0.1:{sock.getsockname()[1]}/voice"
            server = uvicorn.Server(
                uvicorn.Config(self.server.app, log_level="warning", lifespan="off")
            )
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                await _until(lambda: server.started)
                await asyncio.wait_for(case(), 15)
            finally:
                server.should_exit = True
                await task

        asyncio.run(_main())

    async def join(self, query: str):
        ws = await websockets.connect(f"{self.url}?{query}")
        return ws, json.loads(await ws.recv())


async def _until(condition) -> None:
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _refused(live: _Live, token: str) -> None:
    ws = await websockets.connect(f"{live.url}?resume={token}")
    with pytest.raises(websockets.ConnectionClosed):
        await ws.recv()
    assert ws.close_code == 1008


def test_live_rejoin_keeps_the_provider_session(monkeypatch, tmp_path) -> None:
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1&resumable=1")
        ws.transport.abort()  # connection lost: no close frame
        await asyncio.sleep(0.1)
        assert live.clients[0].disconnect_kwargs is None

        ws2, again = await live.join(f"resume={ready['resume_token']}")
        assert again["resumed"] is True
        assert again["resume_token"] != ready["resume_token"]
        await ws2.send(json.dumps({"type": "commit"}))
        await _until(lambda: live.clients[0].commit_count == 1)
        assert len(live.clients) == 1 and live.redeemed == ["t1"]

        await _refused(live, ready["resume_token"])  # already used
        await _refused(live, "made-up")
        await ws2.close(code=1000)
        await _until(lambda: live.clients[0].disconnect_kwargs is not None)
        await _refused(live, again["resume_token"])  # died with the call
        assert live.server.gateway_resumes == {}

    live.run(_case)


def test_live_tokens_lead_only_to_their_own_call(monkeypatch, tmp_path) -> None:
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws_a, a = await live.join("ticket=a&resumable=1")
        ws_b, _b = await live.join("ticket=b&resumable=1")
        ws_a.transport.abort()
        # A ticket next to the token changes nothing: no second redeem.
        ws_a2, _ = await live.join(f"resume={a['resume_token']}&ticket=c")
        await ws_a2.send(json.dumps({"type": "commit"}))
        await _until(lambda: live.clients[0].commit_count == 1)
        assert live.clients[1].commit_count == 0
        assert live.redeemed == ["a", "b"]
        await ws_a2.close()
        await ws_b.close()

    live.run(_case)


def test_live_call_ends_after_the_grace_period(monkeypatch, tmp_path) -> None:
    live = _Live(monkeypatch, tmp_path, grace=0.2)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1&resumable=1")
        assert ready["resume_grace_seconds"] == 0.2
        ws.transport.abort()
        await _until(lambda: live.clients[0].disconnect_kwargs is not None)
        await _refused(live, ready["resume_token"])

    live.run(_case)


@pytest.mark.parametrize("abort", [True, False])
def test_live_browser_that_did_not_opt_in_is_not_held(
    monkeypatch, tmp_path, abort: bool
) -> None:
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1")
        assert "resume_token" not in ready
        if abort:
            ws.transport.abort()
        else:
            await ws.close()
        await _until(lambda: live.clients[0].disconnect_kwargs is not None)

    live.run(_case)


def test_live_rejoined_browser_is_closed_when_the_call_fails(
    monkeypatch, tmp_path
) -> None:
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1&resumable=1")
        ws.transport.abort()
        ws2, again = await live.join(f"resume={ready['resume_token']}")

        async def _fail(_audio: bytes) -> None:
            raise ValueError("provider gone")

        live.clients[0].send_audio = _fail
        await ws2.send(b"\0" * 640)
        with pytest.raises(websockets.ConnectionClosed):
            await ws2.recv()
        await _refused(live, again["resume_token"])
        assert live.server.gateway_resumes == {}

    live.run(_case)


def test_two_rejoins_with_one_token_cannot_both_take_the_call(
    monkeypatch, tmp_path
) -> None:
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        call = resumable.ResumableSocket(_Socket(), live.server.gateway_resumes)
        token = call.issue_token()
        accepting = asyncio.Event()

        class _Slow(_Socket):
            def __init__(self) -> None:
                super().__init__()
                self.query_params = {"resume": token}

            async def accept(self) -> None:
                await accepting.wait()

        one, two = _Slow(), _Slow()
        tasks = [
            asyncio.create_task(live.server.handle_browser_websocket(s))
            for s in (one, two)
        ]
        await asyncio.sleep(0.01)
        accepting.set()
        await _until(lambda: two.close_codes)
        assert two.close_codes == [1008] and two.sent == []
        assert json.loads(one.sent[0])["resumed"] is True
        call.end()
        await asyncio.gather(*tasks)

    live.run(_case)


def test_current_and_fallback_cannot_start_concurrent_rejoins(tmp_path) -> None:
    async def _main() -> None:
        server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
        server.gateway_redeem_url = "http://fo/redeem"
        call = resumable.ResumableSocket(_Socket(), server.gateway_resumes)
        fallback = call.issue_token()
        current = call.issue_token()
        call.keep_token(fallback)
        accepting = asyncio.Event()
        started = asyncio.Event()

        class _Rejoining(_Socket):
            def __init__(self, token: str, slow: bool = False) -> None:
                super().__init__()
                self.query_params = {"resume": token}
                self.slow = slow

            async def accept(self) -> None:
                if self.slow:
                    started.set()
                    await accepting.wait()

        one, two = _Rejoining(fallback, slow=True), _Rejoining(current)
        task = asyncio.create_task(server.handle_browser_websocket(one))
        await started.wait()  # first redemption waits in the handshake
        other = asyncio.create_task(server.handle_browser_websocket(two))
        try:
            await _until(lambda: two.sent or two.close_codes)
            assert two.close_codes == [1008] and two.sent == []
            accepting.set()
            await _until(lambda: one.sent)
            next_token = json.loads(one.sent[0])["resume_token"]
            assert server.gateway_resumes[next_token] is call
        finally:
            accepting.set()
            call.end()
            await asyncio.gather(task, other)
        assert server.gateway_resumes == {}

    asyncio.run(asyncio.wait_for(_main(), 10))


@pytest.mark.parametrize("failure", [False, True])
def test_superseded_ready_send_cannot_replace_or_roll_back_a_newer_rejoin(
    tmp_path, failure: bool
) -> None:
    async def _main() -> None:
        server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
        server.gateway_redeem_url = "http://fo/redeem"
        original = _Socket()
        call = resumable.ResumableSocket(original, server.gateway_resumes)
        initial_token = call.issue_token()
        sent = asyncio.Event()
        finish_send = asyncio.Event()

        class _Rejoining(_Socket):
            def __init__(self, token: str, slow: bool = False) -> None:
                super().__init__()
                self.query_params = {"resume": token}
                self.slow = slow

            async def accept(self) -> None:
                pass

            async def send_text(self, message: str) -> None:
                await super().send_text(message)
                if self.slow:
                    sent.set()  # ready reached the browser before send returned
                    await finish_send.wait()
                    if failure:
                        raise WebSocketDisconnect(1006)

        one = _Rejoining(initial_token, slow=True)
        first = asyncio.create_task(server.handle_browser_websocket(one))
        second = None
        try:
            await sent.wait()
            intermediate = json.loads(one.sent[0])["resume_token"]
            two = _Rejoining(intermediate)
            second = asyncio.create_task(server.handle_browser_websocket(two))
            await _until(lambda: original.close_codes)  # second handshake attached
            latest = json.loads(two.sent[0])["resume_token"]
            finish_send.set()
            await asyncio.wait_for(first, 1)
            assert server.gateway_resumes.get(latest) is call
            assert initial_token not in server.gateway_resumes
            # The last completed handshake keeps both the media link and its
            # fallback, even if the earlier send returns late or raises.
            two.incoming.put_nowait({"type": "websocket.receive", "text": "latest"})
            assert (await asyncio.wait_for(call.receive(), 1))["text"] == "latest"
            await call.send_text("audio-status")
            assert two.sent[-1] == "audio-status"
            assert intermediate not in server.gateway_resumes
        finally:
            finish_send.set()
            call.end()
            await asyncio.gather(first, *([second] if second is not None else []))
        assert server.gateway_resumes == {}

    asyncio.run(asyncio.wait_for(_main(), 10))


@pytest.mark.parametrize("failure", ["accept", "ready"])
def test_failed_fallback_handshake_preserves_the_attached_browsers_token(
    tmp_path, failure: str
) -> None:
    class _Retry(_Socket):
        def __init__(self, token: str) -> None:
            super().__init__()
            self.query_params = {"resume": token}

        async def accept(self) -> None:
            if failure == "accept":
                raise WebSocketDisconnect(1006)

        async def send_text(self, message: str) -> None:
            raise WebSocketDisconnect(1006)

    async def _main() -> None:
        server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
        server.gateway_redeem_url = "http://fo/redeem"
        call = resumable.ResumableSocket(_Socket(), server.gateway_resumes)
        fallback = call.issue_token()
        current = call.issue_token()
        attached = _Socket()
        call.attach(attached, rejoined_with=fallback)
        await server.handle_browser_websocket(_Retry(fallback))
        attached.incoming.put_nowait({"type": "websocket.receive", "text": "hi"})
        assert (await call.receive())["text"] == "hi"
        assert server.gateway_resumes.get(current) is call
        assert fallback not in server.gateway_resumes
        call.end()
        assert server.gateway_resumes == {}

    asyncio.run(asyncio.wait_for(_main(), 10))


def test_a_rejoin_lost_before_ready_does_not_strand_the_call(tmp_path) -> None:
    """gptme/gptme-contrib#2870: the rejoin's `ready` (with the next token)
    cannot be sent; the browser holds only the token it just used."""

    class _Rejoining(_Socket):
        def __init__(self, token: str, fail_send: bool = False) -> None:
            super().__init__()
            self.query_params = {"resume": token}
            self.fail_send = fail_send

        async def accept(self) -> None:
            pass

        async def send_text(self, message: str) -> None:
            if self.fail_send:
                raise WebSocketDisconnect(1006)
            await super().send_text(message)

    async def _main() -> None:
        server = VoiceServer(enable_browser_transport=True, workspace=str(tmp_path))
        server.gateway_redeem_url = "http://fo/redeem"
        first = _Socket()
        call = resumable.ResumableSocket(first, server.gateway_resumes, 5.0)
        token = call.issue_token()
        receiving = asyncio.create_task(call.receive())
        first.drop(1006)
        await asyncio.sleep(0.01)

        await server.handle_browser_websocket(_Rejoining(token, fail_send=True))
        assert not call.ended

        retry = _Rejoining(token)
        task = asyncio.create_task(server.handle_browser_websocket(retry))
        await _until(lambda: retry.sent or retry.close_codes)
        assert retry.close_codes == []
        assert json.loads(retry.sent[0])["resumed"] is True
        call.end()
        await asyncio.gather(task, receiving)
        assert server.gateway_resumes == {}

    asyncio.run(asyncio.wait_for(_main(), 10))


def test_live_unconfirmed_rejoin_can_be_replaced_before_server_detects_loss(
    monkeypatch, tmp_path
) -> None:
    """No FIN/RST or disconnect event from the rejoined link: a mobile browser
    that missed ready must retry without waiting for server keepalive timeout."""
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1&resumable=1")
        ws2, lost = await live.join(f"resume={ready['resume_token']}")
        # Leave ws2 open and silent: the server cannot distinguish this from
        # a blackholed mobile connection whose ready frame never arrived.
        ws3, again = await live.join(f"resume={ready['resume_token']}")
        assert again["resumed"] is True
        assert again["resume_token"] != lost["resume_token"]
        await ws2.wait_closed()  # superseded link cannot end the call
        assert live.clients[0].disconnect_kwargs is None
        await _refused(live, lost["resume_token"])

        await ws3.send(json.dumps({"type": "commit"}))
        await _until(lambda: live.clients[0].commit_count == 1)
        # Confirmation retires the fallback even while ws3 is still alive.
        await _refused(live, ready["resume_token"])
        ws4, last = await live.join(f"resume={again['resume_token']}")
        assert last["resumed"] is True
        assert len(live.clients) == 1 and live.redeemed == ["t1"]
        await ws4.close(code=1000)
        await _until(lambda: live.clients[0].disconnect_kwargs is not None)
        await ws.wait_closed()
        await ws3.wait_closed()
        assert live.server.gateway_resumes == {}

    live.run(_case)


@pytest.mark.parametrize("server_noticed", [True, False])
def test_live_rejoin_lost_before_the_browser_spoke_keeps_its_token(
    monkeypatch, tmp_path, server_noticed: bool
) -> None:
    """The `ready` was sent but may never have arrived: until the browser sends
    something over the rejoined websocket, the token it came with still works,
    also while the server still thinks that websocket is connected (a silent
    mobile drop is only noticed when keepalive gives up)."""
    live = _Live(monkeypatch, tmp_path, grace=5.0)

    async def _case() -> None:
        ws, ready = await live.join("ticket=t1&resumable=1")
        ws.transport.abort()
        ws2, _lost = await live.join(f"resume={ready['resume_token']}")
        if server_noticed:
            ws2.transport.abort()  # as if `ready` never reached the browser
            await asyncio.sleep(0.1)

        ws3, again = await live.join(f"resume={ready['resume_token']}")
        assert again["resumed"] is True
        await ws3.send(json.dumps({"type": "commit"}))
        await _until(lambda: live.clients[0].commit_count == 1)
        ws3.transport.abort()  # this time the browser had spoken: it got `ready`
        await asyncio.sleep(0.1)
        await _refused(live, ready["resume_token"])
        ws4, last = await live.join(f"resume={again['resume_token']}")
        assert last["resumed"] is True and len(live.clients) == 1
        await ws4.close(code=1000)
        await _until(lambda: live.clients[0].disconnect_kwargs is not None)
        assert live.server.gateway_resumes == {}

    live.run(_case)


def test_a_failed_retry_cannot_revive_a_fallback_confirmed_before_the_drop() -> None:
    """gptme/gptme-contrib#2972: a confirmed fallback stays retired after a 1006."""

    async def _case(call, first, registry) -> None:
        call.issue_token()
        first.drop(1006)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.01)
        rejoined_with = next(iter(registry))
        registry.pop(rejoined_with)  # the rejoin handshake redeems it
        current = call.issue_token()  # sent in the rejoin's ready
        second = _Socket()
        assert call.attach(second, rejoined_with=rejoined_with) is not None
        # A retry with the fallback starts, then the browser shows it got the
        # ready by sending something, then the connection drops before the
        # retry's ready send fails.
        registry.pop(rejoined_with)
        previous, generation = call.reserve_rejoin()
        assert previous == current
        second.incoming.put_nowait({"type": "websocket.receive", "text": "hi"})
        assert (await receiving)["text"] == "hi"
        second.drop(1006)
        receiving = asyncio.create_task(call.receive())
        await asyncio.sleep(0.01)
        call.restore_rejoin(previous, rejoined_with, generation)
        assert rejoined_with not in registry
        assert registry == {current: call}
        call.end()
        await receiving

    _run(_case)

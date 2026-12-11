"""Teardown drain must report an in-flight reply's usage (gptme/gptme-contrib#2869)."""

import asyncio
import json
import time

import pytest
from gptme_voice.realtime import openai_client as oc
from gptme_voice.realtime import server as srv
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient
from gptme_voice.realtime.server import VoiceServer


class _QueuedWebSocket:
    def __init__(self, *, confirm_cancel: bool = False) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self.confirm_cancel = confirm_cancel
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, message: str) -> None:
        event = json.loads(message)
        self.sent.append(event)
        if self.confirm_cancel and event["type"] == "response.cancel":
            # The provider confirms a cancel with response.done, usage included.
            await self.feed(
                {
                    "type": "response.done",
                    "response": {"id": "r1", "status": "cancelled", "usage": USAGE},
                }
            )

    async def feed(self, event: dict) -> None:
        await self._incoming.put(json.dumps(event))

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        message = await self._incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._incoming.put(None)


USAGE = {"input_tokens": 4000, "output_tokens": 50}


def _run_hangup(
    monkeypatch, done_delay: float | None, *, confirm_cancel: bool = False
) -> tuple[list[dict], float, list[str]]:
    async def _exercise() -> tuple[list[dict], float, list[str]]:
        fake_ws = _QueuedWebSocket(confirm_cancel=confirm_cancel)

        async def _fake_connect(*_a, **_k):
            return fake_ws

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        got: list[dict] = []
        client = OpenAIRealtimeClient(api_key="k")
        client.on_response_usage = got.append
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r1"}}
        )

        async def _late_done() -> None:
            if done_delay is None:
                return
            await asyncio.sleep(done_delay)
            await fake_ws.feed(
                {
                    "type": "response.done",
                    "response": {"id": "r1", "status": "completed", "usage": USAGE},
                }
            )

        late = asyncio.create_task(_late_done())
        # What gateway call teardown does (browser_call.py finally block).
        server = VoiceServer.__new__(VoiceServer)
        started = time.monotonic()
        await VoiceServer._disconnect_realtime_client(server, client)
        elapsed = time.monotonic() - started
        late.cancel()
        await asyncio.gather(late, return_exceptions=True)
        return got, elapsed, [event["type"] for event in fake_ws.sent]

    return asyncio.run(_exercise())


def test_reply_in_flight_at_hangup_has_its_usage_reported(monkeypatch) -> None:
    """response.done lands after the idle cutoff but inside the hard drain cap."""
    delay = 0.4
    assert srv._CALL_END_IDLE_TIMEOUT_SECONDS < delay
    assert srv._CALL_END_DRAIN_TIMEOUT_SECONDS > delay
    got, _, sent = _run_hangup(monkeypatch, delay)
    assert [r["id"] for r in got] == ["r1"], "in-flight reply's usage never billed"
    assert "response.cancel" not in sent, "a reply inside the cap must not be cut"


def test_reply_past_hard_cap_is_cancelled_and_billed(monkeypatch) -> None:
    """A reply still running at the cap is cancelled; its usage is reported."""
    got, elapsed, sent = _run_hangup(monkeypatch, None, confirm_cancel=True)
    assert sent.count("response.cancel") == 1
    assert [r["id"] for r in got] == ["r1"], "reply past the cap never billed"
    assert [r["status"] for r in got] == ["cancelled"]
    assert srv._CALL_END_DRAIN_TIMEOUT_SECONDS <= elapsed
    assert elapsed < srv._CALL_END_DRAIN_TIMEOUT_SECONDS + 0.25


def test_reply_in_flight_drain_still_bounded_by_hard_cap(monkeypatch) -> None:
    """A provider that never confirms cannot hold teardown past cap plus grace."""
    got, elapsed, sent = _run_hangup(monkeypatch, None)
    assert got == []
    assert sent.count("response.cancel") == 1
    bound = srv._CALL_END_DRAIN_TIMEOUT_SECONDS + oc._DRAIN_CANCEL_GRACE_SECONDS
    assert bound <= elapsed
    assert elapsed < bound + 0.25


@pytest.mark.parametrize("reply_started", [False, True])
def test_reconnect_after_unfinished_reply_starts_idle(
    monkeypatch, reply_started
) -> None:
    """A capped drain must not leave the next connection waiting on an old reply."""

    async def _exercise() -> None:
        async def _fake_connect(*_a, **_k):
            return _QueuedWebSocket()

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        client = OpenAIRealtimeClient(api_key="k")
        await client.connect()
        await client._send_event("response.create", {})
        if reply_started:
            await client._handle_event(
                {"type": "response.created", "response": {"id": "old"}}
            )
        await client.disconnect(drain_timeout_seconds=0.04, idle_timeout_seconds=0.01)
        assert not client._response_idle.is_set()

        await client.connect()
        try:
            assert not client._responding
            assert not client._response_requested
            assert client._response_idle.is_set()
            assert not client._response_started.is_set()
            # With no reply on this connection, use the idle cutoff, not the cap.
            started = time.monotonic()
            await client.disconnect(
                drain_timeout_seconds=0.4, idle_timeout_seconds=0.01
            )
            assert time.monotonic() - started < 0.2
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


def test_cancel_send_backpressure_does_not_outlive_grace(monkeypatch) -> None:
    """The cancel write itself shares the deadline with its acknowledgement."""

    async def _exercise() -> None:
        class StalledCancelSocket(_QueuedWebSocket):
            def __init__(self) -> None:
                super().__init__()
                self.cancel_started = asyncio.Event()
                self.cancel_stopped = asyncio.Event()

            async def send(self, message: str) -> None:
                if json.loads(message)["type"] == "response.cancel":
                    self.cancel_started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        self.cancel_stopped.set()
                else:
                    await super().send(message)

        socket = StalledCancelSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        monkeypatch.setattr(oc, "_DRAIN_CANCEL_GRACE_SECONDS", 0.02)
        client = OpenAIRealtimeClient(api_key="k")
        await client.connect()
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r1"}}
        )
        try:
            # Outer watchdog makes the old unbounded implementation fail instead
            # of hanging the suite. The inner grace must cancel the stalled send.
            started = time.monotonic()
            await asyncio.wait_for(
                client.disconnect(
                    drain_timeout_seconds=0.01, idle_timeout_seconds=0.005
                ),
                timeout=0.5,
            )
            # disconnect deliberately suppresses caller cancellation to clean up,
            # so elapsed time also detects the outer watchdog doing the work.
            assert time.monotonic() - started < 0.25
            assert socket.cancel_started.is_set()
            assert socket.cancel_stopped.is_set()
            assert socket.closed
            assert client._ws is None
            assert client._receive_task.done()
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


def test_slow_tool_at_hangup_still_has_its_reply_billed(monkeypatch) -> None:
    """A tool running through teardown must not hide its reply's response.done."""

    async def _exercise() -> tuple[list[dict], float]:
        fake_ws = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return fake_ws

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        got: list[dict] = []
        tool_cancelled = asyncio.Event()

        async def _slow_tool(_name: str, _args: dict) -> dict:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                tool_cancelled.set()
                raise
            return {"ok": True}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_response_usage = got.append
        client.on_function_call = _slow_tool
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r1"}}
        )
        await fake_ws.feed(
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "lookup",
                "arguments": "{}",
            }
        )
        await fake_ws.feed(
            {
                "type": "response.done",
                "response": {"id": "r1", "status": "completed", "usage": USAGE},
            }
        )
        server = VoiceServer.__new__(VoiceServer)
        started = time.monotonic()
        await VoiceServer._disconnect_realtime_client(server, client)
        elapsed = time.monotonic() - started
        assert tool_cancelled.is_set(), "tool task outlived the client"
        return got, elapsed

    got, elapsed = asyncio.run(_exercise())
    assert [r["id"] for r in got] == ["r1"], "reply behind a slow tool never billed"
    bound = srv._CALL_END_DRAIN_TIMEOUT_SECONDS + oc._DRAIN_CANCEL_GRACE_SECONDS
    assert elapsed < bound + 0.25


@pytest.mark.parametrize(
    "event_type",
    ["response.function_call", "response.function_call_arguments.done"],
)
@pytest.mark.parametrize("failure", ["callback", "arguments", "serialization"])
def test_failed_tool_returns_error_and_requests_reply(
    monkeypatch, event_type, failure
) -> None:
    """A failed tool must resolve its call, not leave a live session silent."""

    async def _exercise() -> None:
        class ReplySocket(_QueuedWebSocket):
            def __init__(self) -> None:
                super().__init__()
                self.reply_requested = asyncio.Event()

            async def send(self, message: str) -> None:
                await super().send(message)
                if json.loads(message)["type"] == "response.create":
                    self.reply_requested.set()

        socket = ReplySocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        called = []

        async def _tool(name: str, args: dict):
            called.append((name, args))
            if failure == "callback":
                raise RuntimeError("private internal detail")
            return object()  # A non-JSON result must also resolve the call.

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        await client.connect()
        socket.sent.clear()
        try:
            await socket.feed(
                {
                    "type": event_type,
                    "call_id": "c1",
                    "name": "subagent",
                    "arguments": "{" if failure == "arguments" else "{}",
                }
            )
            await asyncio.wait_for(socket.reply_requested.wait(), timeout=0.5)
            assert [e["type"] for e in socket.sent] == [
                "conversation.item.create",
                "response.create",
            ]
            item = socket.sent[0]["item"]
            assert item["type"] == "function_call_output"
            assert item["call_id"] == "c1"
            assert json.loads(item["output"])["error"]
            assert "private internal detail" not in item["output"]
            assert len(called) == (0 if failure == "arguments" else 1)
            assert not client._receive_task.done()
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


def test_short_tool_finishes_inside_hangup_drain_budget(monkeypatch) -> None:
    """response.done must not shorten a running tool's bounded drain window."""

    async def _exercise() -> None:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        started = asyncio.Event()
        completed = asyncio.Event()
        billed = asyncio.Event()

        async def _tool(_name: str, _args: dict) -> dict:
            started.set()
            await asyncio.sleep(0.1)
            completed.set()
            return {"status": "dispatched"}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        client.on_response_usage = lambda _response: billed.set()
        await client.connect()
        try:
            await socket.feed(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "c1",
                    "name": "subagent",
                    "arguments": "{}",
                }
            )
            await asyncio.wait_for(started.wait(), timeout=0.5)
            await socket.feed(
                {
                    "type": "response.done",
                    "response": {"id": "r1", "usage": USAGE},
                }
            )
            await asyncio.wait_for(billed.wait(), timeout=0.5)
            await client.disconnect(
                drain_timeout_seconds=0.5, idle_timeout_seconds=0.01
            )
            assert completed.is_set(), "short tool was cancelled at idle cutoff"
            outputs = [
                e["item"]
                for e in socket.sent
                if e["type"] == "conversation.item.create"
            ]
            assert len(outputs) == 1
            assert outputs[0]["call_id"] == "c1"
            assert not client._tool_tasks
            assert socket.closed
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


@pytest.mark.parametrize("originating_reply_active", [False, True])
@pytest.mark.parametrize("next_voice_reply", [False, True])
def test_tool_replies_wait_for_active_response(
    monkeypatch, originating_reply_active, next_voice_reply
) -> None:
    """Two tool completions must not request overlapping provider responses."""

    async def _exercise() -> None:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = lambda _name, _args: {"ok": True}
        await client.connect()
        socket.sent.clear()

        async def _wait_for_count(kind: str, count: int) -> None:
            async def _poll() -> None:
                while sum(e["type"] == kind for e in socket.sent) < count:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(_poll(), timeout=0.5)

        try:
            if originating_reply_active:
                await client._handle_event({"type": "response.created"})
            for call_id in ("c1", "c2"):
                await socket.feed(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": call_id,
                        "name": "lookup",
                        "arguments": "{}",
                    }
                )
            await _wait_for_count("conversation.item.create", 2)
            if originating_reply_active:
                assert not any(e["type"] == "response.create" for e in socket.sent)
                await socket.feed({"type": "response.done", "response": {}})
                await _wait_for_count("response.create", 1)
            assert sum(e["type"] == "response.create" for e in socket.sent) == 1
            await socket.feed({"type": "response.created"})
            await socket.feed({"type": "response.done", "response": {}})
            if next_voice_reply:
                # Both events are queued before the tool waiter can resume.
                await socket.feed({"type": "response.created"})
                await asyncio.sleep(0.01)
                assert sum(e["type"] == "response.create" for e in socket.sent) == 1
                await socket.feed({"type": "response.done", "response": {}})
            await _wait_for_count("response.create", 2)
            assert [
                e["item"]["call_id"]
                for e in socket.sent
                if e["type"] == "conversation.item.create"
            ] == ["c1", "c2"]
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


def test_short_tool_drains_after_provider_socket_closes(monkeypatch) -> None:
    """Socket EOF must not cancel side effects that fit in the drain budget."""

    async def _exercise() -> None:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        started = asyncio.Event()
        completed = asyncio.Event()

        async def _tool(_name: str, _args: dict) -> dict:
            started.set()
            await asyncio.sleep(0.1)
            completed.set()
            return {"status": "dispatched"}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        await client.connect()
        try:
            await socket.feed(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "c1",
                    "name": "subagent",
                    "arguments": "{}",
                }
            )
            await asyncio.wait_for(started.wait(), timeout=0.5)
            await socket.close()
            await client._receive_task
            await client.disconnect(
                drain_timeout_seconds=0.5, idle_timeout_seconds=0.01
            )
            assert completed.is_set()
        finally:
            await client.disconnect()

    asyncio.run(_exercise())


def test_tool_with_slow_cancel_cleanup_does_not_hold_up_disconnect(
    monkeypatch,
) -> None:
    """A tool whose cancellation cleanup is slow must not stall teardown."""

    async def _exercise() -> float:
        fake_ws = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return fake_ws

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        tool_started = asyncio.Event()
        release = asyncio.Event()

        async def _stubborn_tool(_name: str, _args: dict) -> dict:
            tool_started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                # Slow cleanup that ignores the deadline (a subprocess reap,
                # a remote cancel); stands in for a tool that never finishes.
                await release.wait()
                raise
            return {"ok": True}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _stubborn_tool
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await fake_ws.feed(
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "lookup",
                "arguments": "{}",
            }
        )
        await asyncio.wait_for(tool_started.wait(), timeout=1.0)
        started = time.monotonic()
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
        finally:
            release.set()
        assert fake_ws.closed, "socket left open behind a stuck tool"
        return time.monotonic() - started

    elapsed = asyncio.run(_exercise())
    assert elapsed < oc._TOOL_CANCEL_GRACE_SECONDS + 0.5


def test_straggler_tool_output_never_reaches_a_reconnected_socket(
    monkeypatch,
) -> None:
    """A tool that outlives disconnect() must not answer on the next connection."""

    async def _exercise() -> list[dict]:
        sockets: list[_QueuedWebSocket] = []

        async def _fake_connect(*_a, **_k):
            sockets.append(_QueuedWebSocket())
            return sockets[-1]

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        tool_started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def _swallowing_tool(_name: str, _args: dict) -> dict:
            tool_started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await release.wait()  # swallows the cancel and returns
            return {"ok": True}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _swallowing_tool
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await sockets[0].feed(
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "lookup",
                "arguments": "{}",
            }
        )
        await asyncio.wait_for(tool_started.wait(), timeout=1.0)
        (straggler,) = client._tool_tasks
        straggler.add_done_callback(lambda _t: finished.set())
        await client.disconnect()
        await client.connect()
        new_socket = sockets[-1]
        new_socket.sent.clear()
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=1.0)
        await client.disconnect()
        return new_socket.sent

    sent = asyncio.run(_exercise())
    assert not [e for e in sent if e.get("type") != "session.update"], sent


def test_background_result_from_a_tool_reaches_the_reconnected_socket(
    monkeypatch,
) -> None:
    """A subagent spawned by a tool delivers its result after a reconnect."""

    async def _exercise() -> list[dict]:
        sockets: list[_QueuedWebSocket] = []

        async def _fake_connect(*_a, **_k):
            sockets.append(_QueuedWebSocket())
            return sockets[-1]

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
        )
        client = OpenAIRealtimeClient(api_key="k")
        release = asyncio.Event()
        background: list[asyncio.Task] = []

        async def _deliver() -> None:
            await release.wait()
            await client.inject_message("answer")

        async def _dispatching_tool(_name: str, _args: dict) -> dict:
            # Like tool_bridge's async subagent: the task copies this context.
            background.append(asyncio.create_task(_deliver()))
            return {"status": "dispatched"}

        client.on_function_call = _dispatching_tool
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await sockets[0].feed(
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "subagent",
                "arguments": "{}",
            }
        )
        for _ in range(50):
            if background:
                break
            await asyncio.sleep(0.01)
        await client.disconnect()
        await client.connect()
        new_socket = sockets[-1]
        new_socket.sent.clear()
        release.set()
        await asyncio.wait_for(background[0], timeout=1.0)
        await client.disconnect()
        return new_socket.sent

    sent = asyncio.run(_exercise())
    assert [e["type"] for e in sent if e["type"] != "session.update"] == [
        "conversation.item.create",
        "response.create",
    ], sent


def test_tool_finishing_during_hangup_drain_requests_no_reply(monkeypatch) -> None:
    """gptme/gptme-contrib#2972 (#2907): a tool that completes after hangup
    still records its output, but must not ask for a reply nobody will hear
    (it would be generated, billed and persisted as an unheard turn)."""

    async def _exercise() -> list[dict]:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        started = asyncio.Event()
        release = asyncio.Event()

        async def _tool(_name: str, _args: dict) -> dict:
            started.set()
            await release.wait()
            return {"ok": True}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r1"}}
        )
        await socket.feed(
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "lookup",
                "arguments": "{}",
            }
        )
        await asyncio.wait_for(started.wait(), timeout=0.5)
        server = VoiceServer.__new__(VoiceServer)
        teardown = asyncio.create_task(
            VoiceServer._disconnect_realtime_client(server, client)
        )
        await asyncio.sleep(0.05)  # hangup drain is running
        release.set()
        await socket.feed(
            {
                "type": "response.done",
                "response": {"id": "r1", "status": "completed", "usage": USAGE},
            }
        )
        await asyncio.wait_for(teardown, timeout=5)
        return socket.sent

    sent = asyncio.run(_exercise())
    outputs = [
        e["item"]["call_id"]
        for e in sent
        if e["type"] == "conversation.item.create"
        and e["item"]["type"] == "function_call_output"
    ]
    assert outputs == ["c1"], "the tool's output must still be recorded"
    assert "response.create" not in [e["type"] for e in sent]


def test_subagent_cancel_waits_for_dispatch_in_same_response(monkeypatch) -> None:
    """gptme/gptme-contrib#2972 (#2907): tool calls run concurrently, so a
    ``subagent_cancel`` emitted right after ``subagent`` could otherwise run
    before the dispatch registers the subagent it is meant to stop."""

    async def _exercise() -> list[tuple[str, list[str]]]:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        registered: list[str] = []
        seen: list[tuple[str, list[str]]] = []

        async def _tool(name: str, _args: dict) -> dict:
            if name == "subagent":
                await asyncio.sleep(0.05)  # a suspension before registration
                registered.append("task-1")
                seen.append((name, list(registered)))
                return {"status": "dispatched"}
            seen.append((name, list(registered)))
            return {"status": "cancelled" if registered else "not_found"}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        await client.connect()
        try:
            for call_id, name in (("c1", "subagent"), ("c2", "subagent_cancel")):
                await socket.feed(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": call_id,
                        "name": name,
                        "arguments": "{}",
                    }
                )
            for _ in range(100):
                if len(seen) == 2:
                    break
                await asyncio.sleep(0.01)
            return seen
        finally:
            await client.disconnect()

    seen = asyncio.run(_exercise())
    assert seen == [("subagent", ["task-1"]), ("subagent_cancel", ["task-1"])]


def test_subagent_cancel_wait_is_bounded_and_reset_on_disconnect(monkeypatch) -> None:
    """A stalled ``subagent`` dispatch must not block ``subagent_cancel``
    forever, and a straggler must not leak across ``disconnect()``."""

    async def _exercise() -> tuple[list[str], int]:
        socket = _QueuedWebSocket()

        async def _fake_connect(*_a, **_k):
            return socket

        monkeypatch.setattr(oc.websockets, "connect", _fake_connect)
        monkeypatch.setattr(oc, "_TYPED_CANCEL_WAIT_SECONDS", 0.05)
        seen: list[str] = []

        async def _tool(name: str, _args: dict) -> dict:
            if name == "subagent":
                await asyncio.sleep(3600)  # stalls before returning a receipt
            seen.append(name)
            return {"status": "cancelled"}

        client = OpenAIRealtimeClient(api_key="k")
        client.on_function_call = _tool
        await client.connect()
        try:
            for call_id, name in (("c1", "subagent"), ("c2", "subagent_cancel")):
                await socket.feed(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": call_id,
                        "name": name,
                        "arguments": "{}",
                    }
                )
            for _ in range(100):
                if seen:
                    break
                await asyncio.sleep(0.01)
        finally:
            await client.disconnect()
        return seen, len(client._subagent_dispatch_tasks)

    seen, leftover = asyncio.run(_exercise())
    assert seen == ["subagent_cancel"]
    assert leftover == 0

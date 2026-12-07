"""Teardown drain must wait for an in-flight reply's usage (gptme/gptme-contrib#2869)."""

import asyncio
import json
import time

from gptme_voice.realtime import server as srv
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient
from gptme_voice.realtime.server import VoiceServer


class _QueuedWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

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


def _run_hangup(monkeypatch, done_delay: float) -> list[dict]:
    async def _exercise() -> list[dict]:
        fake_ws = _QueuedWebSocket()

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
        await fake_ws.feed({"type": "response.created", "response": {"id": "r1"}})
        await asyncio.sleep(0.01)

        async def _late_done() -> None:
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
        await VoiceServer._disconnect_realtime_client(server, client)
        await late
        return got

    return asyncio.run(_exercise())


def test_reply_in_flight_at_hangup_has_its_usage_reported(monkeypatch) -> None:
    """response.done lands after the idle cutoff but inside the hard drain cap."""
    delay = 0.4
    assert srv._CALL_END_IDLE_TIMEOUT_SECONDS < delay
    assert srv._CALL_END_DRAIN_TIMEOUT_SECONDS > delay
    got = _run_hangup(monkeypatch, delay)
    assert [r["id"] for r in got] == ["r1"], "in-flight reply's usage never billed"


def test_reply_in_flight_drain_still_bounded_by_hard_cap(monkeypatch) -> None:
    """A reply that never finishes cannot hold teardown past the hard cap."""
    started = time.monotonic()
    got = _run_hangup(monkeypatch, srv._CALL_END_DRAIN_TIMEOUT_SECONDS + 0.5)
    # The socket closed at the hard cap, before response.done arrived.
    assert got == []
    elapsed = time.monotonic() - started
    assert elapsed < srv._CALL_END_DRAIN_TIMEOUT_SECONDS + 0.5 + 1.0

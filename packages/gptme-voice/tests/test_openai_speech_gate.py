"""Speech gate: model-directed turn-taking (see OpenAIRealtimeClient._run_speech_gate)."""

import asyncio
import base64
import json

import pytest
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig

from .test_openai_client import _connect_with, _QueuedWebSocket
from .voice_fakes import _FakeWebSocket

# ── Speech gate: model-directed turn-taking ────────────────────────────────


def _gate_done(tag: str, text: str, status: str = "completed") -> dict:
    return {
        "type": "response.done",
        "response": {
            "status": status,
            "metadata": {"gptme_speech_gate": tag},
            "output": [
                {"type": "message", "content": [{"type": "text", "text": text}]}
            ],
        },
    }


async def _gated_client(fake_ws, **kwargs) -> OpenAIRealtimeClient:
    client = await _connect_with(
        fake_ws, session_config=SessionConfig(speech_gate=True), **kwargs
    )
    fake_ws.sent.clear()
    return client


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _response_creates(fake_ws) -> list[dict]:
    return [e for e in fake_ws.sent if e["type"] == "response.create"]


def test_speech_gate_turns_off_server_created_replies() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _connect_with(
            fake_ws, session_config=SessionConfig(speech_gate=True)
        )
        await client.disconnect()
        turn = fake_ws.sent[0]["session"]["audio"]["input"]["turn_detection"]
        assert turn["create_response"] is False

    asyncio.run(_exercise())


def test_speech_gate_quiet_requests_no_reply_and_skips_lifecycle() -> None:
    """The 2026-12-13 failure: a request for quiet must produce no reply."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        started: list[bool] = []
        client = await _gated_client(
            fake_ws, on_response_start=lambda: started.append(True)
        )
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        [gate] = _response_creates(fake_ws)
        assert gate["response"]["conversation"] == "none"
        assert gate["response"]["output_modalities"] == ["text"]
        tag = gate["response"]["metadata"]["gptme_speech_gate"]

        await client._handle_event(
            {
                "type": "response.created",
                "response": {"metadata": {"gptme_speech_gate": tag}},
            }
        )
        await client._handle_event(_gate_done(tag, "QUIET"))
        await _settle()
        assert _response_creates(fake_ws) == [gate]
        assert started == []
        assert client.responding is False
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_speak_requests_the_audio_reply() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        await client._handle_event(_gate_done(tag, "SPEAK"))
        await _settle()
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_newer_turn_supersedes_older_decision() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        # The older turn's gate never runs: only the latest turn is asked about.
        creates = _response_creates(fake_ws)
        assert len(creates) == 1
        await client._handle_event(
            _gate_done(creates[0]["response"]["metadata"]["gptme_speech_gate"], "SPEAK")
        )
        await _settle()
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_second_gate_is_not_sent_while_the_first_is_in_flight() -> None:
    """xAI rejects a response.create during another response; a lost gate fails open."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        first = _response_creates(fake_ws)[0]["response"]["metadata"][
            "gptme_speech_gate"
        ]
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        assert len(_response_creates(fake_ws)) == 1  # still one request in flight
        await client._handle_event(_gate_done(first, "SPEAK"))
        await _settle()
        second = _response_creates(fake_ws)[1]["response"]["metadata"][
            "gptme_speech_gate"
        ]
        await client._handle_event(_gate_done(second, "QUIET"))
        await _settle()
        # The latest turn asked for quiet, and no reply leaked from the first.
        assert len(_response_creates(fake_ws)) == 2
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_caller_resuming_speech_supersedes_pending_gate() -> None:
    """A SPEAK for a turn the caller has since resumed must not talk over them."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        # The caller resumes during the gate; the commit for the new turn is not in yet.
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event(_gate_done(tag, "SPEAK"))
        await _settle()
        assert len(_response_creates(fake_ws)) == 1  # only the gate itself
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_response_usage_is_reported_for_billing() -> None:
    """Gate responses cost the provider money, so gateway usage must see them."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        usage: list[dict] = []
        client = await _gated_client(fake_ws)
        client.on_response_usage = usage.append
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        done = _gate_done(tag, "QUIET")
        done["response"]["usage"] = {"input_tokens": 120, "output_tokens": 2}
        await client._handle_event(done)
        await _settle()
        assert usage == [done["response"]]
        await client.disconnect()

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("text", "decision"),
    [
        ("QUIET", "quiet"),
        ("Quiet.", "quiet"),
        ("SPEAK", "speak"),
        ("SPEAK (the caller is no longer asking for quiet)", None),
        ("quiet or speak?", None),
        ("quietly", None),
        ("", None),
    ],
)
def test_speech_gate_decision_is_a_whole_word_not_a_substring(
    text: str, decision: str | None
) -> None:
    from gptme_voice.realtime.speech_gate import (
        speech_gate_decision as _speech_gate_decision,
    )

    assert _speech_gate_decision(_gate_done("1", text)["response"]) == decision


def test_typed_message_waits_for_an_in_flight_gate() -> None:
    """xAI rejects a response.create while the gate is generating."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        loop = asyncio.get_running_loop()
        waiter = asyncio.create_task(client._cancel_until_idle(loop.time() + 2.0))
        await asyncio.sleep(0.1)
        assert not waiter.done()  # the gate is still generating
        await client._handle_event(_gate_done(tag, "QUIET"))
        assert await asyncio.wait_for(waiter, 1.0) is False
        await client.disconnect()

    asyncio.run(_exercise())


def test_disconnect_waits_for_gate_usage_inside_the_drain_window() -> None:
    """A gate finishing after the first idle timeout is still billed."""

    async def _exercise() -> None:
        fake_ws = _QueuedWebSocket()
        usage: list[dict] = []

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = OpenAIRealtimeClient(
                api_key="test-key", session_config=SessionConfig(speech_gate=True)
            )
            client.on_response_usage = usage.append
            await client.connect()
            await client._handle_event({"type": "session.updated"})
            await fake_ws.feed({"type": "input_audio_buffer.committed"})
            await asyncio.sleep(0.01)
            gate = next(e for e in fake_ws.sent if e["type"] == "response.create")
            tag = gate["response"]["metadata"]["gptme_speech_gate"]

            async def _late_gate_done() -> None:
                await asyncio.sleep(0.3)  # well past the 0.05s idle timeout
                done = _gate_done(tag, "QUIET")
                done["response"]["usage"] = {"input_tokens": 9}
                await fake_ws.feed(done)

            late = asyncio.create_task(_late_gate_done())
            await client.disconnect(
                drain_timeout_seconds=1.0, idle_timeout_seconds=0.05
            )
            await late
        assert [u["usage"] for u in usage] == [{"input_tokens": 9}]

    asyncio.run(_exercise())


def test_speech_gate_cancelled_decision_requests_no_reply() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        await client._handle_event(_gate_done(tag, "", status="cancelled"))
        await _settle()
        assert len(_response_creates(fake_ws)) == 1
        await client.disconnect()

    asyncio.run(_exercise())


@pytest.mark.parametrize("answer", [None, "maybe"])
def test_speech_gate_fails_open(
    monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    """No decision (timeout) or an unclear one answers the turn as before."""
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_TIMEOUT_SECONDS", 0.01
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_CANCEL_WAIT_SECONDS", 0.01
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        if answer is not None:
            tag = _response_creates(fake_ws)[0]["response"]["metadata"][
                "gptme_speech_gate"
            ]
            await client._handle_event(_gate_done(tag, answer))
        await asyncio.sleep(0.05)
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_off_by_default_sends_nothing_on_commit() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _connect_with(fake_ws, session_config=SessionConfig())
        fake_ws.sent.clear()
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        assert fake_ws.sent == []
        await client.disconnect()

    asyncio.run(_exercise())


async def _pending_gate(client, fake_ws, response_id: str = "resp-gate") -> str:
    """Commit a turn and let the provider start (not finish) its gate response."""
    await client._handle_event({"type": "input_audio_buffer.committed"})
    await _settle()
    tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
    await client._handle_event(
        {
            "type": "response.created",
            "response": {"id": response_id, "metadata": {"gptme_speech_gate": tag}},
        }
    )
    return tag


def test_timed_out_gate_is_cancelled_before_the_fail_open_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """xAI rejects the reply while the gate still generates: cancel, then reply."""
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_TIMEOUT_SECONDS", 0.02
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        await asyncio.sleep(0.1)  # past the timeout, gate still generating
        assert {"type": "response.cancel", "response_id": "resp-gate"} in fake_ws.sent
        assert len(_response_creates(fake_ws)) == 1  # no reply while it generates
        done = _gate_done(tag, "", status="cancelled")
        done["response"]["id"] = "resp-gate"
        await client._handle_event(done)
        await asyncio.sleep(0.1)
        # The cancelled gate is not a decision (the turn is answered), and the
        # reply follows the provider's confirmation.
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_slow_cancelled_gate_blocks_the_reply_until_it_confirms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel ack slower than the cancel wait must not release the reply early."""
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_TIMEOUT_SECONDS", 0.02
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_CANCEL_WAIT_SECONDS", 0.02
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        await asyncio.sleep(0.3)  # well past timeout + cancel wait, no confirmation
        assert len(_response_creates(fake_ws)) == 1  # reply still held back
        done = _gate_done(tag, "", status="cancelled")
        done["response"]["id"] = "resp-gate"
        await client._handle_event(done)
        await asyncio.sleep(0.1)
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_unconfirmed_cancelled_gate_fails_open_after_the_done_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_TIMEOUT_SECONDS", 0.02
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_CANCEL_WAIT_SECONDS", 0.02
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_DONE_WAIT_SECONDS", 0.1
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await _pending_gate(client, fake_ws)
        await asyncio.sleep(0.5)  # the provider never confirms the cancel
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_typed_message_is_delivered_when_the_gate_outlasts_the_typed_deadline() -> None:
    """A slow gate (3s) outlives the typed cancel deadline (2s); the text must not be lost."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        loop = asyncio.get_running_loop()
        # The typed deadline expires while the gate is still generating.
        waiter = asyncio.create_task(client._cancel_until_idle(loop.time() + 0.05))
        await asyncio.sleep(0.15)
        assert not waiter.done()
        await client._handle_event(_gate_done(tag, "QUIET"))
        assert await asyncio.wait_for(waiter, 1.0) is False  # no TimeoutError
        await client.disconnect()

    asyncio.run(_exercise())


def test_tool_follow_up_waits_for_an_in_flight_gate() -> None:
    """A tool finishing mid-gate must not request its reply into the gate."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _on_function_call(_name: str, _arguments: dict) -> dict:
            return {"ok": True}

        client = await _gated_client(fake_ws, on_function_call=_on_function_call)
        tag = await _pending_gate(client, fake_ws)
        call = asyncio.create_task(
            client._handle_event(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "call-1",
                    "name": "lookup",
                    "arguments": json.dumps({}),
                }
            )
        )
        await asyncio.sleep(0.15)
        assert len(_response_creates(fake_ws)) == 1  # only the gate itself
        await client._handle_event(_gate_done(tag, "QUIET"))
        await asyncio.wait_for(call, 1.0)
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_injected_message_waits_for_an_in_flight_gate() -> None:
    """Subagent results are delivered with a reply request, which a gate would block."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        inject = asyncio.create_task(client.inject_message("result"))
        await asyncio.sleep(0.15)
        assert len(_response_creates(fake_ws)) == 1
        await client._handle_event(_gate_done(tag, "QUIET"))
        await asyncio.wait_for(inject, 1.0)
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_gate_audio_counts_toward_the_reply_budget() -> None:
    """xAI speaks the gate answer; the dropped audio still bills, so it is capped."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        client.max_reply_audio_bytes = 10
        await _pending_gate(client, fake_ws)
        chunk = {
            "type": "response.output_audio.delta",
            "response_id": "resp-gate",
            "delta": base64.b64encode(b"\x00" * 6).decode(),
        }
        played: list[bytes] = []
        client.on_audio = played.append
        await client._handle_event(chunk)
        assert not any(e["type"] == "response.cancel" for e in fake_ws.sent)
        await client._handle_event(chunk)  # 12 > 10
        await client._handle_event(chunk)  # already cancelled
        cancels = [e for e in fake_ws.sent if e["type"] == "response.cancel"]
        assert cancels == [{"type": "response.cancel", "response_id": "resp-gate"}]
        assert played == []  # the caller never hears the gate
        await client.disconnect()

    asyncio.run(_exercise())


def test_typed_message_survives_a_gate_that_speaks_after_the_typed_deadline() -> None:
    """The gate's own reply request must not find the typed deadline already spent."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        loop = asyncio.get_running_loop()
        waiter = asyncio.create_task(client._cancel_until_idle(loop.time() + 0.05))
        await asyncio.sleep(0.15)  # past the typed deadline, gate still generating
        await client._handle_event(_gate_done(tag, "SPEAK"))
        await asyncio.sleep(0.15)
        assert not waiter.done()  # the gate's reply is requested: wait, don't raise
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event({"type": "response.done", "response": {}})
        assert await asyncio.wait_for(waiter, 1.0) is False  # no TimeoutError
        await client.disconnect()

    asyncio.run(_exercise())


def test_injected_message_and_gate_reply_are_not_requested_together() -> None:
    """A SPEAK gate and an injected result must not both request a reply."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        tag = await _pending_gate(client, fake_ws)
        inject = asyncio.create_task(client.inject_message("result"))
        await asyncio.sleep(0.05)
        await client._handle_event(_gate_done(tag, "SPEAK"))
        await asyncio.sleep(0.2)
        assert len(_response_creates(fake_ws)) == 2  # the gate + the injection only
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.wait_for(inject, 1.0)
        await asyncio.sleep(0.2)
        # The injected reply already answered the turn: no second reply follows.
        assert len(_response_creates(fake_ws)) == 2
        await client.disconnect()

    asyncio.run(_exercise())


def test_disconnect_cancels_a_gate_still_generating_at_the_drain_deadline() -> None:
    """Closing the socket would drop the gate's response.done, and its usage."""

    async def _exercise() -> None:
        fake_ws = _QueuedWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = OpenAIRealtimeClient(
                api_key="test-key", session_config=SessionConfig(speech_gate=True)
            )
            await client.connect()
            await client._handle_event({"type": "session.updated"})
            await fake_ws.feed({"type": "input_audio_buffer.committed"})
            await asyncio.sleep(0.01)
            gate = next(e for e in fake_ws.sent if e["type"] == "response.create")
            tag = gate["response"]["metadata"]["gptme_speech_gate"]
            await fake_ws.feed(
                {
                    "type": "response.created",
                    "response": {
                        "id": "resp-gate",
                        "metadata": {"gptme_speech_gate": tag},
                    },
                }
            )
            await asyncio.sleep(0.01)
            await client.disconnect(
                drain_timeout_seconds=0.1, idle_timeout_seconds=0.05
            )
        assert {"type": "response.cancel", "response_id": "resp-gate"} in fake_ws.sent

    asyncio.run(_exercise())


def test_injected_message_is_not_requested_into_a_still_generating_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply that outlasts the wait must not get a response.create it will reject."""
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._INJECT_REPLY_WAIT_SECONDS", 0.05
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "response.created", "response": {}})
        await client.inject_message("result")  # reply never finishes inside the wait
        assert _response_creates(fake_ws) == []
        # The item is in context; the announcement follows once the reply is done.
        assert any(e["type"] == "conversation.item.create" for e in fake_ws.sent)
        await client.disconnect()

    asyncio.run(_exercise())


def test_injected_message_waits_past_the_typed_deadline_for_a_long_reply() -> None:
    """A reply running longer than the typed cancel deadline still gets the announcement."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "response.created", "response": {}})
        inject = asyncio.create_task(client.inject_message("result"))
        await asyncio.sleep(2.2)  # past _TYPED_CANCEL_WAIT_SECONDS
        assert _response_creates(fake_ws) == []
        await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.wait_for(inject, 1.0)
        assert _response_creates(fake_ws) == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_gate_waits_for_an_active_reply_before_it_is_sent() -> None:
    """An injected reply is generating when the caller's turn commits: xAI would
    reject the gate's response.create, and its timeout would then fail open."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        assert _response_creates(fake_ws) == []  # gate held back
        await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.sleep(0.1)
        [gate] = _response_creates(fake_ws)
        assert gate["response"]["conversation"] == "none"
        await client.disconnect()

    asyncio.run(_exercise())


def test_injected_message_is_not_requested_after_disconnect_begins() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "response.created", "response": {}})
        inject = asyncio.create_task(client.inject_message("result"))
        await _settle()
        client._closing = True  # disconnect() has begun
        await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.wait_for(inject, 1.0)
        assert _response_creates(fake_ws) == []
        await client.disconnect()

    asyncio.run(_exercise())


def test_speak_does_not_request_a_second_reply_after_an_injected_one() -> None:
    """An injected reply sent while the gate decides already answers the turn."""

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await _settle()
        tag = _response_creates(fake_ws)[0]["response"]["metadata"]["gptme_speech_gate"]
        await client._send_event("response.create", {})  # the injected reply
        await client._handle_event(_gate_done(tag, "SPEAK"))
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.sleep(0.1)
        assert _response_creates(fake_ws)[1:] == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_speech_gate_send_that_stalls_falls_back_to_answering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._SPEECH_GATE_TIMEOUT_SECONDS", 0.05
    )

    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()
        client = await _gated_client(fake_ws)
        real_send = fake_ws.send

        async def _stalled(data: str) -> None:
            if json.loads(data).get("response", {}).get("conversation") == "none":
                await asyncio.sleep(10)
            await real_send(data)

        fake_ws.send = _stalled  # type: ignore[method-assign]
        await client._handle_event({"type": "input_audio_buffer.committed"})
        await asyncio.sleep(0.3)
        assert client._speech_gates == {}  # not retained, so nothing waits on it
        assert _response_creates(fake_ws) == [{"type": "response.create"}]
        await client.disconnect()

    asyncio.run(_exercise())


def test_drain_is_bounded_when_the_gate_cancel_send_blocks() -> None:
    """Socket backpressure on the gate cancel must not hang disconnect."""

    async def _exercise() -> None:
        fake_ws = _QueuedWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            client = OpenAIRealtimeClient(
                api_key="test-key", session_config=SessionConfig(speech_gate=True)
            )
            await client.connect()
            await client._handle_event({"type": "session.updated"})
            await fake_ws.feed({"type": "input_audio_buffer.committed"})
            await asyncio.sleep(0.01)
            gate = next(e for e in fake_ws.sent if e["type"] == "response.create")
            tag = gate["response"]["metadata"]["gptme_speech_gate"]
            await fake_ws.feed(
                {
                    "type": "response.created",
                    "response": {
                        "id": "resp-gate",
                        "metadata": {"gptme_speech_gate": tag},
                    },
                }
            )
            await asyncio.sleep(0.01)
            real_send = fake_ws.send

            async def _blocked_send(raw: str) -> None:
                if json.loads(raw)["type"] == "response.cancel":
                    await asyncio.Event().wait()  # backpressure: never completes
                await real_send(raw)

            fake_ws.send = _blocked_send  # type: ignore[method-assign]
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(
                client.disconnect(drain_timeout_seconds=0.1, idle_timeout_seconds=0.05),
                5.0,
            )
            # Drain cap + one cancel grace + the response.cancel grace, not the
            # (unbounded) blocked send.
            assert asyncio.get_running_loop().time() - started < 1.5

    asyncio.run(_exercise())

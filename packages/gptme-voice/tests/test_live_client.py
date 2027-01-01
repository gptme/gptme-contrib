import asyncio
import base64
import json

import pytest
from gptme_voice.realtime import live_client
from gptme_voice.realtime.live_client import GPTLiveClient
from gptme_voice.realtime.openai_client import SessionConfig


class _QueueWebSocket:
    """Fake socket: the test pushes provider events, the client's sends are kept."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.inbox: asyncio.Queue[str | None] = asyncio.Queue()

    def push(self, event: dict) -> None:
        self.inbox.put_nowait(json.dumps(event))

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def __aiter__(self) -> "_QueueWebSocket":
        return self

    async def __anext__(self) -> str:
        message = await self.inbox.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def close(self) -> None:
        self.inbox.put_nowait(None)

    def types(self) -> list[str]:
        return [event["type"] for event in self.sent]


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _connected(mp: pytest.MonkeyPatch, cfg: SessionConfig | None = None):
    ws = _QueueWebSocket()

    async def _fake_connect(*_args, **_kwargs):
        return ws

    mp.setattr(live_client.OpenAIRealtimeClient, "_build_tools", lambda self: [])
    mp.setattr("gptme_voice.realtime.openai_client.websockets.connect", _fake_connect)
    client = GPTLiveClient(api_key="test-key", session_config=cfg or SessionConfig())
    await client.connect()
    return client, ws


def _audio(seconds: float, *, loud: bool) -> dict:
    """One output frame of 24 kHz pcm16."""
    sample = b"\x00\x10" if loud else b"\x05\x00"
    pcm = sample * int(24000 * seconds)
    return {
        "type": "session.output_audio.delta",
        "delta": base64.b64encode(pcm).decode(),
    }


def _said(text: str) -> dict:
    return {"type": "session.output_transcript.delta", "delta": text}


def _heard(text: str) -> dict:
    return {"type": "session.input_transcript.delta", "delta": text}


def _delegate(kind: str, **fields) -> dict:
    return {"type": "response.event", "event": {"type": kind, **fields}}


def _call(call_id: str, name: str) -> dict:
    item = {"type": "function_call", "call_id": call_id, "name": name}
    return _delegate("response.output_item.done", item=item)


def test_session_start_replaces_session_update() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            assert ws.types() == ["session.start"]
            session = ws.sent[0]["session"]
            assert session["model"] == "gpt-live-1.2"
            assert session["audio"]["format"] == {"type": "audio/pcm", "rate": 24000}
            assert session["delegation"] == {
                "type": "responses",
                "responses": {"model": "gpt-5.4-mini"},
            }
            # Only documented fields: GPT-Live rejects unknown ones.
            assert set(session) == {"model", "instructions", "audio", "delegation"}
            await client.disconnect()

    asyncio.run(_run())


def test_twilio_ulaw_maps_to_pcmu_and_tools_go_to_the_delegate() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            tool = {"type": "function", "name": "get_time", "parameters": {}}
            mp.setattr(
                live_client.OpenAIRealtimeClient, "_build_tools", lambda self: [tool]
            )
            ws = _QueueWebSocket()

            async def _fake_connect(*_args, **_kwargs):
                return ws

            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            cfg = SessionConfig(
                input_format="g711_ulaw",
                output_format="g711_ulaw",
                input_sample_rate=8000,
                output_sample_rate=8000,
            )
            client = GPTLiveClient(api_key="k", session_config=cfg, delegate_model="m")
            await client.connect()
            session = ws.sent[0]["session"]
            assert session["audio"]["format"] == {"type": "audio/pcmu", "rate": 8000}
            assert session["delegation"]["responses"] == {"model": "m", "tools": [tool]}
            # The voice model is not shown the tools, so it is told about them.
            assert "runs them for you: get_time." in session["instructions"]
            assert "QUIET ON REQUEST" in session["instructions"]
            assert "to wait" not in session["instructions"]
            assert "instruction or correction" in session["instructions"]
            await client.disconnect()

    asyncio.run(_run())


def test_audio_waits_for_session_started_and_is_translated() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            received: list[bytes] = []
            client.on_audio = received.append
            await client.send_audio(b"\x01\x02")  # before ready: buffered
            assert ws.types() == ["session.start"]

            ws.push({"type": "session.started", "session": {"id": "live_1"}})
            ws.push(
                {
                    "type": "session.output_audio.delta",
                    "delta": base64.b64encode(b"out!" * 6000).decode(),
                }
            )
            await _settle()
            assert ws.sent[1] == {
                "type": "session.input_audio.append",
                "audio": base64.b64encode(b"\x01\x02").decode(),
            }
            assert received == [b"out!" * 6000]
            await client.disconnect()

    asyncio.run(_run())


def test_tool_output_waits_for_delegate_completion_then_continues() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            calls: list[tuple[str, dict]] = []

            def _on_call(name: str, args: dict) -> dict:
                calls.append((name, args))
                return {"time": "10:42"}

            client.on_function_call = _on_call
            ws.push({"type": "session.started", "session": {}})
            ws.push({"type": "response.event", "event": {"type": "response.created"}})
            ws.push(
                {
                    "type": "response.event",
                    "delegation_id": "item_1",
                    "event": {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "get_time",
                            "arguments": '{"tz": "CET"}',
                        },
                    },
                }
            )
            await _settle()
            assert calls == [("get_time", {"tz": "CET"})]
            # Sent before the delegate run completes, the output is ignored.
            assert "response.item.create" not in ws.types()

            ws.push({"type": "response.event", "event": {"type": "response.completed"}})
            await _settle()
            assert ws.types()[-2:] == ["response.item.create", "response.create"]
            assert ws.sent[-2]["item"] == {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": json.dumps({"time": "10:42"}),
            }
            await client.disconnect()

    asyncio.run(_run())


def test_delegate_runs_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A wrong or missing tool call must be traceable to what the delegate did."""

    def _delegate(event: dict) -> dict:
        return {"type": "response.event", "delegation_id": "item_7", "event": event}

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            client.on_function_call = lambda name, args: {"status": "hanging_up"}
            ws.push({"type": "session.started", "session": {}})
            ws.push(_delegate({"type": "response.created"}))
            ws.push(
                _delegate(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "No tool."},
                                {"type": "refusal", "refusal": "Not allowed."},
                            ],
                        },
                    }
                )
            )
            ws.push(_delegate({"type": "response.completed"}))
            ws.push(_delegate({"type": "response.created"}))
            # A message can be a preamble to a tool call in the same run.
            ws.push(
                _delegate(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": "Goodbye."},
                            ],
                        },
                    }
                )
            )
            ws.push(
                _delegate(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "function_call",
                            "call_id": "call_9",
                            "name": "hangup",
                            "arguments": '{"reason": "caller said goodbye"}',
                        },
                    }
                )
            )
            ws.push(
                _delegate(
                    {
                        "type": "response.failed",
                        "response": {"status": "failed", "error": {"code": "x"}},
                    }
                )
            )
            await _settle()
            await client.disconnect()

    with caplog.at_level("INFO", logger=live_client.__name__):
        asyncio.run(_run())
    lines = [r.getMessage() for r in caplog.records if "delegate run" in r.getMessage()]
    assert lines == [
        "GPT-Live delegate run 1 started (delegation item_7)",
        "GPT-Live delegate run 1 replied: No tool. Not allowed.",
        "GPT-Live delegate run 2 started (delegation item_7)",
        "GPT-Live delegate run 2 replied: Goodbye.",
        'GPT-Live delegate run 2 called hangup {"reason": "caller said goodbye"}',
        "GPT-Live delegate run 2 ended response.failed: "
        '{"status": "failed", "error": {"code": "x"}}',
    ]


def test_transcripts_are_segmented_by_turn() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            users: list[tuple[str, str]] = []
            ais: list[str] = []
            deltas: list[str] = []
            speech: list[bool] = []
            client.on_user_transcript = lambda text, item_id: users.append(
                (text, item_id)
            )
            client.on_ai_transcript = ais.append
            client.on_transcript = deltas.append
            client.on_speech_started = lambda: speech.append(True)
            ws.push({"type": "session.started", "session": {}})
            for event in (_heard(" Hi"), _heard(" there"), _said(" Hello"), _said(".")):
                ws.push(event)
            ws.push(_audio(1.5, loud=True))
            ws.push(_heard(" Bye"))
            await _settle()
            assert users == [("Hi there", "live_user_1")]
            assert ais == ["Hello."]
            assert deltas == [" Hello", "."]
            assert speech == [True, True]

            # No done events: the open turn is delivered at disconnect.
            await client.disconnect()
            assert users[-1] == ("Bye", "live_user_2")

    asyncio.run(_run())


def test_a_waiting_message_goes_in_once_the_caller_has_been_answered() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            ws.push(_heard("One more thing"))
            await _settle()
            task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
            await _settle()
            assert ws.types() == ["session.start"]
            ws.push(_said("Sure."))
            ws.push(_audio(0.5, loud=True))
            await _settle()
            # Handed over now, the reply under way would not count as covering it.
            assert ws.types() == ["session.start"]
            ws.push(_audio(1.0, loud=False))
            await asyncio.wait_for(task, 2)
            assert ws.types() == ["session.start", "session.commentary.append"]
            await client.disconnect()

    asyncio.run(_run())


def test_a_caller_who_answers_in_the_quiet_tail_heard_the_reply() -> None:
    """The reply is still open then, and its silence may still be queued."""
    import audioop
    from types import SimpleNamespace

    from gptme_voice.realtime import playback as playback_module
    from gptme_voice.realtime.playback import TwilioPlayback, is_quiet

    async def _run(speech_seconds: float) -> int:
        with pytest.MonkeyPatch.context() as mp:
            clock = SimpleNamespace(now=1000.0)
            mp.setattr(
                playback_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
            )
            client, ws = await _connected(mp)
            playback = TwilioPlayback(None, "MZ-test")

            async def _on_audio(pcm: bytes) -> None:
                narrow, _ = audioop.ratecv(pcm, 2, 1, 24000, 8000, None)
                mulaw = audioop.lin2ulaw(narrow, 2)
                playback.audio_sent(len(mulaw), quiet=is_quiet(mulaw))

            client.on_audio = _on_audio
            client.on_response_start = playback.response_started
            client.on_response_end = playback.response_finished
            client.on_speech_started = playback.cancel_hangup
            ws.push({"type": "session.started", "session": {}})
            ws.push(_said("The brief."))
            ws.push(_audio(speech_seconds, loud=True))
            ws.push(_audio(0.5, loud=False))
            await _settle()
            clock.now += 0.15 + playback_module.PLAYOUT_LAG_SECONDS
            ws.push(_heard("Thanks"))
            await _settle()
            await client.disconnect()
            (cut,) = playback.cuts
            return cut.heard

    assert asyncio.run(_run(0.1)) == 1
    # Still speaking when the caller starts: that is a cut.
    assert asyncio.run(_run(2.0)) == 0


def test_unsupported_events_dropped_and_injected_text_becomes_commentary() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            await _settle()
            await client._send_event("response.cancel", {})
            await client._send_event("input_audio_buffer.commit", {})
            await client.inject_message("build passed")
            assert ws.types() == ["session.start", "session.commentary.append"]
            assert ws.sent[-1]["content"] == "[Subagent result]: build passed"
            assert ws.sent[-1]["delegation_id"] is None

            await client._send_event(
                "response.create", {"response": {"instructions": "Greet the caller."}}
            )
            assert ws.sent[-1] == {
                "type": "session.instructions.append",
                "content": "Greet the caller.",
                "delegation_id": None,
            }
            await client.disconnect()

    asyncio.run(_run())


def test_reply_lifecycle_follows_the_audio_stream() -> None:
    """Twilio's hangup needs reply start/end, and no audio between replies."""

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            log: list[str] = []
            client.on_response_start = lambda: log.append("start")
            client.on_response_end = lambda: log.append("end")
            client.on_audio = lambda _pcm: log.append("audio")
            client.on_speech_started = lambda: log.append("speech")
            client.on_ai_transcript = log.append
            ws.push({"type": "session.started", "session": {}})
            ws.push(_audio(0.5, loud=False))  # silence between replies: dropped
            ws.push(_heard(" Bye"))
            ws.push(_said(" Goodbye."))
            ws.push(_audio(0.5, loud=True))
            ws.push(_audio(0.5, loud=False))  # a pause inside the reply
            await _settle()
            assert log == ["speech", "start", "audio", "audio"]
            ws.push(_audio(0.5, loud=False))
            ws.push(_audio(0.5, loud=False))
            await _settle()
            assert log[4:] == ["Goodbye.", "end"]
            await client.disconnect()

    asyncio.run(_run())


def test_reply_end_also_signals_audio_end_for_local_clients() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            log: list[str] = []
            client.on_response_end = lambda: log.append("end")
            client.on_audio_end = lambda: log.append("audio_end")
            ws.push({"type": "session.started", "session": {}})
            ws.push(_said(" Hi."))
            ws.push(_audio(0.5, loud=True))
            ws.push(_audio(1.0, loud=False))
            await _settle()
            assert log == ["end", "audio_end"]
            await client.disconnect()

    asyncio.run(_run())


def test_continuation_parked_behind_another_run_is_dropped_on_hangup() -> None:
    """A continuation already waiting on the delegate must recheck the hangup."""

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            await _settle()
            client._delegate_idle.clear()  # run 1's continuation is in flight
            client._runs_to_continue.add(2)
            parked = asyncio.create_task(client._continue_run_if_answered(2))
            await _settle()
            assert not parked.done()
            client._closing = True  # the caller hangs up while it waits
            client._delegate_idle.set()  # run 1's continuation completes
            await parked
            assert "response.create" not in ws.types()
            await client.disconnect()

    asyncio.run(_run())


def test_late_caller_words_extend_the_turn_instead_of_interrupting() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            users: list[tuple[str, str]] = []
            speech: list[bool] = []
            client.on_user_transcript = lambda text, item_id: users.append(
                (text, item_id)
            )
            client.on_speech_started = lambda: speech.append(True)
            ws.push({"type": "session.started", "session": {}})
            ws.push(_heard(" Hang up"))
            ws.push(_said(" Goodbye."))
            ws.push(_audio(0.5, loud=True))
            ws.push(_heard(" now"))
            await _settle()
            assert users == [
                ("Hang up", "live_user_1"),
                ("Hang up now", "live_user_1"),
            ]
            assert len(speech) == 1

            ws.push(_audio(1.5, loud=True))
            ws.push(_heard(" Wait"))  # well into the reply: a real barge-in
            await _settle()
            assert len(speech) == 2

            # A reply nobody asked for (an injected result) answers no turn, so
            # words early in it are a barge-in, not the tail of the last turn.
            ws.push(_said(" Waiting."))
            ws.push(_audio(1.0, loud=False))
            ws.push(_said(" Build passed."))
            ws.push(_audio(0.5, loud=True))
            ws.push(_heard(" Stop"))
            await _settle()
            assert len(speech) == 3
            assert users[-1] == ("Wait", "live_user_2")
            await client.disconnect()

    asyncio.run(_run())


@pytest.mark.parametrize("last_result", [{"ok": 1}, {"status": "dispatched"}])
def test_parallel_calls_are_all_answered_before_one_continuation(last_result) -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            slow = asyncio.Event()

            async def _on_call(name: str, _args: dict) -> dict:
                if name == "subagent":
                    await slow.wait()
                    return last_result
                return {"ok": 1}

            client.on_function_call = _on_call
            ws.push({"type": "session.started", "session": {}})
            ws.push(_delegate("response.created"))
            ws.push(_call("call_1", "workspace_search"))
            ws.push(_call("call_2", "subagent"))
            ws.push(_delegate("response.completed"))
            await _settle()
            # The fast call is answered, but its sibling is still open.
            assert ws.types()[1:] == ["response.item.create"]
            slow.set()
            await _settle()
            assert ws.types()[1:] == [
                "response.item.create",
                "response.item.create",
                "response.create",
            ]
            # Completing the continuation used to release a second
            # response.create from the last call's auto-respond.
            ws.push(_delegate("response.created"))
            ws.push(_delegate("response.completed"))
            await _settle()
            assert ws.types().count("response.create") == 1
            assert client._delegate_idle.is_set()
            await client.disconnect()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("name", "status"), [("subagent", "dispatched"), ("hangup", "hanging_up")]
)
def test_every_run_is_continued(name: str, status: str) -> None:
    """An uncontinued run blocks every later delegation, a repeated hangup included."""

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)

            async def _on_call(_name: str, _args: dict) -> dict:
                return {"status": status}

            client.on_function_call = _on_call
            ws.push({"type": "session.started", "session": {}})
            ws.push(_delegate("response.created"))
            ws.push(_call("call_1", name))
            ws.push(_delegate("response.completed"))
            await _settle()
            assert ws.types()[1:] == ["response.item.create", "response.create"]
            await client.disconnect()

    asyncio.run(_run())


def test_rejected_continuation_does_not_block_later_tools() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            client.on_function_call = lambda _name, _args: {"ok": 1}
            ws.push({"type": "session.started", "session": {}})
            for call_id in ("call_1", "call_2"):
                ws.push(_delegate("response.created"))
                ws.push(_call(call_id, "get_time"))
                ws.push(_delegate("response.completed"))
                await _settle()
                ws.push({"type": "error", "error": {"message": "rejected"}})
                await _settle()
            assert ws.types().count("response.create") == 2
            assert client._delegate_idle.is_set()
            await client.disconnect()

    asyncio.run(_run())


def test_words_arriving_during_the_disconnect_drain_are_delivered() -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            users: list[str] = []
            client.on_user_transcript = lambda text, _item_id: users.append(text)
            ws.push({"type": "session.started", "session": {}})
            ws.push(_heard(" Remind me"))
            await _settle()
            closing = asyncio.create_task(
                client.disconnect(drain_timeout_seconds=1, idle_timeout_seconds=0.05)
            )
            await _settle()
            ws.push(_heard(" tomorrow"))
            await closing
            assert users == ["Remind me tomorrow"]

    asyncio.run(_run())


def test_long_appends_are_split_not_cut() -> None:
    text = " ".join(f"word{n}" for n in range(600))
    events = GPTLiveClient._append_events("session.commentary.append", text)
    assert len(events) > 1
    assert all(len(event["content"]) < 1600 for event in events)
    assert events[0]["content"].startswith(f"(Part 1 of {len(events)}.")
    assert " ".join(e["content"].split(") ", 1)[1] for e in events) == text
    assert GPTLiveClient._append_events("session.commentary.append", "") == []


def test_non_ascii_appends_are_split_by_token_budget() -> None:
    """CJK runs near one token per character; 1,400 of them must not go out whole."""
    text = "検索結果は次のとおりです。" * 120  # ~1,440 characters, no spaces
    events = GPTLiveClient._append_events("session.commentary.append", text)
    assert len(events) > 1
    for event in events:
        # The content as sent, prefix included, is what the provider counts.
        assert sum(1 if c.isascii() else 3 for c in event["content"]) <= 1000
    assert "".join(e["content"].split(") ", 1)[1] for e in events) == text


def test_ascii_parts_stay_under_the_budget_with_their_prefix() -> None:
    """Hash-dense ASCII fills a part to the limit; the prefix must not push it over."""
    text = " ".join(f"{n:040x}" for n in range(60))  # git-SHA-like, ~2,500 chars
    events = GPTLiveClient._append_events("session.commentary.append", text)
    assert len(events) > 2
    assert all(len(event["content"]) <= 1000 for event in events)
    assert " ".join(e["content"].split(") ", 1)[1] for e in events) == text


@pytest.mark.parametrize(
    "env_name",
    ["GPTME_VOICE_GATEWAY_USAGE_URL", "GPTME_VOICE_GATEWAY_REDEEM_URL"],
)
def test_server_refuses_gpt_live_in_gateway_mode(monkeypatch, env_name) -> None:
    from gptme_voice.realtime import server

    real_env = server._get_config_env
    monkeypatch.setattr(
        server,
        "_get_config_env",
        lambda name: "https://gw.example/x" if name == env_name else real_env(name),
    )
    with pytest.raises(ValueError, match="gpt-live"):
        server.VoiceServer(openai_api_key="k", provider="gpt-live")


def test_server_refuses_gpt_live_with_gateway_billing(monkeypatch) -> None:
    from gptme_voice.realtime import server

    real_env = server._get_config_env
    monkeypatch.setattr(
        server,
        "_get_config_env",
        lambda name: "https://bill.example/usage"
        if name == "GPTME_VOICE_GATEWAY_USAGE_URL"
        else real_env(name),
    )
    with pytest.raises(ValueError, match="gpt-live"):
        server.VoiceServer(openai_api_key="k", provider="gpt-live")


def test_typed_message_during_a_reply_neither_cancels_nor_stalls() -> None:
    """send_typed_message mid-reply: no cancel loop, no 2 s wait for a new reply."""

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            await client.wait_until_ready()
            ws.push(_said("Working on it"))
            ws.push(_audio(0.5, loud=True))
            await _settle()
            assert client._reply_active

            delivered: list[bool] = []
            interrupted = await asyncio.wait_for(
                client.send_typed_message(
                    "also check the logs", on_delivered=lambda: delivered.append(True)
                ),
                timeout=0.5,  # well under _TYPED_CANCEL_WAIT_SECONDS
            )
            assert interrupted is False
            assert delivered == [True]
            assert ws.sent[-1] == {
                "type": "session.commentary.append",
                "content": "also check the logs",
                "delegation_id": None,
            }
            assert "response.cancel" not in ws.types()
            await client.disconnect()

    asyncio.run(_run())


class _Call:
    """A connected call that logs what the caller hears and when he interrupts."""

    def __init__(self, client: GPTLiveClient, ws: _QueueWebSocket) -> None:
        self.client, self.ws = client, ws
        self.played = 0.0  # seconds of speech
        self.said: list[str] = []
        client.on_audio = self._on_audio
        client.on_transcript = self.said.append

    def _on_audio(self, pcm: bytes) -> None:
        if pcm[1:2] == b"\x10":
            self.played += len(pcm) / 48000

    async def run(
        self, seconds: float, *, caller: int = 0, bob: bool = False, burst: int = 1
    ) -> None:
        """Both directions in real-time steps; ``caller`` is the caller's loudness."""
        for step in range(round(seconds * 10)):
            for _ in range(5):
                await self.client.send_audio(caller.to_bytes(2, "little") * 480)
            if (step + 1) % burst == 0:
                for _ in range(burst):
                    self.ws.push(_audio(0.1, loud=bob))
            await _settle()


def _call_test(script) -> None:
    async def _run() -> None:
        with pytest.MonkeyPatch.context() as mp:
            client, ws = await _connected(mp)
            ws.push({"type": "session.started", "session": {}})
            await client.wait_until_ready()
            call = _Call(client, ws)
            await call.run(1.0)
            await script(call)
            await client.disconnect()

    asyncio.run(_run())


def test_a_reply_is_not_played_to_a_caller_who_goes_on_talking() -> None:
    """2027-01-01: "I will not remember a four digit PR ID in a" - "You're right." """

    async def _script(call: _Call) -> None:
        await call.run(3.0, caller=3000)
        call.ws.push(_heard("I will not remember a four digit number in a"))
        await call.run(1.2)
        call.ws.push(_said("You're right."))
        await call.run(0.2, bob=True)
        await call.run(0.6, caller=3000, bob=True)  # the caller goes on
        await call.run(1.5, caller=3000)  # and the model gives way
        call.ws.push(_heard(" meaningful way"))
        await call.run(1.3)
        assert (call.played, call.said) == (0, [])
        # The model believes it said that, and would not repeat an answer.
        (note,) = (e for e in call.ws.sent if e["type"] == "session.thinking.append")
        assert 'did not hear you say: "You\'re right."' in note["content"]
        # The whole turn is answered.
        call.ws.push(_said("No more numbers."))
        await call.run(1.0, bob=True)
        await call.run(1.0)
        assert call.played == pytest.approx(1.0)
        assert call.said == ["No more numbers."]

    _call_test(_script)


def test_a_pause_inside_the_turn_does_not_release_a_held_reply() -> None:
    async def _script(call: _Call) -> None:
        call.ws.push(_said("No problem. A motorcycle"))
        await call.run(1.0, caller=3000, bob=True)
        await call.run(1.3, bob=True)  # "I meant a ..."
        assert call.played == 0
        await call.run(1.0, caller=3000, bob=True)
        call.ws.push(_heard("motorcycle"))
        # The model never gave way: its reply is played from the start.
        await call.run(2.0, bob=True)
        assert call.played == pytest.approx(5.3)

    _call_test(_script)


def test_a_cough_only_delays_a_short_reply() -> None:
    async def _script(call: _Call) -> None:
        call.ws.push(_said("Paris."))
        users: list[tuple[str, str]] = []
        cleared_at: list[float] = []
        call.client.on_user_transcript = lambda text, item: users.append((text, item))
        call.client.on_speech_started = lambda: cleared_at.append(call.played)
        call.client._user_turns = 1  # an earlier turn, already answered
        await call.run(0.4, caller=3000, bob=True)
        await call.run(1.4)
        call.ws.push(_heard("Uh"))  # its words trail the sound
        await call.run(1.0)
        assert call.said == ["Paris."]
        assert call.played == pytest.approx(0.4)
        # A turn of its own, which cancels a hangup but cuts nothing off.
        assert users == [("Uh", "live_user_2")]
        assert cleared_at == [0]

    _call_test(_script)


def test_words_during_a_held_goodbye_cancel_the_hangup() -> None:
    """ "Bye." - "Goodbye." and a hangup - "Wait, one more thing"."""

    async def _script(call: _Call) -> None:
        interrupted: list[float] = []
        call.client.on_speech_started = lambda: interrupted.append(call.played)
        call.ws.push(_heard("Bye"))
        call.ws.push(_delegate("response.created"))
        call.ws.push(_said("Goodbye."))
        await call.run(0.4, caller=3000, bob=True)
        assert interrupted == [0]  # the "Bye" itself
        await call.run(1.0, caller=3000)
        call.ws.push(_heard("Wait, one more thing"))
        await call.run(0.1, caller=3000)
        assert interrupted == [0, 0]

    _call_test(_script)


def test_a_dropped_goodbye_cancels_the_hangup() -> None:
    """The caller's words come so early that they count as the tail of "Bye"."""

    async def _script(call: _Call) -> None:
        events: list[str] = []
        call.client.on_speech_started = lambda: events.append("caller")
        call.client.on_response_end = lambda: events.append("reply over")
        call.ws.push(_heard("Bye"))
        call.ws.push(_delegate("response.created"))
        call.ws.push(_said("Goodbye."))
        await call.run(0.4, caller=3000, bob=True)
        call.ws.push(_heard(" wait, actually"))
        await call.run(0.9, caller=3000)  # the model gives way
        assert events == ["caller", "reply over", "caller"]
        call.ws.push(_delegate("response.completed"))
        await call.run(2.0)
        assert events == ["caller", "reply over", "caller"]
        assert call.played == 0

    _call_test(_script)


def test_trailing_words_do_not_cancel_a_held_goodbye() -> None:
    async def _script(call: _Call) -> None:
        interrupted: list[float] = []
        call.client.on_speech_started = lambda: interrupted.append(call.played)
        call.ws.push(_heard("Good"))
        call.ws.push(_delegate("response.created"))
        call.ws.push(_said("Goodbye."))
        await call.run(0.4, caller=3000, bob=True)
        call.ws.push(_heard("bye"))
        await call.run(2.5)
        assert interrupted == [0]
        assert call.played == pytest.approx(0.4)

    _call_test(_script)


def test_a_click_between_replies_is_not_a_reply() -> None:
    async def _script(call: _Call) -> None:
        users: list[tuple[str, str]] = []
        started: list[float] = []
        call.client.on_user_transcript = lambda text, item: users.append((text, item))
        call.client.on_response_start = lambda: started.append(call.played)
        call.ws.push(_heard("What is the capital of"))
        await call.run(0.1, bob=True)
        await call.run(0.9)
        assert (call.played, started) == (pytest.approx(0.1), [])
        # The real reply still answers the turn, late words included.
        call.ws.push(_said("Paris."))
        await call.run(0.6, bob=True)
        call.ws.push(_heard(" France"))
        await call.run(1.0)
        assert len(started) == 1
        assert users[-1] == ("What is the capital of France", "live_user_1")
        assert call.said == ["Paris."]

    _call_test(_script)


def test_output_arriving_in_a_burst_is_not_silence_from_the_caller() -> None:
    async def _script(call: _Call) -> None:
        call.ws.push(_said("Got it."))
        await call.run(2.0, caller=3000, bob=True, burst=10)
        assert call.played == 0

    _call_test(_script)


def test_sound_without_words_does_not_mute_the_reply() -> None:
    async def _script(call: _Call) -> None:
        call.ws.push(_said("Here is the long answer."))
        await call.run(2.4, caller=3000, bob=True)  # a television
        assert call.played == 0
        await call.run(0.6, caller=3000, bob=True)
        assert call.played == pytest.approx(3.0)
        # Once only, not again after each pause in the reply.
        await call.run(0.4, caller=3000)
        await call.run(0.5, caller=3000, bob=True)
        assert call.played == pytest.approx(3.5)

    _call_test(_script)


def test_a_short_answer_is_played_in_a_noisy_room() -> None:
    async def _script(call: _Call) -> None:
        call.ws.push(_heard("What is the capital of France"))
        await call.run(1.0, caller=3000)  # a television, all the time
        call.ws.push(_said("Paris."))
        await call.run(0.5, caller=3000, bob=True)
        await call.run(2.5, caller=3000)
        assert call.said == ["Paris."]
        assert call.played == pytest.approx(0.5)

    _call_test(_script)


def test_steady_line_noise_does_not_hold_a_reply() -> None:
    async def _script(call: _Call) -> None:
        await call.run(15.0, caller=500)
        call.ws.push(_said("Hello."))
        await call.run(0.6, caller=500, bob=True)
        assert call.played == pytest.approx(0.6)

    _call_test(_script)


def test_the_caller_still_interrupts_a_reply_being_played() -> None:
    async def _script(call: _Call) -> None:
        cleared: list[bool] = []
        call.client.on_speech_started = lambda: cleared.append(True)
        call.ws.push(_said("A long explanation"))
        await call.run(2.0, bob=True)
        assert call.played == pytest.approx(2.0)
        await call.run(1.0, caller=3000, bob=True)
        call.ws.push(_heard("Wait"))
        await call.run(1.0, caller=3000, bob=True)
        assert cleared == [True]
        # What the model still says while the caller talks is not played.
        assert call.played == pytest.approx(3.0)

    _call_test(_script)

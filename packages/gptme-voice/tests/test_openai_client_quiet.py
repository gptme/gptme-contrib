"""Caller-requested quiet hold and response cancellation regressions."""

import asyncio
import base64

import pytest
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

from .voice_fakes import _FakeWebSocket


def _quiet_client() -> tuple[OpenAIRealtimeClient, list[str], list[bytes], list[str]]:
    sent: list[str] = []
    audio: list[bytes] = []
    cleared: list[str] = []

    async def _on_audio(data: bytes) -> None:
        audio.append(data)

    async def _on_speech_started() -> None:
        cleared.append("clear")

    client = OpenAIRealtimeClient(
        api_key="test-key", on_audio=_on_audio, on_speech_started=_on_speech_started
    )

    async def _record(event_type: str, data: dict) -> None:
        sent.append(event_type)

    client._send_event = _record  # type: ignore[method-assign]
    return client, sent, audio, cleared


def _user_said(text: str) -> dict:
    return {
        "type": "conversation.item.input_audio_transcription.completed",
        "transcript": text,
        "item_id": "item",
    }


_DELTA = {
    "type": "response.output_audio.delta",
    "delta": base64.b64encode(b"pcm").decode(),
}


def test_quiet_hold_waits_for_pending_response_to_start_before_cancelling() -> None:
    async def _exercise() -> None:
        ws = _FakeWebSocket()
        client = OpenAIRealtimeClient(api_key="test-key")
        client._ws = ws
        await client._send_event("response.create", {})
        assert client._response_requested
        assert not client._responding
        assert not client._response_idle.is_set()

        await client._handle_event(_user_said("Don't reply."))
        # A premature cancel would produce cancel-not-active, whose error handler
        # would wrongly clear the pending request and unblock other reply senders.
        assert [event["type"] for event in ws.sent] == ["response.create"]
        assert client._response_requested
        assert not client._response_idle.is_set()

        await client._handle_event({"type": "response.created", "response": {}})
        assert [event["type"] for event in ws.sent] == [
            "response.create",
            "response.cancel",
        ]
        assert client._responding
        assert not client._response_idle.is_set()
        await client._handle_event({"type": "response.done", "response": {}})
        assert client._response_idle.is_set()
        assert not client._response_requested

    asyncio.run(_exercise())


def test_explicit_silence_request_produces_no_audible_reply() -> None:
    """2026-12-13 call: two spoken acknowledgements after a request for quiet."""

    async def _exercise() -> None:
        client, sent, audio, cleared = _quiet_client()
        # Server VAD starts the reply before the transcript arrives.
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event({"type": "response.created", "response": {}})
        cleared.clear()
        await client._handle_event(
            _user_said(
                "Still looking. Please don't reply. Please don't interrupt me "
                "straight away. Let me think."
            )
        )
        assert sent == ["response.cancel"]
        assert cleared == ["clear"]
        await client._handle_event(_DELTA)
        await client._handle_event({"type": "response.done", "response": {}})
        # The correction turn and mumbling while thinking stay silent.
        for text in ("I meant stay completely silent.", "Hmm, that one is older."):
            sent.clear()
            await client._handle_event({"type": "input_audio_buffer.speech_started"})
            await client._handle_event({"type": "response.created", "response": {}})
            await client._handle_event(_DELTA)
            await client._handle_event(_user_said(text))
            await client._handle_event({"type": "response.done", "response": {}})
            assert sent == ["response.cancel"]
        assert audio == []

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    "release",
    [
        "Okay Bob, what do you think?",
        "Alright, bye for now.",
        "Hello?",
        "Can you hear me?",
    ],
)
def test_invitation_or_farewell_releases_the_hold(release: str) -> None:
    async def _exercise() -> None:
        client, sent, audio, _ = _quiet_client()
        await client._handle_event(_user_said("Let me think. Don't reply."))
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event({"type": "response.done", "response": {}})
        sent.clear()
        await client._handle_event(_user_said(release))
        # The releasing turn's own response was cancelled, so ask again.
        assert sent == ["response.create"]
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(_DELTA)
        assert sent == ["response.create"]
        assert audio == [b"pcm"]

    asyncio.run(_exercise())


def test_release_before_reply_starts_does_not_double_respond() -> None:
    async def _exercise() -> None:
        client, sent, _, _ = _quiet_client()
        await client._handle_event(_user_said("Shh, let me think."))
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        sent.clear()
        # Transcript beats response.created: server VAD will still reply.
        await client._handle_event(_user_said("Okay, go ahead."))
        assert sent == []

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please don't reply. Let me think.", True),
        ("stay completely silent", True),
        ("Let me think... okay, go ahead.", False),
        ("Go ahead. Actually wait, don't reply.", True),
        ("Let me think.", None),
        ("Let me think. What's on my calendar today?", None),
        ("Let me think, what's on my calendar today?", None),
        ("Hello?", False),
        ("Can you hear me?", False),
        ("They said hello.", None),
        ("Don't reply until I say hello.", True),
        ("Okay", None),
        ("What's on the dashboard today?", None),
        ("I don't think so.", None),
        ("My kids don't talk to me anymore", None),
        ("I don't speak French", None),
        ("What do I do if they don't reply?", None),
        ("the office has to be quiet", None),
        ("They told me to stay quiet.", None),
        ("Don't answerphone", None),
        ("Please don't interrupt me.", True),
        ("I meant stay completely silent.", True),
        ("Okay Bob", None),
        ("Okay Alice", None),
        ("Okay Alice, go ahead", False),
        ("Yeah, go ahead.", False),
        ("Sure, you can talk now.", False),
        ("So, what do you think?", False),
        ("Thanks, bye.", False),
        ("Hey, are you there?", False),
        ("Okay Alice go ahead", False),
        ("Yeah, I don't know.", None),
        ("Thanks, that is helpful.", None),
        ("Don't reply until I'm ready.", True),
        ("Don't reply unless I say go ahead.", True),
        ("I'm not ready to say goodbye.", None),
        ("They said go ahead.", None),
        ("Don't speak too fast. Explain the result.", None),
        ("Don't answer in French.", None),
        ("Don't answer me in French. Explain in English.", None),
        ("Don't talk about work.", None),
        ("Stop talking about the weather. What's on my calendar?", None),
        ("Keep quiet about the surprise", None),
        ("Stay quiet about work. Explain the result.", None),
        ("Be quiet about the surprise", None),
        ("Stop talking.", True),
        ("Keep quiet for a moment.", True),
        ("Stay silent until I'm ready.", True),
        ("Be quiet now.", True),
        ("Don’t reply.", True),
        ("I’m ready.", False),
    ],
)
def test_silence_transition_phrases(text: str, expected: bool | None) -> None:
    from gptme_voice.realtime.openai_client import _silence_transition

    assert _silence_transition(text) is expected


def test_quiet_release_waits_for_cancelled_response_done() -> None:
    async def _exercise() -> None:
        client, sent, audio, _ = _quiet_client()
        await client._handle_event(_user_said("Don't reply."))
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(_user_said("Go ahead."))
        assert sent == ["response.cancel"]
        await client._handle_event(_DELTA)
        assert audio == []  # Cancelled audio stays muted after the release.
        await client._handle_event({"type": "response.done", "response": {}})
        assert sent == ["response.cancel", "response.create"]
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(_DELTA)
        assert audio == [b"pcm"]

    asyncio.run(_exercise())


@pytest.mark.parametrize("method", ["send_text_message", "send_typed_message"])
@pytest.mark.parametrize("text", ["Go ahead.", "What is the status?", "Don't reply."])
def test_text_turn_controls_quiet_hold(method: str, text: str) -> None:
    async def _exercise() -> None:
        client, sent, _, _ = _quiet_client()
        client._session_settled = asyncio.Event()
        client._session_settled.set()
        client._quiet = True
        client._quiet_cancelled_turn = True

        async def _record(event_type: str, data: dict) -> None:
            sent.append(event_type)
            if event_type == "response.create":
                await client._handle_event({"type": "response.created", **data})

        client._send_event = _record  # type: ignore[method-assign]
        await getattr(client, method)(text)
        assert client._quiet == (text == "Don't reply.")
        assert sent == (
            ["conversation.item.create"]
            if client._quiet
            else ["conversation.item.create", "response.create"]
        )

    asyncio.run(_exercise())


def test_injected_result_does_not_break_quiet_hold() -> None:
    async def _exercise() -> None:
        client, sent, _, _ = _quiet_client()
        client._quiet = True
        await client.inject_message("Go ahead, the result is ready.")
        assert client._quiet
        assert sent == ["conversation.item.create"]

    asyncio.run(_exercise())


def test_quiet_release_does_not_restart_response_during_close() -> None:
    async def _exercise() -> None:
        client, sent, _, _ = _quiet_client()
        client._quiet = True
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(_user_said("Go ahead."))
        client._closing = True
        await client._handle_event({"type": "response.done", "response": {}})
        assert sent == ["response.cancel"]

    asyncio.run(_exercise())


def test_connect_clears_cancelled_response_mute_but_keeps_caller_hold() -> None:
    async def _exercise() -> None:
        fake_ws = _FakeWebSocket()

        async def _fake_connect(*_args, **_kwargs):
            return fake_ws

        client = OpenAIRealtimeClient(api_key="test-key")
        client._quiet = True
        client._quiet_cancelled_response = True
        client._quiet_cancelled_turn = True
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
            )
            await client.connect()
            assert client._quiet
            assert not client._quiet_cancelled_response
            assert not client._quiet_cancelled_turn
            await client.disconnect()

    asyncio.run(_exercise())


def test_typed_silence_runs_transport_clear_callback() -> None:
    async def _exercise() -> None:
        client, _, _, _ = _quiet_client()
        client.on_speech_started = None
        client._session_settled = asyncio.Event()
        client._session_settled.set()
        cleared: list[str] = []

        async def _clear() -> None:
            cleared.append("clear")

        await client.send_typed_message("Don't reply.", before_reply=_clear)
        assert client._quiet
        assert cleared == ["clear"]

    asyncio.run(_exercise())


def test_quiet_cancelled_transcripts_are_not_displayed_or_persisted() -> None:
    async def _exercise() -> None:
        client, _, _, _ = _quiet_client()
        shown: list[str] = []
        saved: list[str] = []
        client.on_transcript = shown.append
        client.on_ai_transcript = saved.append
        client._quiet = True
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(_user_said("Go ahead."))
        for prefix in ("response.audio_transcript", "response.output_audio_transcript"):
            await client._handle_event({"type": prefix + ".delta", "delta": "Sure"})
            await client._handle_event({"type": prefix + ".done", "transcript": "Sure"})
        assert shown == saved == []
        await client._handle_event({"type": "response.done", "response": {}})
        await client._handle_event({"type": "response.created", "response": {}})
        await client._handle_event(
            {"type": "response.output_audio_transcript.delta", "delta": "Answer"}
        )
        await client._handle_event(
            {"type": "response.output_audio_transcript.done", "transcript": "Answer"}
        )
        assert shown == saved == ["Answer"]

    asyncio.run(_exercise())


@pytest.mark.parametrize("wait_for_response", [False, True])
def test_tool_result_during_quiet_hold_does_not_request_speech(
    wait_for_response: bool,
) -> None:
    async def _exercise() -> None:
        ws = _FakeWebSocket()

        async def _tool(name: str, arguments: dict) -> dict:
            return {"result": "ready"}

        client = OpenAIRealtimeClient(api_key="test-key", on_function_call=_tool)
        client._ws = ws
        if wait_for_response:
            await client._handle_event({"type": "response.created", "response": {}})
        else:
            await client._handle_event(_user_said("Don't reply."))

        task = asyncio.create_task(
            client._handle_event(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "tool-result",
                    "name": "check_status",
                    "arguments": "{}",
                }
            )
        )
        await asyncio.sleep(0)
        if wait_for_response:
            # Quiet can begin after the tool has entered its idle wait, so the
            # hold must also be checked immediately before requesting speech.
            assert not task.done()
            await client._handle_event(_user_said("Don't reply."))
            await client._handle_event({"type": "response.done", "response": {}})
        await asyncio.wait_for(task, timeout=1)

        assert client._quiet
        assert [event["type"] for event in ws.sent] == (
            ["conversation.item.create", "response.cancel"]
            if wait_for_response
            else ["conversation.item.create"]
        )
        output = ws.sent[0]["item"]
        assert output["type"] == "function_call_output"
        assert output["call_id"] == "tool-result"
        assert not client._response_requested
        # No tool-triggered response can set a cancelled-turn replay flag and
        # race the caller's next server-VAD reply on release.
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event(_user_said("Go ahead."))
        assert not any(event["type"] == "response.create" for event in ws.sent)

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("text", "released"),
    [
        ("Alice, go ahead.", True),
        ("Hey, Alice, what do you think?", True),
        ("Yes please go ahead", True),
        ("what do you think about the plan", True),
        ("Let me think. What's on my calendar today?", True),
        ("Alice go ahead", True),
        ("what is on my calendar today", True),
        ("hmm", False),
        ("Hmm, that one is older.", False),
        ("Okay Bob", False),
        ("Um, let me think.", False),
        ("Okay, one second.", False),
        ("Hold on.", False),
        ("Be quiet, let me think.", False),
    ],
)
def test_turn_addressing_the_assistant_releases_quiet_hold(
    text: str, released: bool
) -> None:
    async def _exercise() -> None:
        client, _, _, _ = _quiet_client()
        await client._handle_event(_user_said("Shh."))
        assert client._quiet
        await client._handle_event(_user_said(text))
        assert client._quiet is not released

    asyncio.run(_exercise())


def test_turns_without_a_hold_leave_quiet_state_alone() -> None:
    async def _exercise() -> None:
        client, sent, _, _ = _quiet_client()
        await client._handle_event(_user_said("What's on the dashboard today?"))
        assert not client._quiet
        assert sent == []

    asyncio.run(_exercise())

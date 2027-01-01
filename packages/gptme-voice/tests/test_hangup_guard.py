"""A hangup the caller did not ask for is held back once."""

from __future__ import annotations

import asyncio

import pytest
from gptme_voice.realtime import hangup_guard
from gptme_voice.realtime.hangup_guard import caller_ended_call
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch):
    monkeypatch.setattr(hangup_guard, "_LATE_TRANSCRIPT_SECONDS", 0.2)


def _bridge(turns: list[dict]) -> tuple[GptmeToolBridge, list[str | None]]:
    hung_up: list[str | None] = []

    async def on_hangup(reason: str | None) -> None:
        hung_up.append(reason)

    bridge = GptmeToolBridge(on_hangup=on_hangup, transcript_provider=lambda: turns)
    return bridge, hung_up


def _user(text: str) -> dict:
    return {"role": "user", "text": text}


@pytest.mark.asyncio
async def test_hangup_in_mid_conversation_is_held_back():
    turns = [
        _user("Can you mark the planned call as done?"),
        {"role": "assistant", "text": "I could not do that. Anyway..."},
        _user("How many minutes did the build use?"),
    ]
    bridge, hung_up = _bridge(turns)

    result = await bridge.handle_function_call("hangup", {"reason": "finished"})
    assert result["status"] == "goodbye_not_recognised"
    assert hung_up == []

    # Each further caller turn is protected as well.
    turns.append(_user("And how many yesterday?"))
    result = await bridge.handle_function_call("hangup", {})
    assert result["status"] == "goodbye_not_recognised"
    assert hung_up == []


@pytest.mark.asyncio
async def test_repeated_hangup_goes_through_so_the_caller_is_not_trapped():
    bridge, hung_up = _bridge([_user("I already had this talk with you.")])

    await bridge.handle_function_call("hangup", {"reason": "first"})
    result = await bridge.handle_function_call("hangup", {"reason": "second"})

    assert result["status"] == "hanging_up"
    assert hung_up == ["second"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "new_words", ["Okay.", "Thanks.", "mm-hm", "One more question."]
)
async def test_new_caller_words_rearm_the_guard_and_receipt_explains_it(new_words):
    turns = [_user("I already had a standup with you.")]
    bridge, hung_up = _bridge(turns)
    first = await bridge.handle_function_call("hangup", {})
    assert first["status"] == "goodbye_not_recognised"
    assert "no new caller words" in first["message"]
    turns.append(_user(new_words))
    second = await bridge.handle_function_call("hangup", {})
    assert second["status"] == "goodbye_not_recognised"
    assert hung_up == []
    result = await bridge.handle_function_call("hangup", {"reason": "repeat"})
    assert result["status"] == "hanging_up"
    assert hung_up == ["repeat"]


@pytest.mark.asyncio
async def test_transcribed_voicemail_is_held_once_with_an_explicit_retry_instruction():
    bridge, hung_up = _bridge(
        [_user("Hi, you've reached Erik, please leave a message after the tone")]
    )
    first = await bridge.handle_function_call("hangup", {})
    assert first["status"] == "goodbye_not_recognised"
    assert "voicemail message" in first["message"]
    assert hung_up == []
    result = await bridge.handle_function_call("hangup", {"reason": "message left"})
    assert result["status"] == "hanging_up"
    assert hung_up == ["message left"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turns",
    [
        [],  # Silence or no transcript: there are no caller words to judge.
        [_user("Okay, bye!")],
        [_user("Goodbye."), _user("Yeah, thanks.")],
    ],
)
async def test_hangup_goes_through_at_once(turns):
    bridge, hung_up = _bridge(turns)
    result = await bridge.handle_function_call("hangup", {"reason": "done"})
    assert result["status"] == "hanging_up"
    assert hung_up == ["done"]


@pytest.mark.asyncio
async def test_goodbye_transcribed_after_the_tool_call_still_counts():
    turns = [_user("How many minutes did the build use?")]
    bridge, hung_up = _bridge(turns)
    asyncio.get_running_loop().call_later(0.06, turns.append, _user("Thanks, bye!"))

    result = await bridge.handle_function_call("hangup", {"reason": "bye"})
    assert result["status"] == "hanging_up"
    assert hung_up == ["bye"]


@pytest.mark.asyncio
@pytest.mark.parametrize("next_response_during_poll", [False, True])
@pytest.mark.parametrize("late_words", ["Thanks, bye!", "Wait, one more question."])
async def test_speech_during_transcript_poll_cannot_rearm_interrupted_hangup(
    monkeypatch, next_response_during_poll, late_words
):
    from unittest.mock import AsyncMock, Mock

    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient
    from gptme_voice.realtime.playback import TwilioPlayback
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    turns = [TranscriptTurn(role="user", text="How many minutes did the build use?")]
    playback = TwilioPlayback(Mock(), "MZ-test")
    server = VoiceServer(openai_api_key="test")
    schedule = AsyncMock()
    monkeypatch.setattr(server, "_schedule_hangup", schedule)
    _, on_user, on_hangup = server._make_transcript_callbacks(
        transcript=turns,
        websocket=playback.websocket,
        source="twilio",
        call_sid="CA-test",
        playback=playback,
    )
    client = OpenAIRealtimeClient(
        api_key="test",
        on_speech_started=playback.cancel_hangup,
        on_response_start=playback.response_started,
        on_user_transcript=on_user,
    )
    await client._handle_event({"type": "response.created", "response": {"id": "r1"}})
    poll_started = asyncio.Event()

    def transcript():
        poll_started.set()
        return turns

    bridge = GptmeToolBridge(
        on_hangup=on_hangup,
        transcript_provider=transcript,
        caller_speech_generation=lambda: client.caller_speech_generation,
    )
    pending = asyncio.create_task(bridge.handle_function_call("hangup", {}))
    await asyncio.wait_for(poll_started.wait(), timeout=1)
    assert not pending.done()
    assert playback.hangup_task is None
    await client._handle_event({"type": "input_audio_buffer.speech_started"})
    if next_response_during_poll:
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r2"}}
        )
    await client._handle_event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "caller-late",
            "transcript": late_words,
        }
    )
    assert (await asyncio.wait_for(pending, timeout=1))[
        "status"
    ] == "goodbye_not_recognised"
    # The speech generation survives the next response clearing interrupted.
    assert playback.interrupted is (not next_response_during_poll)
    assert playback.hangup_task is None
    schedule.assert_not_awaited()

    # Only the next model response can register a genuine farewell again.
    await client._handle_event({"type": "response.created", "response": {"id": "r2"}})
    result = await bridge.handle_function_call("hangup", {})
    if late_words == "Wait, one more question.":
        # The interrupted attempt did not arm a retry for this new caller turn.
        assert result["status"] == "goodbye_not_recognised"
        assert playback.hangup_task is None
        result = await bridge.handle_function_call("hangup", {})
    assert result["status"] == "hanging_up"
    assert playback.hangup_task is not None
    await playback.hangup_task
    schedule.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_speech_without_its_transcript_invalidates_the_old_retry():
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    client = OpenAIRealtimeClient(api_key="test")
    hung_up = []

    async def on_hangup(reason):
        hung_up.append(reason)

    bridge = GptmeToolBridge(
        on_hangup=on_hangup,
        transcript_provider=lambda: [_user("How many minutes did the build use?")],
        caller_speech_generation=lambda: client.caller_speech_generation,
    )
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    await client._handle_event({"type": "input_audio_buffer.speech_started"})
    await client._handle_event({"type": "response.created", "response": {"id": "r2"}})
    # No transcription event yet: the transcript count is unchanged.
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    assert hung_up == []


@pytest.mark.asyncio
async def test_words_added_to_the_same_turn_re_arm_the_guard():
    turns = [_user("Please")]
    bridge, hung_up = _bridge(turns)
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    # The same transcript entry is completed in place: same count, new words.
    turns[0] = _user("Please don't hang up, I have a question.")
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    assert hung_up == []


@pytest.mark.asyncio
async def test_noise_that_never_gets_a_transcript_cannot_trap_the_call():
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    client = OpenAIRealtimeClient(api_key="test")

    async def on_hangup(reason):
        pass

    bridge = GptmeToolBridge(
        on_hangup=on_hangup,
        transcript_provider=lambda: [_user("I already had a standup with you.")],
        caller_speech_generation=lambda: client.caller_speech_generation,
    )
    statuses = []
    for _ in range(3):
        statuses.append((await bridge.handle_function_call("hangup", {}))["status"])
        # A cough or line noise: speech detected, no transcript ever follows.
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event(
            {"type": "response.created", "response": {"id": "r"}}
        )
    assert statuses == [
        "goodbye_not_recognised",
        "goodbye_not_recognised",
        "hanging_up",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["typed", "local_text"])
async def test_typed_message_during_the_poll_invalidates_the_old_attempt(
    monkeypatch, entry
):
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    from .voice_fakes import _FakeWebSocket

    fake_ws = _FakeWebSocket()

    async def _fake_connect(*_args, **_kwargs):
        return fake_ws

    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client.websockets.connect", _fake_connect
    )
    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client._TYPED_CANCEL_WAIT_SECONDS", 0.1
    )
    client = OpenAIRealtimeClient(api_key="test")
    await client.connect()
    await client._handle_event({"type": "session.updated"})

    turns = [_user("How many minutes did the build use?")]
    polled = asyncio.Event()

    def transcript():
        polled.set()
        return turns

    hung_up: list[str | None] = []

    async def on_hangup(reason):
        hung_up.append(reason)

    bridge = GptmeToolBridge(
        on_hangup=on_hangup,
        transcript_provider=transcript,
        caller_speech_generation=lambda: client.caller_speech_generation,
    )
    pending = asyncio.create_task(bridge.handle_function_call("hangup", {}))
    await asyncio.wait_for(polled.wait(), timeout=1)
    if entry == "typed":
        # What browser_call.handle_typed_message does once the provider has it.
        await client.send_typed_message(
            "Wait, answer another question",
            on_delivered=lambda: turns.append(_user("Wait, answer another question")),
        )
    else:
        # The /local endpoint: server.py appends the turn, then sends the text.
        turns.append(_user("Wait, answer another question"))
        await client.send_text_message("Wait, answer another question")
    assert (await asyncio.wait_for(pending, timeout=1))[
        "status"
    ] == "goodbye_not_recognised"
    # The interrupted attempt armed no retry for the typed words.
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    assert hung_up == []
    await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller_words",
    [
        ["Please don't hang up"],
        ["Please don't hang up or disconnect."],
        ["Bye", "Wait, one more thing", "What is next?"],
    ],
)
async def test_rejected_tool_hangup_cannot_escape_through_assistant_transcript(
    monkeypatch, caller_words
):
    from unittest.mock import AsyncMock, Mock

    from gptme_voice.realtime.playback import TwilioPlayback
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    turns = [TranscriptTurn(role="user", text=text) for text in caller_words]
    playback = TwilioPlayback(Mock(), "MZ-test")
    server = VoiceServer(openai_api_key="test")
    schedule = AsyncMock()
    monkeypatch.setattr(server, "_schedule_hangup", schedule)
    on_ai, _, on_hangup = server._make_transcript_callbacks(
        transcript=turns,
        websocket=playback.websocket,
        source="twilio",
        call_sid="CA-test",
        playback=playback,
    )
    playback.response_started()
    bridge = GptmeToolBridge(on_hangup=on_hangup, transcript_provider=lambda: turns)
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "goodbye_not_recognised"
    await on_ai("I'll hang up now")
    await asyncio.sleep(0)
    assert playback.hangup_task is None
    schedule.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["twilio", "local", "browser"])
async def test_transport_wires_live_caller_speech_generation(monkeypatch, transport):
    from unittest.mock import AsyncMock

    from gptme_voice.realtime import server as server_module
    from gptme_voice.realtime.server import SessionBootstrap, VoiceServer

    from .voice_fakes import _DummyBrowserWebSocket, _FakeRealtimeClient, _PeerWebSocket

    client = _FakeRealtimeClient()
    client.caller_speech_generation = 3
    captured = []

    class RecordingBridge(GptmeToolBridge):
        def __init__(self, *args, **kwargs):
            captured.append(kwargs["caller_speech_generation"])
            super().__init__(*args, **kwargs)

    server = VoiceServer(openai_api_key="test", enable_browser_transport=True)
    monkeypatch.setattr(server_module, "_get_config_env", lambda _key: None)
    monkeypatch.setattr(server_module, "GptmeToolBridge", RecordingBridge)
    monkeypatch.setattr(server, "_make_client", lambda *_args, **_kwargs: client)
    monkeypatch.setattr(
        server, "_build_session_instructions", AsyncMock(return_value="You are Bob.")
    )
    monkeypatch.setattr(
        server,
        "_build_session_bootstrap",
        AsyncMock(return_value=SessionBootstrap("You are Bob.")),
    )
    monkeypatch.setattr(server, "_on_call_end", AsyncMock())
    if transport == "twilio":
        websocket = _PeerWebSocket(
            "127.0.0.1",
            incoming=[
                {
                    "event": "start",
                    "start": {
                        "streamSid": "MZ-test",
                        "callSid": "CA-test",
                        "customParameters": {},
                    },
                }
            ],
        )
        await server.handle_twilio_websocket(websocket)
    elif transport == "local":
        await server.handle_local_websocket(_PeerWebSocket("127.0.0.1"))
    else:
        await server.handle_browser_websocket(_DummyBrowserWebSocket([]))
    assert len(captured) == 1
    assert captured[0]() == 3
    client.caller_speech_generation += 1
    assert captured[0]() == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "status"),
    [
        (["Hm?", "No, keep it."], "hanging_up"),
        (["No.", "But tell me more.", "How long?"], "goodbye_not_recognised"),
    ],
)
async def test_only_the_hangup_right_after_the_skipped_question_is_exempt(
    answers, status
):
    turns = [_user("Okay, bye.")]
    hung_up: list[str | None] = []

    async def on_hangup(reason: str | None) -> None:
        hung_up.append(reason)

    bridge = GptmeToolBridge(
        on_hangup=on_hangup,
        transcript_provider=lambda: turns,
        pending_hangup_question=lambda: "Should I skip the later call?",
    )
    first = await bridge.handle_function_call("hangup", {})
    assert first["status"] == "question_pending"
    turns += [_user(answer) for answer in answers]

    result = await bridge.handle_function_call("hangup", {"reason": "answered"})
    assert result["status"] == status
    assert hung_up == (["answered"] if status == "hanging_up" else [])


@pytest.mark.asyncio
async def test_a_wrong_hangup_does_not_lead_to_the_skipped_question():
    turns = [_user("How many minutes did the build use?")]
    bridge = GptmeToolBridge(
        on_hangup=lambda reason: asyncio.sleep(0),
        transcript_provider=lambda: turns,
        pending_hangup_question=lambda: "Should I skip the later call?",
    )
    result = await bridge.handle_function_call("hangup", {})
    assert result["status"] == "goodbye_not_recognised"

    turns.append(_user("No, but how many yesterday?"))
    result = await bridge.handle_function_call("hangup", {})
    assert result["status"] == "goodbye_not_recognised"

    # The question is still asked once the caller says goodbye.
    turns.append(_user("Thanks, bye."))
    result = await bridge.handle_function_call("hangup", {})
    assert result["status"] == "question_pending"


@pytest.mark.asyncio
async def test_unreadable_transcript_does_not_block_the_hangup():
    hung_up: list[str | None] = []

    async def on_hangup(reason: str | None) -> None:
        hung_up.append(reason)

    def broken() -> list[object]:
        raise OSError("transcript store is gone")

    bridge = GptmeToolBridge(on_hangup=on_hangup, transcript_provider=broken)
    result = await bridge.handle_function_call("hangup", {"reason": "bye"})
    assert result["status"] == "hanging_up"
    assert hung_up == ["bye"]


@pytest.mark.parametrize(
    "text",
    [
        "I am done with this call.",
        "I think we're finally done with this uh, call. So yeah.",
        "Yeah, I think I'm done here .",
        "That concludes the call.",
        "That’s it, thank you.",
        "You can hang up now.",
        "Please end the call.",
        "Talk to you later",
        "I have to go.",
        "I gotta go.",
        "Good night.",
        "I don't need anything else, bye.",
        "Okay, hej då!",
        "I don't mind, I have to go.",
        "I won't keep you, gotta go.",
        "I can't stay, have to go.",
        "Not now, bye.",
        "I don't want to but I have to go.",
        "I can't talk anymore but I have to go",
        "I'm not done but I gotta go.",
        "I'm not feeling well so I have to go.",
        "I didn't sleep and I gotta go.",
        "I'm not feeling well so gotta go.",
        "I didn't sleep and have to go.",
    ],
)
def test_caller_ends_the_call(text):
    assert caller_ended_call([text])


@pytest.mark.parametrize(
    "text",
    [
        "One more quick attempt.",
        "Please don't hang up.",
        "You shouldn't hang up yet.",
        "Don't stop the call yet.",
        "I'm not done here, one more question.",
        "I'm not done with this call yet.",
        "Wait, don't say goodbye yet.",
        "Do not just end the call.",
        "Are you done with the report?",
        "What happens when the build ends?",
        "I don't have to go, tell me more.",
        "I don't gotta go, tell me more.",
        "Don't say good night yet.",
        "Please don't hang up or disconnect.",
        "Don't hang up, disconnect or say goodbye.",
        "Never end the call and don't say bye.",
        "Don't say bye or goodbye.",
        "I'm not saying goodbye; I still need help.",
        "Do not stop the call and do not hang up yet.",
        "Don't hang up, disconnect, or say goodbye.",
        "I don't want you to hang up.",
        "Don't be so quick to hang up.",
        "Don't just go and hang up.",
        "It's not because I have to go.",
    ],
)
def test_caller_does_not_end_the_call(text):
    assert not caller_ended_call([text])


def test_an_old_goodbye_does_not_count():
    assert not caller_ended_call(["Bye", "Wait, one more thing", "What is next?"])


def test_a_withdrawn_goodbye_does_not_count():
    assert not caller_ended_call(
        ["Bye", "Wait, don't hang up; I have another question."]
    )
    assert caller_ended_call(["Don't hang up yet", "Okay, bye."])


@pytest.mark.parametrize(
    "takeback",
    [
        "Wait, I have one more question.",
        "Hold on a second.",
        "Hang on, before you go.",
        "Just a moment, I have another question.",
        "Not yet.",
        "Oh wait.",
        "Okay, one second.",
        "Actually hold on.",
        "Thanks wait a minute.",
        "I have one more quick question.",
    ],
)
def test_a_take_back_without_a_negation_withdraws_the_goodbye(takeback):
    assert not caller_ended_call(["Bye.", takeback])


@pytest.mark.parametrize(
    "farewell",
    [
        "I'll call you back in a minute.",
        "Can't wait to see you.",
        "Thanks one more time.",
        "It was good to talk for a moment.",
    ],
)
def test_a_farewell_with_take_back_words_keeps_the_goodbye(farewell):
    assert caller_ended_call(["I gotta go.", farewell])


def test_a_take_back_that_says_goodbye_again_still_ends_the_call():
    assert caller_ended_call(["Bye.", "Wait, I forgot: bye!"])
    assert caller_ended_call(["Bye.", "Yeah, thanks."])


@pytest.mark.asyncio
async def test_a_failed_re_read_during_the_wait_lets_the_hangup_through():
    guard = hangup_guard.UnrequestedHangupGuard(lambda: [], lambda turn: None)
    reads = iter([["How many minutes did the build use?"], []])
    guard._caller_turns = lambda: next(reads, [])  # type: ignore[method-assign]

    assert await guard.should_defer() is False
    # Not counted as a hold: the next hangup is judged on its own words.
    assert guard._holds == 0
    assert guard._deferred_at_turn == ()


@pytest.mark.asyncio
async def test_speech_during_the_wait_holds_the_hangup_even_if_the_re_read_fails():
    turns = ["How many minutes did the build use?"]
    generation = 0
    guard = hangup_guard.UnrequestedHangupGuard(
        lambda: [], lambda turn: None, lambda: generation
    )
    guard._caller_turns = lambda: list(turns)  # type: ignore[method-assign]
    pending = asyncio.create_task(guard.should_defer())
    await asyncio.sleep(0.02)
    assert not pending.done()

    # The caller starts talking and the transcript can't be read any more.
    generation = 1
    turns.clear()
    assert await pending is True

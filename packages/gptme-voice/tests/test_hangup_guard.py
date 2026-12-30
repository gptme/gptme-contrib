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
    "turns",
    [
        [],  # voicemail: the caller never spoke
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
        "I don't need anything else, bye.",
        "Okay, hej då!",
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
    ],
)
def test_caller_does_not_end_the_call(text):
    assert not caller_ended_call([text])


def test_an_old_goodbye_does_not_count():
    assert not caller_ended_call(["Bye", "Wait, one more thing", "What is next?"])

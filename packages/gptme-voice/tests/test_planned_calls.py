"""Prepared call availability and explicit, call-bound fulfillment."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from gptme_voice.realtime.planned_calls import (
    fulfill_planned_call,
    is_planned_call_fulfilled,
    load_pending_planned_calls,
    planned_call_guidance,
    reconfirm_question,
    register_planned_call,
    skip_question,
    unasked_skip_question,
)
from gptme_voice.realtime.tool_bridge import GptmeToolBridge

NOW = datetime(2026, 11, 25, 8, tzinfo=timezone.utc)
PHONE = "+15551212"
PURPOSE = "Daily standup"
CONFIRMATION = "That covers the daily standup."


def register(tmp_path, plan_id="standup-one", **changes):
    values = {
        "workspace": str(tmp_path),
        "plan_id": plan_id,
        "caller": PHONE,
        "scheduled_at": (NOW + timedelta(hours=1)).isoformat(),
        "purpose": PURPOSE,
        "context": {
            "generated_at": (NOW - timedelta(minutes=30)).isoformat(),
            "text": "The release shipped. Decide the next customer experiment.",
            "provenance": "agentic",
        },
    }
    values.update(changes)
    return register_planned_call(**values)


def fulfill(tmp_path, plan, **changes):
    values = {
        "workspace": str(tmp_path),
        "offered_plans": [plan],
        "caller": PHONE,
        "call_sid": "CA" + "a" * 32,
        "transcript": [
            SimpleNamespace(
                role="assistant",
                text="The release shipped. Does that cover the daily standup, so the later call is unnecessary?",
            ),
            SimpleNamespace(role="user", text=CONFIRMATION),
        ],
        "plan_id": plan["plan_id"],
        "caller_confirmation": CONFIRMATION,
        "summary": "Delivered outcomes and discussed the next customer experiment.",
        "now": NOW,
    }
    values.update(changes)
    return fulfill_planned_call(**values)


def test_available_brief_is_immutable_and_unfulfilled_until_explicit_receipt(tmp_path):
    plan = register(tmp_path)
    retry = register(
        tmp_path, context={"generated_at": NOW.isoformat(), "text": "Replacement"}
    )
    assert retry == plan
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == [plan]
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])
    result = fulfill(tmp_path, plan)
    assert result["status"] == "fulfilled"
    assert is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == []


def test_reprocessing_is_idempotent_and_preserves_original_receipt(tmp_path):
    plan = register(tmp_path)
    assert fulfill(tmp_path, plan)["status"] == "fulfilled"
    path = tmp_path / "state/voice-calls/fulfilled/standup-one.json"
    first = path.read_bytes()
    assert (
        fulfill(tmp_path, plan, now=NOW + timedelta(minutes=1))["status"] == "fulfilled"
    )
    assert path.read_bytes() == first


def test_fulfillment_is_per_occurrence_not_per_phone_call(tmp_path):
    plan = register(tmp_path)
    assert fulfill(tmp_path, plan)["status"] == "fulfilled"
    path = tmp_path / "state/voice-calls/fulfilled/standup-one.json"
    original = path.read_bytes()
    assert fulfill(tmp_path, plan, call_sid="CA" + "b" * 32)["status"] == "fulfilled"
    assert path.read_bytes() == original
    assert json.loads(original)["call_sid"] == "CA" + "a" * 32


@pytest.mark.parametrize("later_turn", ["Thanks.", "Actually, keep the later call."])
def test_confirmation_superseded_by_any_caller_turn_requires_reconfirmation(
    tmp_path, later_turn
):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant",
            text="Does that cover the daily standup, so I can skip the later call?",
        ),
        SimpleNamespace(role="user", text=CONFIRMATION),
        SimpleNamespace(role="user", text=later_turn),
    ]
    result = fulfill(tmp_path, plan, transcript=transcript)
    assert "latest caller turn" in result["error"]
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])


def test_fulfills_only_selected_plan(tmp_path):
    first, second = register(tmp_path), register(tmp_path, "standup-two")
    assert fulfill(tmp_path, first)["status"] == "fulfilled"
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == [second]


@pytest.mark.parametrize(
    "changes",
    [
        {"offered_plans": []},
        {"plan_id": "unoffered"},
        {"caller": "+19999999"},
        {"call_sid": ""},
        {"transcript": []},
        {"transcript": [SimpleNamespace(role="user", text=CONFIRMATION)]},
        {"summary": ""},
        {
            "transcript": [
                SimpleNamespace(
                    role="assistant",
                    text="Does that cover the daily standup, so the later call is unnecessary?",
                ),
                SimpleNamespace(role="user", text=CONFIRMATION),
                SimpleNamespace(
                    role="user", text="Actually, please keep the later call."
                ),
            ]
        },
        {"caller_confirmation": "I don't think that covers the daily standup."},
        {"caller_confirmation": "That covers only part of the daily standup."},
        {"caller_confirmation": "That covers the daily standup but call me later."},
        {"caller_confirmation": "That covers the weather."},
    ],
)
def test_uncovered_partial_wrong_identity_or_unconfirmed_stays_scheduled(
    tmp_path, changes
):
    plan = register(tmp_path)
    if "caller_confirmation" in changes:
        changes["transcript"] = [
            SimpleNamespace(
                role="assistant",
                text="Does that cover the daily standup, so I can skip the later call?",
            ),
            SimpleNamespace(role="user", text=changes["caller_confirmation"]),
        ]
    result = fulfill(tmp_path, plan, **changes)

    assert "error" in result
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == [plan]


@pytest.mark.parametrize(
    "changes",
    [
        {"scheduled_at": (NOW - timedelta(minutes=1)).isoformat()},
        {"scheduled_at": (NOW + timedelta(hours=25)).isoformat()},
        {
            "context": {
                "generated_at": (NOW - timedelta(hours=25)).isoformat(),
                "text": "Stale",
            }
        },
        {
            "context": {
                "generated_at": (NOW + timedelta(minutes=1)).isoformat(),
                "text": "Future",
            }
        },
    ],
)
def test_stale_future_or_expired_plans_are_not_offered(tmp_path, changes):
    register(tmp_path, **changes)
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == []


def test_out_of_range_utc_timestamp_does_not_break_plan_loading(tmp_path):
    register(tmp_path)
    path = tmp_path / "state/voice-calls/planned/standup-one.json"
    plan = json.loads(path.read_text())
    plan["scheduled_at"] = "0001-01-01T00:00:00+01:00"
    path.write_text(json.dumps(plan))
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == []


def test_missing_corrupt_or_other_caller_plan_is_not_offered(tmp_path):
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == []
    register(tmp_path)
    assert load_pending_planned_calls(str(tmp_path), "+19999999", now=NOW) == []
    (tmp_path / "state/voice-calls/planned/standup-one.json").write_text("{")
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == []


@pytest.mark.parametrize("plan_id", ["../escape", "foo/bar", "", ".", "x" * 129])
def test_plan_id_cannot_escape_storage(tmp_path, plan_id):
    with pytest.raises(ValueError, match="invalid plan_id"):
        register(tmp_path, plan_id)


def test_plan_id_cannot_be_reused_for_another_purpose(tmp_path):
    register(tmp_path)
    with pytest.raises(ValueError, match="different scheduled purpose"):
        register(tmp_path, purpose="Security review")
    with pytest.raises(ValueError, match="different scheduled purpose"):
        register(tmp_path, scheduled_at=(NOW + timedelta(hours=2)).isoformat())


def test_plan_id_retry_accepts_the_same_instant_spelled_differently(tmp_path):
    plan = register(tmp_path)
    assert register(tmp_path, scheduled_at="2026-11-25T10:00:00+01:00") == plan


def test_invalid_context_and_naive_timestamps_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="timezone"):
        register(tmp_path, scheduled_at="2026-11-25T09:00:00")
    with pytest.raises(ValueError, match="text"):
        register(tmp_path, context={"generated_at": NOW.isoformat(), "text": ""})
    with pytest.raises(ValueError, match="size"):
        register(
            tmp_path, context={"generated_at": NOW.isoformat(), "text": "x" * 16001}
        )


def test_corrupt_receipt_does_not_suppress_schedule(tmp_path):
    register(tmp_path)
    path = tmp_path / "state/voice-calls/fulfilled/standup-one.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"plan_id": "standup-one", "fulfilled_at": NOW.isoformat()})
    )
    assert not is_planned_call_fulfilled(str(tmp_path), "standup-one")


@pytest.mark.asyncio
async def test_tool_requires_authenticated_callback():
    bridge = GptmeToolBridge()
    assert "error" in await bridge.handle_function_call("fulfill_planned_call", {})
    bridge.on_fulfill_planned_call = lambda args: {"status": "fulfilled", **args}
    assert await bridge.handle_function_call(
        "fulfill_planned_call", {"plan_id": "one"}
    ) == {
        "status": "fulfilled",
        "plan_id": "one",
    }


def test_atomic_publication_leaves_no_partial_record_on_failure(tmp_path, monkeypatch):
    import gptme_voice.realtime.planned_calls as module

    def fail(_source, _target):
        raise OSError("publication failed")

    monkeypatch.setattr(module.os, "link", fail)
    with pytest.raises(OSError, match="publication failed"):
        register(tmp_path)
    assert not list((tmp_path / "state/voice-calls/planned").iterdir())


def test_plans_sort_by_instant_across_timezone_offsets(tmp_path):
    first = register(tmp_path, "first", scheduled_at="2026-11-25T10:00:00+01:00")
    second = register(tmp_path, "second", scheduled_at="2026-11-25T09:30:00+00:00")
    assert load_pending_planned_calls(str(tmp_path), PHONE, now=NOW) == [first, second]


def test_coverage_without_permission_to_skip_the_later_call_stays_pending(tmp_path):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(role="assistant", text="Does that cover the daily standup?"),
        SimpleNamespace(role="user", text=CONFIRMATION),
    ]
    assert "error" in fulfill(tmp_path, plan, transcript=transcript)
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])


def test_caller_can_explicitly_confirm_no_later_call_is_needed(tmp_path):
    plan = register(tmp_path)
    quote = "That covers the daily standup, no need for the later call."
    transcript = [
        SimpleNamespace(
            role="assistant", text="The release shipped and we agreed next steps."
        ),
        SimpleNamespace(role="user", text=quote),
    ]
    assert (
        fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)[
            "status"
        ]
        == "fulfilled"
    )


@pytest.mark.parametrize(
    "question,expected",
    [
        ("Hello Erik, ready?", False),
        ("Does that cover the daily standup?", False),
        ("Should I cancel the later call?", False),
        ("Does that cover the daily standup, so I can skip the later call?", True),
        (
            "Does that cover the daily standup, so I should not cancel the later call?",
            False,
        ),
    ],
)
def test_natural_yes_only_answers_explicit_purpose_and_skip_confirmation(
    tmp_path, question, expected
):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(role="assistant", text=question),
        SimpleNamespace(role="user", text="Yes."),
    ]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation="Yes.")
    assert (result.get("status") == "fulfilled") is expected


@pytest.mark.parametrize(
    "quote",
    [
        "Yeah, that covers it.",
        "That covers the daily standup. No need for the later call.",
    ],
)
def test_ordinary_phrasing_of_a_combined_confirmation_is_accepted(tmp_path, quote):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant",
            text="Does that cover the daily standup, so I can skip the later call?",
        ),
        SimpleNamespace(role="user", text=quote),
    ]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert result.get("status") == "fulfilled", result


@pytest.mark.parametrize(
    "quote",
    [
        "Yes. But keep the later call.",
        "Yeah, that covers it, but don't cancel the later call.",
        "Yes. That only partly covers the daily standup.",
        "Yes. The later call is still needed.",
        "Yes. Actually, call me later.",
        "Yes. The later call is necessary.",
        "That covers the daily standup. The later call is necessary.",
    ],
)
def test_affirmative_with_a_retraction_does_not_suppress_call(tmp_path, quote):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant",
            text="Does that cover the daily standup, so I can skip the later call?",
        ),
        SimpleNamespace(role="user", text=quote),
    ]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert "error" in result
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])


def test_yes_after_intervening_user_turn_does_not_answer_an_old_question(tmp_path):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant",
            text="Does that cover the daily standup so I can skip the later call?",
        ),
        SimpleNamespace(role="user", text="Wait, what did you say?"),
        SimpleNamespace(role="user", text="Yes."),
    ]
    assert "error" in fulfill(
        tmp_path, plan, transcript=transcript, caller_confirmation="Yes."
    )


QUESTION = "Does that cover the daily standup, so I can skip the later call?"
BRIEF = "The release shipped. Decide the next customer experiment."


def say(role, text):
    return SimpleNamespace(role=role, text=text)


@pytest.mark.parametrize(
    "quote",
    [
        "Sure, skip it.",
        "Yes, you can skip the later call.",
        "Yeah, you can.",
        "Go ahead and skip it, thanks. Bye.",
        "Okay, please cancel the call.",
        "Yes please.",
        "Uh, yeah, sounds good. Thanks.",
        "Yes, indeed.",
    ],
)
def test_direct_answers_to_the_skip_question_are_accepted(tmp_path, quote):
    plan = register(tmp_path)
    transcript = [say("assistant", QUESTION), say("user", quote)]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert result.get("status") == "fulfilled", result


@pytest.mark.parametrize(
    "quote",
    [
        "Thanks, bye.",
        "Okay.",
        "No, you can skip it tomorrow.",
        "Don't skip it.",
        "Sure, but call me anyway.",
        "Yes, skip it. Actually wait.",
        "Maybe skip it.",
        "Cool. Thanks. I think that's it.",
    ],
)
def test_padding_hedges_and_refusals_keep_the_later_call(tmp_path, quote):
    plan = register(tmp_path)
    transcript = [say("assistant", QUESTION), say("user", quote)]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert "error" in result
    assert not is_planned_call_fulfilled(str(tmp_path), plan["plan_id"])


def test_skip_answers_need_the_combined_question(tmp_path):
    plan = register(tmp_path)
    quote = "Sure, skip it."
    for text in ("Anything else?", "Should I cancel the later call?"):
        transcript = [say("assistant", text), say("user", quote)]
        assert "error" in fulfill(
            tmp_path, plan, transcript=transcript, caller_confirmation=quote
        )


def test_guidance_quotes_a_question_that_fulfillment_accepts(tmp_path):
    plan = register(tmp_path)
    question = skip_question(plan)
    assert question in planned_call_guidance([plan])
    transcript = [say("assistant", question), say("user", "Yes.")]
    assert (
        fulfill(tmp_path, plan, transcript=transcript, caller_confirmation="Yes.")[
            "status"
        ]
        == "fulfilled"
    )


@pytest.mark.parametrize(
    "purpose,spoken",
    [
        ("Morning check-in", "morning check-in"),
        ("Morning check-in", "morning check in"),
        ("Erik's weekly review", "erik's weekly review"),
        ("Erik's weekly review", "erik’s weekly review"),
    ],
)
def test_naming_a_punctuated_purpose_answers_the_skip_question(
    tmp_path, purpose, spoken
):
    plan = register(tmp_path, purpose=purpose)
    quote = f"Yes, that covers the {spoken}."
    transcript = [say("assistant", skip_question(plan)), say("user", quote)]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert result.get("status") == "fulfilled", result


def test_explicit_coverage_and_cancellation_with_a_hyphenated_purpose(tmp_path):
    plan = register(tmp_path, purpose="Morning check-in")
    quote = "That covers the morning check-in. No need for the later call."
    transcript = [say("assistant", "Here is the brief."), say("user", quote)]
    result = fulfill(tmp_path, plan, transcript=transcript, caller_confirmation=quote)
    assert result.get("status") == "fulfilled", result


def test_skip_question_is_owed_only_for_a_delivered_unasked_unfulfilled_plan(tmp_path):
    plan = register(tmp_path)
    owed = lambda turns: unasked_skip_question(str(tmp_path), [plan], turns)  # noqa: E731
    delivered = [say("assistant", BRIEF), say("user", "Thanks, that's it.")]

    assert owed(delivered) == skip_question(plan)
    assert owed([*delivered, say("assistant", "Take care.")]) == skip_question(plan)
    assert owed([]) is None
    # An unrelated early call, even one where the caller names the topic.
    assert owed([say("assistant", "Sure."), say("user", BRIEF)]) is None
    assert owed([*delivered, say("assistant", QUESTION)]) is None
    fulfill(tmp_path, plan)
    assert owed(delivered) is None


def test_a_rejected_fulfillment_attempt_owes_the_skip_question(tmp_path):
    """2026-12-21: a paraphrased brief, a rejected "Yeah, but ..." and no re-ask."""
    plan = register(tmp_path)
    turns = [
        say("assistant", "Quick rundown: the release shipped, nothing else waits."),
        say("assistant", "Does that cover the daily standup, so I can skip"),
        say("user", "Yeah But you have a post-call session."),
    ]
    rejected = fulfill(
        tmp_path, plan, transcript=turns, caller_confirmation=turns[-1].text
    )
    assert "error" in rejected, rejected
    owed = lambda **kw: unasked_skip_question(str(tmp_path), [plan], turns, **kw)  # noqa: E731

    # Too little of the prepared text was spoken to count as delivered.
    assert owed() is None
    assert owed(attempted={plan["plan_id"]: 3}) == reconfirm_question(plan)
    assert owed(attempted={"another-plan": 3}) is None
    # A reflexive attempt on an unrelated call owes nothing.
    unrelated = [say("assistant", "Hi Erik."), say("user", "Yeah, hi")]
    assert (
        unasked_skip_question(str(tmp_path), [plan], unrelated, {plan["plan_id"]: 2})
        is None
    )
    asked = [*turns, say("assistant", QUESTION)]
    assert (
        unasked_skip_question(str(tmp_path), [plan], asked, {plan["plan_id"]: 3})
        is None
    )
    fulfill(tmp_path, plan)
    assert owed(attempted={plan["plan_id"]: 3}) is None


@pytest.mark.asyncio
async def test_hangup_is_deferred_once_then_always_ends_the_call():
    ended = []

    async def on_hangup(reason):
        ended.append(reason)

    bridge = GptmeToolBridge(
        on_hangup=on_hangup, pending_hangup_question=lambda: QUESTION
    )
    first = await bridge.handle_function_call("hangup", {"reason": "bye"})
    assert first["status"] == "question_pending" and first["question"] == QUESTION
    assert ended == []
    second = await bridge.handle_function_call("hangup", {"reason": "bye"})
    assert second["status"] == "hanging_up" and ended == ["bye"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [False, True])
async def test_hangup_proceeds_when_no_question_is_owed_or_the_check_fails(failing):
    ended = []

    async def on_hangup(reason):
        ended.append(reason)

    def check():
        if failing:
            raise OSError("unreadable receipt")
        return None

    bridge = GptmeToolBridge(on_hangup=on_hangup, pending_hangup_question=check)
    result = await bridge.handle_function_call("hangup", {"reason": "bye"})
    assert result["status"] == "hanging_up" and ended == ["bye"]


def test_deferred_hangup_makes_the_model_speak_the_question():
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    respond = OpenAIRealtimeClient._should_auto_respond_after_function_output
    assert respond("hangup", {"status": "question_pending"}) is True
    assert respond("hangup", {"status": "hanging_up"}) is False


@pytest.mark.asyncio
async def test_a_goodbye_before_the_brief_does_not_spend_the_question():
    owed = [None, QUESTION]
    ended = []

    async def on_hangup(reason):
        ended.append(reason)

    bridge = GptmeToolBridge(
        on_hangup=on_hangup, pending_hangup_question=lambda: owed.pop(0)
    )
    # The caller speaks over this hangup, cancels it and asks for the standup.
    first = await bridge.handle_function_call("hangup", {})
    assert first["status"] == "hanging_up"
    second = await bridge.handle_function_call("hangup", {})
    assert second["status"] == "question_pending"
    third = await bridge.handle_function_call("hangup", {})
    assert third["status"] == "hanging_up" and len(ended) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "during_grace,ends",
    [
        ("nothing", True),
        ("asked", False),
        ("caller speaks", False),
        ("fails", True),
        ("recheck fails", True),
        ("recheck fails while caller speaks", False),
    ],
)
async def test_transcript_fallback_waits_for_an_owed_question_but_still_ends(
    monkeypatch, during_grace, ends
):
    import asyncio

    import gptme_voice.realtime.server as module

    server = module.VoiceServer()
    ended, questions = [], [QUESTION]
    failing = during_grace == "fails"

    async def schedule(*_args, **kwargs):
        ended.append(kwargs["source"])

    def owed():
        if failing:
            raise OSError("unreadable receipt")
        return questions[0] if questions else None

    monkeypatch.setattr(server, "_schedule_hangup", schedule)
    monkeypatch.setattr(module, "_OWED_QUESTION_GRACE_SECONDS", 0.05)
    transcript = [module.TranscriptTurn(role="user", text="Goodbye.")]
    on_ai, on_user, _ = server._make_transcript_callbacks(
        transcript=transcript,
        websocket=object(),
        source="twilio",
        call_sid="CA1",
        pending_hangup_question=owed,
    )
    await on_ai("I'll end the call now.")
    await asyncio.sleep(0)
    # A failing check must not keep the line open, so it ends at once.
    assert bool(ended) is (during_grace == "fails")
    failing = "fails" in during_grace
    if during_grace == "asked":
        questions.clear()
    elif "caller speaks" in during_grace:
        on_user("Wait, one more thing.", "item-2")
    await asyncio.sleep(0.15)
    assert ended == (["twilio:transcript-fallback"] if ends else [])


def test_planned_call_guidance_defers_live_feedback(tmp_path):
    """Early inbound standups defer feedback and new investigations to after the call."""
    from gptme_voice.realtime.planned_calls import LIVE_FEEDBACK_DEFERRAL

    guidance = planned_call_guidance([register(tmp_path)])
    assert LIVE_FEEDBACK_DEFERRAL in guidance
    assert "after the call" in guidance
    assert "Do not promise automatic follow-up." in guidance
    assert (
        "ask the caller to record the request in their usual follow-up channel"
        in guidance
    )
    assert "unless a post-call workflow is configured" not in guidance


def test_a_rejected_answer_to_the_skip_question_owes_it_once_more(tmp_path):
    """2026-12-30: "Yeah. But how many ...?" was rejected and nobody asked again."""
    plan = register(tmp_path)

    def say(role, text):
        return SimpleNamespace(role=role, text=text)

    def owed(attempted):
        return unasked_skip_question(str(tmp_path), [plan], transcript, attempted)

    transcript = [
        say("assistant", f"{plan['context']['text']} {skip_question(plan)}"),
        say("user", "Yeah. But how many CPU minutes did you save in total?"),
    ]
    # The agent may quote only the yes, or the whole turn as the tool asks.
    for quote in ("Yeah.", transcript[-1].text):
        rejected = fulfill(
            tmp_path, plan, transcript=transcript, caller_confirmation=quote
        )
        assert "respond to that first" in rejected["error"]
        assert "ask the same question once more" in rejected["error"]
    assert owed({}) is None
    attempt = {plan["plan_id"]: len(transcript)}
    assert owed(attempt) == reconfirm_question(plan)
    transcript += [say("assistant", reconfirm_question(plan)), say("user", "Yes.")]
    assert owed(attempt) is None
    confirmed = fulfill(
        tmp_path, plan, transcript=transcript, caller_confirmation="Yes."
    )
    assert confirmed.get("status") == "fulfilled", confirmed


@pytest.mark.parametrize(
    ("answer", "asked_again"),
    [
        ("Yes. But keep the later call.", False),
        ("Yeah, but don't skip it.", False),
        ("No, call me later.", False),
        ("Yeah. No need for the call. What about the budget?", True),
        ("Yeah. But how many minutes did you save?", True),
        ("Yeah. Keep going: what about the budget?", True),
        ("Yeah. Call me Sam, by the way. What about the budget?", True),
        ("Yeah, I still want to hear about the CI. How long did it take?", True),
        ("Yeah, no, that covers it. What about the budget?", True),
        ("Yep, no, that is done. How long did it take?", True),
        ("Yeah, nope, that covers it. What about the budget?", True),
        ("Yep, nah, that is done. How long did it take?", True),
        ("Nope, that was a different thing. What about the budget?", False),
        ("Nah. How is the CI?", False),
        ("Yes, don't call me later. How many minutes did you save?", True),
        ("Yeah, no need to call me back. What about the budget?", True),
        ("Yes, you don't have to keep the later call. How is the CI?", True),
        ("Yes, I do not want you to call me again. How is the CI?", True),
        ("Yeah, but don't cancel, call me later.", False),
        ("Not now, call me later.", False),
    ],
)
def test_a_caller_who_keeps_the_later_call_is_not_asked_again(
    tmp_path, answer, asked_again
):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant", text=f"{plan['context']['text']} {skip_question(plan)}"
        ),
        SimpleNamespace(role="user", text=answer),
    ]
    rejected = fulfill(
        tmp_path, plan, transcript=transcript, caller_confirmation=answer
    )
    assert "error" in rejected
    owed = unasked_skip_question(
        str(tmp_path), [plan], transcript, {plan["plan_id"]: len(transcript)}
    )
    assert owed == (reconfirm_question(plan) if asked_again else None)


@pytest.mark.parametrize(
    "correction", ["Actually, keep the later call.", "No, thanks."]
)
def test_a_corrected_answer_before_the_assistant_replies_keeps_the_call(
    tmp_path, correction
):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant", text=f"{plan['context']['text']} {skip_question(plan)}"
        ),
        SimpleNamespace(role="user", text="Yes."),
        SimpleNamespace(role="user", text=correction),
    ]
    rejected = fulfill(
        tmp_path, plan, transcript=transcript, caller_confirmation="Yes."
    )
    assert "error" in rejected
    assert (
        unasked_skip_question(
            str(tmp_path), [plan], transcript, {plan["plan_id"]: len(transcript)}
        )
        is None
    )


def test_a_later_no_is_not_the_answer_to_the_skip_question(tmp_path):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant", text=f"{plan['context']['text']} {skip_question(plan)}"
        ),
        SimpleNamespace(role="user", text="Yeah. But how many minutes did you save?"),
        SimpleNamespace(role="assistant", text="About 40."),
        SimpleNamespace(role="user", text="Nope, that's all, thanks."),
    ]
    # The agent retried the tool after the later turns, moving the attempt mark.
    owed = unasked_skip_question(
        str(tmp_path), [plan], transcript, {plan["plan_id"]: len(transcript)}
    )
    assert owed == reconfirm_question(plan)


def test_a_no_to_another_question_does_not_keep_the_later_call(tmp_path):
    plan = register(tmp_path)
    transcript = [
        SimpleNamespace(
            role="assistant", text=f"{plan['context']['text']} {skip_question(plan)}"
        ),
        SimpleNamespace(role="assistant", text="Do you need anything else?"),
        SimpleNamespace(role="user", text="No, thanks."),
    ]
    owed = unasked_skip_question(
        str(tmp_path), [plan], transcript, {plan["plan_id"]: len(transcript)}
    )
    assert owed == reconfirm_question(plan)


def test_hangup_waits_for_the_reconfirmation_but_never_more_than_twice():
    from gptme_voice.realtime.planned_calls import DeferOnce

    question = ["first"]
    defer = DeferOnce(lambda: question[0])
    assert [defer(), defer()] == ["first", None]
    question[0] = "again"  # The answer to the first question was rejected.
    assert [defer(), defer()] == ["again", None]
    question[0] = "third"
    assert defer() is None

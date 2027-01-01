"""Regression coverage for terminating a call only after farewell playback."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from gptme_voice.realtime import server as server_module
from gptme_voice.realtime.server import VoiceServer


def test_rest_termination_does_not_precede_farewell_wait(monkeypatch):
    """The former delay ran AFTER the authoritative REST hangup."""

    async def run():
        server = VoiceServer(openai_api_key="test")
        rest = Mock()
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(
            server_module,
            "_get_config_env",
            lambda key: "test" if key.startswith("TWILIO_") else None,
        )
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def farewell_wait(_seconds):
            waiting.set()
            await release.wait()

        monkeypatch.setattr(server_module.asyncio, "sleep", farewell_wait)
        ws = Mock()
        task = asyncio.create_task(
            server._schedule_hangup(
                ws, source="twilio:tool", reason="goodbye", call_sid="CA-test"
            )
        )
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            assert not rest.called, "Twilio terminated while farewell was still pending"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


class PlaybackSocket:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.closed = False

    async def send_text(self, message):
        import json

        await self.messages.put(json.loads(message))

    async def close(self):
        self.closed = True


async def next_mark(ws):
    message = await asyncio.wait_for(ws.messages.get(), timeout=1)
    assert message["event"] == "mark"
    assert message["streamSid"] == "MZ-test"
    return message["mark"]["name"]


def test_generation_and_matching_playback_ack_both_required():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        ws = PlaybackSocket()
        playback = TwilioPlayback(ws, "MZ-test")
        playback.response_started()
        drain = asyncio.create_task(playback.wait_until_played())
        await asyncio.sleep(0)
        assert ws.messages.empty()
        playback.audio_sent()
        playback.response_finished()
        mark = await next_mark(ws)
        assert not drain.done()
        playback.acknowledge("unrelated-mark")
        await asyncio.sleep(0)
        assert not drain.done()
        playback.acknowledge(mark)
        await asyncio.wait_for(drain, timeout=1)

    asyncio.run(run())


def test_audio_queued_after_mark_requires_another_mark():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        ws = PlaybackSocket()
        playback = TwilioPlayback(ws, "MZ-test")
        playback.audio_sent()
        drain = asyncio.create_task(playback.wait_until_played())
        first = await next_mark(ws)
        playback.response_started()
        playback.audio_sent()
        playback.acknowledge(first)
        await asyncio.sleep(0)
        assert not drain.done()
        assert ws.messages.empty()
        playback.response_finished()
        second = await next_mark(ws)
        assert first != second
        playback.acknowledge(first)
        await asyncio.sleep(0)
        assert not drain.done()
        playback.acknowledge(second)
        await asyncio.wait_for(drain, timeout=1)

    asyncio.run(run())


def test_speech_cancels_tool_and_late_transcript_fallback(monkeypatch):
    from gptme_voice.realtime.playback import TwilioPlayback
    from gptme_voice.realtime.server import TranscriptTurn
    from gptme_voice.realtime.tool_bridge import GptmeToolBridge

    async def run():
        ws = PlaybackSocket()
        server = VoiceServer(openai_api_key="test")
        rest = Mock()
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: "test")
        playback = TwilioPlayback(ws, "MZ-test")
        server._authenticated_stream_calls.add("CA-test")
        on_ai, _, on_hangup = server._make_transcript_callbacks(
            transcript=[TranscriptTurn(role="user", text="Goodbye")],
            websocket=ws,
            source="twilio",
            call_sid="CA-test",
            playback=playback,
        )
        bridge = GptmeToolBridge(workspace="/fake/workspace", on_hangup=on_hangup)
        playback.response_started()
        result = await bridge.handle_function_call("hangup", {})
        assert result["status"] == "hanging_up"
        # No yield here: the scheduling callback must already have run.
        pending = playback.hangup_task
        assert pending is not None
        playback.cancel_hangup()
        await on_ai("I'll hang up now.")
        playback.response_finished()
        await asyncio.gather(pending, return_exceptions=True)
        assert pending.cancelled()
        assert playback.hangup_task is pending
        assert not rest.called
        assert not ws.closed
        assert "CA-test" in server._authenticated_stream_calls
        # A later, genuine farewell remains usable.
        playback.response_started()
        await on_hangup("goodbye again")
        playback.response_finished()
        mark = await next_mark(ws)
        playback.acknowledge(mark)
        await asyncio.wait_for(playback.hangup_task, timeout=1)
        rest.return_value.calls.return_value.update.assert_called_once_with(
            status="completed"
        )
        assert ws.closed
        assert "CA-test" not in server._authenticated_stream_calls

    asyncio.run(run())


@pytest.mark.parametrize("missing_event", ["response.done", "mark"])
def test_playback_timeout_preserves_termination(monkeypatch, caplog, missing_event):
    from gptme_voice.realtime import playback as playback_module

    async def run():
        monkeypatch.setattr(playback_module, "HANGUP_DRAIN_TIMEOUT_SECONDS", 0.01)
        ws = PlaybackSocket()
        playback = playback_module.TwilioPlayback(ws, "MZ-test")
        if missing_event == "response.done":
            playback.response_started()
        server = VoiceServer(openai_api_key="test")
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: None)
        await asyncio.wait_for(
            server._schedule_hangup(
                ws,
                source="twilio:tool",
                reason="bye",
                call_sid="CA-test",
                playback=playback,
            ),
            timeout=1,
        )
        assert ws.closed
        assert "playback unconfirmed" in caplog.text

    asyncio.run(run())


def test_hangup_receipt_does_not_generate_another_response():
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    assert not OpenAIRealtimeClient._should_auto_respond_after_function_output(
        "hangup", {"status": "hanging_up"}
    )
    assert OpenAIRealtimeClient._should_auto_respond_after_function_output(
        "hangup", {"status": "not_supported"}
    )


def test_rest_failure_still_closes_websocket_after_playback(monkeypatch):
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        server = VoiceServer(openai_api_key="test")
        rest = Mock()
        rest.return_value.calls.return_value.update.side_effect = RuntimeError(
            "offline"
        )
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: "test")
        ws = PlaybackSocket()
        playback = TwilioPlayback(ws, "MZ-test")
        task = asyncio.create_task(
            server._schedule_hangup(
                ws,
                source="twilio:tool",
                reason="bye",
                call_sid="CA-test",
                playback=playback,
            )
        )
        mark = await next_mark(ws)
        assert not rest.called
        playback.acknowledge(mark)
        await asyncio.wait_for(task, timeout=1)
        assert ws.closed
        rest.return_value.calls.return_value.update.assert_called_once_with(
            status="completed"
        )

    asyncio.run(run())


def test_stalled_rest_termination_is_bounded(monkeypatch, caplog):
    """The terminal task ignores cancellation, so REST must not hang it."""

    async def run():
        server = VoiceServer(openai_api_key="test")
        release = threading.Event()
        rest = Mock()
        rest.return_value.calls.return_value.update.side_effect = (
            lambda **_: release.wait(5)
        )
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: "test")
        monkeypatch.setattr(server_module, "_TWILIO_REST_TIMEOUT_SECONDS", 0.01)
        ws = PlaybackSocket()
        try:
            await asyncio.wait_for(
                server._terminate_call(ws, source="twilio:tool", call_sid="CA-test"),
                timeout=1,
            )
            assert ws.closed
            assert "Failed to terminate Twilio call" in caplog.text
        finally:
            release.set()

    asyncio.run(run())


def test_disconnect_during_drain_still_completes_call(monkeypatch):
    """A dropped transport must not skip the authoritative REST kill."""

    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        server = VoiceServer(openai_api_key="test")
        rest = Mock()
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: "test")
        ws = PlaybackSocket()
        playback = TwilioPlayback(ws, "MZ-test")
        task = asyncio.create_task(
            server._schedule_hangup(
                ws,
                source="twilio:tool",
                reason="bye",
                call_sid="CA-test",
                playback=playback,
            )
        )
        await next_mark(ws)
        # The websocket handler's finally block, on a mid-drain disconnect.
        playback.stopped = True
        playback.disconnected = True
        playback.cancel_hangup()
        playback.hangup_task = task
        task.cancel()
        task.cancel()
        await asyncio.wait_for(task, timeout=1)
        rest.return_value.calls.return_value.update.assert_called_once_with(
            status="completed"
        )

    asyncio.run(run())


def test_transport_error_during_drain_still_completes_call(monkeypatch):
    """A closed socket mid-mark must not raise out of the hangup task.

    ``websockets.ConnectionClosed`` (an ``Exception``, not an ``OSError``)
    escapes ``_drain``'s ``send_text``. Before this was handled, the exception
    propagated out of ``_schedule_hangup`` and the authoritative REST kill
    never ran, leaving the call live at the platform level.
    """

    from gptme_voice.realtime.playback import TwilioPlayback

    class DroppingSocket(PlaybackSocket):
        def __init__(self):
            super().__init__()
            self.dropped = True

        async def send_text(self, message):
            if self.dropped:
                # Stand-in for websockets.exceptions.ConnectionClosed.
                raise ConnectionError("no close frame received or sent")
            await super().send_text(message)

    async def run():
        server = VoiceServer(openai_api_key="test")
        rest = Mock()
        monkeypatch.setattr("twilio.rest.Client", rest)
        monkeypatch.setattr(server_module, "_get_config_env", lambda key: "test")
        ws = DroppingSocket()
        playback = TwilioPlayback(ws, "MZ-test")
        task = asyncio.create_task(
            server._schedule_hangup(
                ws,
                source="twilio:tool",
                reason="bye",
                call_sid="CA-test",
                playback=playback,
            )
        )
        playback.hangup_task = task
        await asyncio.wait_for(task, timeout=2)
        rest.return_value.calls.return_value.update.assert_called_once_with(
            status="completed"
        )

    asyncio.run(run())


def test_response_callbacks_preserve_legacy_positional_transcript_arguments():
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    transcript_callback = Mock()
    client = OpenAIRealtimeClient("test", None, None, None, transcript_callback)
    assert client.on_transcript is transcript_callback
    assert client.on_response_start is None
    assert client.on_response_end is None


@pytest.mark.parametrize("trigger", ["tool", "transcript"])
def test_interrupted_response_cannot_rearm_hangup(trigger):
    from gptme_voice.realtime.playback import TwilioPlayback
    from gptme_voice.realtime.server import TranscriptTurn

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        on_ai, on_user, on_hangup = VoiceServer(
            openai_api_key="test"
        )._make_transcript_callbacks(
            transcript=[TranscriptTurn(role="user", text="Goodbye")],
            websocket=playback.websocket,
            source="twilio",
            call_sid="CA-test",
            playback=playback,
        )

        async def fire():
            if trigger == "tool":
                await on_hangup("goodbye")
            else:
                await on_ai("I'll hang up now.")

        playback.response_started()
        playback.cancel_hangup()
        # A late transcription of the caller's speech does not make the
        # interrupted response's own events eligible again.
        on_user("bye", "item-1")
        await fire()
        assert playback.hangup_task is None

    asyncio.run(run())


def test_transcription_after_next_response_start_keeps_fallback(monkeypatch):
    """Input transcription is asynchronous and often follows response.created."""

    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        server = VoiceServer(openai_api_key="test")
        monkeypatch.setattr(server, "_schedule_hangup", AsyncMock())
        on_ai, on_user, _ = server._make_transcript_callbacks(
            transcript=[],
            websocket=playback.websocket,
            source="twilio",
            call_sid="CA-test",
            playback=playback,
        )
        playback.cancel_hangup()  # speech_started for the caller's "bye"
        playback.response_started()
        on_user("bye", "item-1")
        await on_ai("I'll hang up now.")
        assert playback.hangup_task is not None
        await playback.hangup_task

    asyncio.run(run())


def test_caller_speech_cuts_only_a_reply_still_generating_or_playing():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        playback.cancel_hangup()  # Nothing is playing: not a cut.
        assert playback.cuts == []
        playback.response_started()
        playback.cancel_hangup()  # Still generating.
        assert len(playback.cuts) == 1
        playback.response_finished()
        playback.audio_sent(8000 * 60)  # A minute of audio is queued.
        playback.cancel_hangup()  # Still playing.
        assert len(playback.cuts) == 2
        playback.cancel_hangup()  # The clear emptied the buffer.
        assert len(playback.cuts) == 2

    asyncio.run(run())


def test_a_cut_names_when_the_run_of_replies_it_cleared_began():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        created = playback._generated_at  # The player is idle from here.
        await asyncio.sleep(0.01)
        playback.response_started()  # A
        playback.audio_sent(8000 * 60)
        playback.response_finished()
        playback.response_started()  # B, while A's audio is still queued.
        playback.cancel_hangup()
        # The cut reaches back to when the player went idle, so it covers A as
        # well as B, and A's start stamp may precede the call to response_started.
        assert playback.cuts[0].since == created
        playback.response_finished()
        await asyncio.sleep(0.01)
        playback.response_started()  # C, after everything went quiet.
        playback.cancel_hangup()
        # C's run began after A and B were done and cleared.
        assert playback.cuts[1].since >= playback.cuts[0].at

    asyncio.run(run())


def test_a_cut_counts_the_replies_of_the_run_that_had_finished_playing(monkeypatch):
    from gptme_voice.realtime.playback import PLAYOUT_LAG_SECONDS, TwilioPlayback

    clock = _Clock(monkeypatch)

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        playback.response_started()  # A: a short brief.
        playback.audio_sent(800)  # 0.1 s of audio.
        playback.response_finished()
        playback.response_started()  # B, while A is still queued.
        playback.audio_sent(8000 * 60)  # A minute of audio.
        # A has played out including Twilio's buffer; B is still generating.
        clock.now += 0.15 + PLAYOUT_LAG_SECONDS
        playback.cancel_hangup()
        assert playback.cuts[0].heard == 1
        # The caller speaks again before B finishes generating: that is a new
        # run, so A is not counted as lost with it.
        playback.cancel_hangup()
        assert len(playback.cuts) == 2
        assert playback.cuts[1].since >= playback.cuts[0].at
        assert playback.cuts[1].heard == 0

    asyncio.run(run())


def test_a_tool_sound_cue_is_no_reply_in_the_run():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        playback.response_started()  # A reply that only calls a tool.
        playback.audio_sent(80, reply=False)  # The action cue: no transcript turn.
        playback.response_finished()
        playback.response_started()  # B: the brief.
        playback.audio_sent(8000 * 60)
        playback.cancel_hangup()
        assert playback.cuts[0].heard == 0

    asyncio.run(run())


def test_a_tool_sound_cue_delays_the_audio_queued_after_it():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        playback.audio_sent(4000, reply=False)  # A cue of 0.5 s.
        playback.response_started()
        playback.audio_sent(80)  # 10 ms of speech, queued behind the cue.
        playback.response_finished()
        await asyncio.sleep(0.05)
        assert playback.is_playing()
        playback.cancel_hangup()
        assert playback.cuts[0].heard == 0

    asyncio.run(run())


def test_late_audio_of_a_cut_reply_is_no_reply_in_the_next_run():
    from gptme_voice.realtime.playback import TwilioPlayback

    async def run():
        playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
        playback.response_started()  # A
        playback.audio_sent(8000 * 60)
        playback.cancel_hangup()
        playback.audio_sent(400)  # Under way when A was cut: 50 ms.
        playback.response_finished()
        playback.response_started()  # B: the brief.
        playback.audio_sent(8000 * 60)
        await asyncio.sleep(0.1)  # A's late chunk has played out, B has not.
        playback.cancel_hangup()
        assert playback.cuts[1].heard == 0

    asyncio.run(run())


class _Clock:
    """A fake ``time.monotonic``, to cut a reply at an exact moment of its audio."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr("time.monotonic", lambda: self.now)


def _speak(playback, seconds, *, cue=0.0):
    """A reply generated at once whose audio then plays for ``seconds``."""
    if cue:
        playback.audio_sent(int(8000 * cue), reply=False)
    playback.response_started()
    playback.audio_sent(8000 * seconds)
    playback.response_finished()


def test_a_farewell_mark_does_not_confirm_a_later_reply(monkeypatch):
    from types import SimpleNamespace

    from gptme_voice.realtime import playback as playback_module

    async def run():
        clock = SimpleNamespace(now=1000.0)
        monkeypatch.setattr(
            playback_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
        )
        ws = PlaybackSocket()
        playback = playback_module.TwilioPlayback(ws, "MZ-test")
        _speak(playback, seconds=3)
        drain = asyncio.create_task(playback.wait_until_played())
        mark = await next_mark(ws)
        clock.now += 3.1
        playback.acknowledge(mark)
        await asyncio.wait_for(drain, timeout=1)
        assert not playback.is_delivery_pending()
        # The next run is not covered by the accepted farewell mark.
        _speak(playback, seconds=10)
        assert playback.is_delivery_pending()
        clock.now += 2
        playback.disconnected = True
        playback.cancel_hangup()
        assert playback.cuts[-1].heard == 0
        assert playback.cuts[-1].partial == 0.0

    asyncio.run(run())


def test_a_cut_names_how_much_of_the_reply_that_was_playing_was_heard(monkeypatch):
    from gptme_voice.realtime.playback import PLAYOUT_LAG_SECONDS, TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    _speak(playback, 40)  # The brief.
    clock.now += 38  # The caller says "mm-hmm" at second 38.
    playback.cancel_hangup()
    cut = playback.cuts[0]
    assert cut.heard == 0
    # The lag is not counted as heard, so the estimate errs towards unheard.
    assert cut.partial == pytest.approx((38 - PLAYOUT_LAG_SECONDS) / 40)


@pytest.mark.parametrize("elapsed", [38, 45])
def test_a_disconnect_does_not_credit_elapsed_time_before_detection(
    monkeypatch, elapsed
):
    from gptme_voice.realtime.playback import TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    _speak(playback, 40)
    # The link died early, but the handler notices only much later, possibly
    # after even the estimated end of playback. This is the handler's finally.
    clock.now += elapsed
    playback.stopped = True
    playback.disconnected = True
    playback.cancel_hangup()
    assert len(playback.cuts) == 1
    assert playback.cuts[0].heard == 0
    assert playback.cuts[0].partial == 0.0


def test_the_opening_of_a_cut_reply_is_heard_only_after_the_lag(monkeypatch):
    from gptme_voice.realtime.playback import TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    _speak(playback, 40)
    clock.now += 0.5  # Still inside the buffer Twilio plays from.
    playback.cancel_hangup()
    assert playback.cuts[0].partial == 0.0


def test_the_reply_after_the_ones_that_played_is_the_partial_one(monkeypatch):
    from gptme_voice.realtime.playback import PLAYOUT_LAG_SECONDS, TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    _speak(playback, 10)  # A: 0-10 s.
    _speak(playback, 20)  # B: queued behind A, 10-30 s.
    clock.now += 20  # The caller speaks over B halfway.
    playback.cancel_hangup()
    cut = playback.cuts[0]
    assert cut.heard == 1
    assert cut.partial == pytest.approx((10 - PLAYOUT_LAG_SECONDS) / 20)


def test_a_reply_still_generating_is_not_counted_as_partly_heard(monkeypatch):
    from gptme_voice.realtime.playback import TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    playback.response_started()
    playback.audio_sent(8000 * 10)  # Not finished: its length is not known.
    clock.now += 5
    playback.cancel_hangup()
    assert playback.cuts[0].partial == 0.0


def test_the_quiet_before_a_reply_is_not_part_of_what_was_heard(monkeypatch):
    from gptme_voice.realtime.playback import PLAYOUT_LAG_SECONDS, TwilioPlayback

    clock = _Clock(monkeypatch)
    playback = TwilioPlayback(PlaybackSocket(), "MZ-test")
    _speak(playback, 10, cue=5)  # A sound cue first: the speech starts at 5 s.
    clock.now += 10
    playback.cancel_hangup()
    # Five seconds into the speech, not ten.
    assert playback.cuts[0].partial == pytest.approx((5 - PLAYOUT_LAG_SECONDS) / 10)

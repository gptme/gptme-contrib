"""A scheduled request goes into the recipient's live call instead of ringing them.

The server tests run the real app on a loopback port with the real scheduler
client and a Twilio media-stream WebSocket; only the voice model is faked.
"""

import asyncio
import contextlib
import functools
import http.client
import json
import socket
import time
import urllib.error
from types import SimpleNamespace

import pytest
import uvicorn
import websockets
from gptme_voice.realtime import live_delivery
from gptme_voice.realtime import server as server_mod
from gptme_voice.realtime.call_record import utc_now_iso
from gptme_voice.realtime.live_delivery import (
    deliver_into_live_call,
    sign_body,
    verify_body,
)
from gptme_voice.realtime.openai_client import SessionConfig
from gptme_voice.realtime.planned_calls import is_planned_call_fulfilled
from gptme_voice.realtime.server import SessionBootstrap, TranscriptTurn, VoiceServer
from gptme_voice.realtime.twilio_integration import sign_stream_params

PHONE = "+15551212"
TOKEN = "test-token"
BRIEF = "Release shipped yesterday. Decide pricing experiment before Friday."


def _cut(since: str, at: str, heard: int = 0, partial: float = 0.0):
    from gptme_voice.realtime.playback import Cut

    return Cut(f"2026-12-30T{since}", f"2026-12-30T{at}", heard, partial)


class _Client:
    """Stands in for the voice model: records injections, speaks on demand."""

    def __init__(self, on_ai_transcript, **callbacks):
        self.speak = on_ai_transcript
        self.callbacks = callbacks
        self.injected: list[tuple[str, str]] = []
        self.fail = False
        # Runs while teardown drains the session, like the replies a real model
        # still generates after the phone transport closed.
        self.on_disconnect = None

    async def connect(self):
        pass

    async def send_audio(self, _audio):
        pass

    async def disconnect(self, **_kwargs):
        if self.on_disconnect is not None:
            await self.on_disconnect()

    async def speak_queued(self, text, seconds, *, audible=False):
        """A reply generated at once whose audio then plays for ``seconds``.

        ``audible`` audio is speech, not silence: only that can be counted as
        heard part by part.

        Generation outruns playback: the transcript holds the whole text while
        Twilio has played only the opening, until the stream is cleared or ends.
        """
        self.callbacks["on_response_start"]()
        await self.speak(text)
        sample = b"\xff\x3f" if audible else b"\0\0"
        await self.callbacks["on_audio"](sample * 24000 * seconds)  # 24 kHz PCM16
        self.callbacks["on_response_end"]()

    async def inject_message(self, text, *, label, wait_until_idle, on_send, abandon):
        assert wait_until_idle
        if self.fail:
            raise RuntimeError("socket closed")
        on_send()
        self.injected.append((label, text))
        return True


class _Harness:
    def __init__(self, server, url, clients, ended):
        self.server, self.url, self.clients, self.ended = server, url, clients, ended

    @contextlib.asynccontextmanager
    async def call(self, sid="CAlive", caller=PHONE, stop=True):
        custom = {
            "from_number": caller,
            "body_grant": self.server._mint_twilio_body_grant(caller, sid),
        }
        start = {
            "streamSid": f"MZ{sid}",
            "callSid": sid,
            "customParameters": sign_stream_params(custom, TOKEN),
        }
        before = len(self.ended)
        async with websockets.connect(
            self.url.replace("http", "ws") + "/twilio"
        ) as stream:
            await stream.send(json.dumps({"event": "start", "start": start}))
            await _until(lambda: sid in self.server._connections)
            self.clients[-1].stream = stream
            yield self.clients[-1]
            if stop:
                await stream.send(json.dumps({"event": "stop"}))
                await _until(lambda: len(self.ended) > before)
        await _until(lambda: len(self.ended) > before)

    def schedule(self, **changes):
        values = {
            "request_id": "standup-1",
            "caller": PHONE,
            "purpose": "daily standup",
            "text": BRIEF,
        }
        values.update(changes)
        return asyncio.create_task(
            asyncio.to_thread(deliver_into_live_call, self.url, TOKEN, **values)
        )


async def _until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(live_delivery, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "_get_config_env", {"TWILIO_AUTH_TOKEN": TOKEN}.get)
    server = VoiceServer(workspace=str(tmp_path))
    clients: list[_Client] = []
    ended: list[dict] = []

    def make_client(_config, **kwargs):
        clients.append(_Client(**kwargs))
        return clients[-1]

    async def bootstrap(**_kwargs):
        return SessionBootstrap("Test")

    async def on_end(_caller, _source, _transcript, metadata, **_kwargs):
        ended.append(dict(metadata))

    monkeypatch.setattr(server, "_make_client", make_client)
    monkeypatch.setattr(server, "_build_session_bootstrap", bootstrap)
    monkeypatch.setattr(server, "_on_call_end", on_end)

    def _run(scenario):
        async def main():
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                app = uvicorn.Server(uvicorn.Config(server.app, log_level="error"))
                serving = asyncio.create_task(app.serve(sockets=[sock]))
                await _until(lambda: app.started)
                try:
                    await scenario(
                        _Harness(server, f"http://127.0.0.1:{port}", clients, ended)
                    )
                finally:
                    app.should_exit = True
                    await serving

        asyncio.run(asyncio.wait_for(main(), 20))

    return _run


def test_request_is_spoken_on_the_live_call_once(run, tmp_path):
    async def scenario(h):
        async with h.call() as client:
            first, duplicate = h.schedule(), h.schedule()
            await _until(lambda: client.injected)
            await asyncio.sleep(0.2)
            assert not first.done(), "injected is not yet delivered"
            await client.speak(f"Your standup is due. {BRIEF}")
            assert await first == await duplicate == "delivered"
            assert len(client.injected) == 1
            label, text = client.injected[0]
            assert label == "Scheduled request"
            assert BRIEF in text and "daily standup" in text
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}
        # A retry after the call must not ring either.
        assert await h.schedule() == "delivered"

    run(scenario)
    receipt = json.loads(
        (tmp_path / "state/voice-calls/delivered/standup-1.json").read_text()
    )
    assert receipt["call_sid"] == "CAlive"
    assert receipt["purpose"] == "daily standup"
    # Delivery never claims that the caller confirmed anything.
    assert not is_planned_call_fulfilled(str(tmp_path), "standup-1")


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(
    "error_type", [ConnectionResetError, ConnectionAbortedError, BrokenPipeError]
)
def test_a_lost_http_response_after_injection_is_retried(
    run, monkeypatch, wrapped, error_type
):
    urlopen = live_delivery.urllib.request.urlopen
    lost = []

    @contextlib.contextmanager
    def lose_first_response(*args, **kwargs):
        with urlopen(*args, **kwargs) as response:
            if not lost:
                # The real route has already processed the POST. Model a reset
                # while the real scheduler's _post reads its first response.
                read = response.read

                def lose_read(*read_args, **read_kwargs):
                    read(*read_args, **read_kwargs)
                    lost.append(True)
                    error = error_type("connection lost after processing")
                    if wrapped:
                        error = urllib.error.URLError(error)
                    raise error

                response.read = lose_read
            yield response

    monkeypatch.setattr(live_delivery.urllib.request, "urlopen", lose_first_response)

    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected and lost)
            await client.speak(f"Your standup is due. {BRIEF}")
            assert await scheduled == "delivered"
            assert len(client.injected) == 1

    run(scenario)


def test_a_brief_already_covered_on_this_call_is_not_owed_again(run):
    async def scenario(h):
        async with h.call() as client:
            await client.speak(BRIEF)
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await asyncio.sleep(0.2)
            assert not scheduled.done(), "the agent has not reacted yet"
            await client.speak("Your standup is due, and we already covered it.")
            assert await scheduled == "delivered"

    run(scenario)


def test_a_reply_about_something_else_is_not_the_delivery(run):
    """Most of the brief came up earlier; what was missing is still owed."""

    async def scenario(h):
        async with h.call() as client:
            await client.speak("Release shipped yesterday, we should decide pricing.")
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak("Sure, before that, what's up?")
        assert await scheduled == "no_live_call"

    run(scenario)


def test_a_long_brief_is_not_refused(run):
    async def scenario(h):
        async with h.call() as client:
            text = f"{BRIEF} " + "Så här gick det – “bra”. " * 640
            assert len(text) > 16000
            scheduled = h.schedule(text=text)
            await _until(lambda: client.injected)
            await client.speak(text)
            assert await scheduled == "delivered"

    run(scenario)


def test_call_ending_before_delivery_falls_back_to_dialing(run, tmp_path):
    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak("Goodbye, Sam.")
        assert await scheduled == "no_live_call"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}

    run(scenario)
    assert not (tmp_path / "state/voice-calls/delivered").exists()


def _no_receipt(h, tmp_path):
    assert h.server._live_calls._delivered == set()
    assert not (tmp_path / "state/voice-calls/delivered").exists()


def test_a_brief_played_out_in_full_is_delivered_by_the_live_call(run, tmp_path):
    """Positive control for the partial-playback tests below."""

    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(f"Your standup is due. {BRIEF}", seconds=1)
            # Generated, queued, not yet played: the caller may still speak over it.
            await asyncio.sleep(0.2)
            assert not scheduled.done()
            assert await scheduled == "delivered"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}

    run(scenario)
    assert (tmp_path / "state/voice-calls/delivered/standup-1.json").is_file()


@pytest.mark.parametrize("stop", [True, False], ids=["stop", "disconnect"])
def test_teardown_with_audio_still_queued_does_not_deliver(run, tmp_path, stop):
    """The whole brief is generated, 30 s of audio is queued, the caller leaves.

    ``LiveCalls.close`` itself never asks ``is_playing``: it is the server's
    ``cancel_hangup`` in the stream's ``finally`` that records the cut, so this
    drives the real app instead of calling the helper alone.
    """

    async def scenario(h):
        h.server._twilio_body_grant_idle_s = 0.3
        async with h.call(stop=stop) as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(f"Your standup is due. {BRIEF}", seconds=30)
            await asyncio.sleep(0.2)
            assert not scheduled.done()
            playback = h.server._live_calls._calls[0].is_playing.__self__
            assert playback.is_playing()
        # Not delivered, so the scheduler dials instead of staying silent.
        assert await scheduled == "no_live_call"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}
        assert playback.cuts, "the teardown recorded what the caller did not hear"
        _no_receipt(h, tmp_path)
        # A retry (the next scheduler poll) is still owed, not delivered.
        assert await h.schedule() == "no_live_call"

    run(scenario)


def _speak_over(client):
    """The caller speaks: what the real model reports as speech starting."""
    return client.callbacks["on_speech_started"]()


@pytest.fixture
def short_lag(monkeypatch):
    from gptme_voice.realtime import playback

    monkeypatch.setattr(playback, "PLAYOUT_LAG_SECONDS", 0.1)
    clock = SimpleNamespace(now=time.monotonic())
    monkeypatch.setattr(playback, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def test_a_backchannel_near_the_end_of_a_brief_keeps_it_delivered(
    run, tmp_path, short_lag
):
    """The brief plays for 3 s, the caller says "mm-hmm" after 2.5 s of it."""

    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=3, audible=True
            )
            short_lag.now += 2.5
            await _speak_over(client)
            assert await scheduled == "delivered"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}

    run(scenario)
    assert (tmp_path / "state/voice-calls/delivered/standup-1.json").is_file()


def test_an_interruption_early_in_a_brief_leaves_it_owed(run, tmp_path, short_lag):
    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=3, audible=True
            )
            short_lag.now += 0.5
            await _speak_over(client)
            await asyncio.sleep(0.3)
            assert not scheduled.done()
        assert await scheduled == "no_live_call"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}
        _no_receipt(h, tmp_path)

    run(scenario)


def test_an_earlier_reply_played_in_a_continuous_run_stays_delivered(
    run, tmp_path, short_lag
):
    """The brief (1 s) plays out, the next reply (10 s) is cut after 0.5 s."""

    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=1, audible=True
            )
            await client.speak_queued(
                "Anything else you want to know?", seconds=10, audible=True
            )
            short_lag.now += 1.5
            await _speak_over(client)
            assert await scheduled == "delivered"

    run(scenario)
    assert (tmp_path / "state/voice-calls/delivered/standup-1.json").is_file()


def test_the_caller_leaving_near_the_end_of_a_brief_keeps_it_delivered(
    run, tmp_path, short_lag
):
    """Teardown cuts what is queued, but the caller heard most of the brief."""

    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=3, audible=True
            )
            short_lag.now += 2.5
        assert await scheduled == "delivered"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}

    run(scenario)
    assert (tmp_path / "state/voice-calls/delivered/standup-1.json").is_file()


def test_an_unclean_disconnect_near_the_estimated_end_leaves_the_brief_owed(
    run, tmp_path, short_lag
):
    """No stop or incoming media confirms how long the queued audio played."""

    async def scenario(h):
        h.server._twilio_body_grant_idle_s = 0.3
        async with h.call(stop=False) as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=3, audible=True
            )
            # The server detects the missing stream late. Elapsed time is not
            # proof that the caller heard the audio before the link failed.
            short_lag.now += 2.5
            assert not scheduled.done()
        assert await scheduled == "no_live_call"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}
        _no_receipt(h, tmp_path)
        assert await h.schedule() == "no_live_call"

    run(scenario)


def test_an_unclean_disconnect_reinjects_the_unconfirmed_brief_on_reconnect(
    run, tmp_path, short_lag
):
    async def scenario(h):
        async with h.call(stop=False) as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(
                f"Your standup is due. {BRIEF}", seconds=3, audible=True
            )
            short_lag.now += 2.5
        assert not scheduled.done()
        _no_receipt(h, tmp_path)
        async with h.call() as client:
            await _until(lambda: client.injected)
            await client.speak(BRIEF)
            assert await scheduled == "delivered"

    run(scenario)


def test_a_poll_after_estimated_playout_waits_for_live_media(run, tmp_path, short_lag):
    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(BRIEF, seconds=3, audible=True)
            short_lag.now += 1
            await client.stream.send(
                json.dumps({"event": "media", "media": {"payload": "/w=="}})
            )
            playback = h.server._live_calls._calls[0].is_playing.__self__
            await _until(lambda: playback._last_media_at == short_lag.now)
            short_lag.now += 3.5
            # The scheduler polls while a drop is still undetected. Wall-clock
            # playout alone must not write an irrevocable delivery receipt.
            await asyncio.sleep(0.2)
            assert not scheduled.done()
            _no_receipt(h, tmp_path)
            await client.stream.send(
                json.dumps({"event": "media", "media": {"payload": "/w=="}})
            )
            assert await scheduled == "delivered"

    run(scenario)


@pytest.mark.parametrize("settled_before_drop", [False, True])
def test_a_confirmed_brief_stays_delivered_after_an_unclean_disconnect(
    run, tmp_path, short_lag, settled_before_drop
):
    async def scenario(h):
        async with h.call(stop=False) as client:
            # Hand over the real HTTP request, then stop polling until after
            # teardown unless this case explicitly settles before the drop.
            assert await h.schedule(wait_seconds=0) == "unconfirmed"
            await _until(lambda: client.injected)
            await client.speak_queued(BRIEF, seconds=3, audible=True)
            short_lag.now += 4.5
            await client.stream.send(
                json.dumps({"event": "media", "media": {"payload": "/w=="}})
            )
            playback = h.server._live_calls._calls[0].is_playing.__self__
            await _until(lambda: playback._last_media_at == short_lag.now)
            if settled_before_drop:
                assert await h.schedule() == "delivered"
                assert (
                    tmp_path / "state/voice-calls/delivered/standup-1.json"
                ).is_file()
            else:
                _no_receipt(h, tmp_path)
            # The caller stays silent for a minute, then the socket closes
            # without a Twilio stop. Earlier media confirmed the brief already.
            short_lag.now += 60
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}
        assert await h.schedule() == "delivered"
        assert playback.cuts == []

    run(scenario)
    assert (tmp_path / "state/voice-calls/delivered/standup-1.json").is_file()


@pytest.mark.parametrize("confirmed", [False, True])
def test_a_drop_keeps_only_the_confirmed_prefix_of_a_continuous_run(
    run, tmp_path, short_lag, confirmed
):
    async def scenario(h):
        async with h.call(stop=False) as client:
            assert await h.schedule(wait_seconds=0) == "unconfirmed"
            await _until(lambda: client.injected)
            await client.speak_queued(BRIEF, seconds=3, audible=True)
            await client.speak_queued(
                "Anything else you want to know?", seconds=10, audible=True
            )
            # Media at 5 s confirms A, but B (queued behind it) is pending.
            # Media at 1 s confirms neither; detection at 6 s is not evidence.
            short_lag.now += 5 if confirmed else 1
            await client.stream.send(
                json.dumps({"event": "media", "media": {"payload": "/w=="}})
            )
            playback = h.server._live_calls._calls[0].is_playing.__self__
            await _until(lambda: playback._last_media_at == short_lag.now)
            short_lag.now += 1 if confirmed else 5
            assert playback.is_delivery_pending()
        outcome = "delivered" if confirmed else "not delivered"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": outcome}
        assert playback.cuts[-1].heard == int(confirmed)
        assert playback.cuts[-1].partial == 0.0
        if confirmed:
            assert await h.schedule() == "delivered"
        else:
            _no_receipt(h, tmp_path)

    run(scenario)
    assert (
        tmp_path / "state/voice-calls/delivered/standup-1.json"
    ).is_file() == confirmed


@pytest.mark.parametrize("acknowledged", [False, True], ids=["timeout", "mark"])
def test_a_graceful_hangup_credits_only_mark_confirmed_playback(
    run, tmp_path, short_lag, monkeypatch, acknowledged
):
    from unittest.mock import Mock

    monkeypatch.setattr("gptme_voice.realtime.playback.PLAYOUT_LAG_SECONDS", 1.0)
    monkeypatch.setattr(
        "gptme_voice.realtime.playback.HANGUP_DRAIN_TIMEOUT_SECONDS",
        2.0 if acknowledged else 0.1,
    )
    monkeypatch.setattr(
        server_mod,
        "_get_config_env",
        {"TWILIO_AUTH_TOKEN": TOKEN, "TWILIO_ACCOUNT_SID": "ACtest"}.get,
    )
    rest = Mock()
    monkeypatch.setattr("twilio.rest.Client", rest)

    async def scenario(h):
        async with h.call(stop=False) as client:
            assert await h.schedule(wait_seconds=0) == "unconfirmed"
            await _until(lambda: client.injected)
            client.callbacks["on_user_transcript"]("Goodbye", "bye-1")
            client.caller_speech_generation = 0
            await client.speak_queued(BRIEF, seconds=1, audible=True)
            playback = h.server._live_calls._calls[0].is_playing.__self__
            result = await client.on_function_call("hangup", {"reason": "goodbye"})
            assert result["status"] == "hanging_up"
            while True:
                message = json.loads(await client.stream.recv())
                if message["event"] == "mark":
                    break
            # No inbound media after playout + lag. Only the matching mark can
            # confirm the farewell; merely timing out must not credit the brief.
            short_lag.now += 1.1
            assert not playback.is_playing()
            assert playback.is_delivery_pending()
            if acknowledged:
                await client.stream.send(json.dumps(message))
            await _until(lambda: h.ended)
            assert playback.terminating and playback.disconnected
        outcome = "delivered" if acknowledged else "not delivered"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": outcome}
        rest.return_value.calls.return_value.update.assert_called_once_with(
            status="completed"
        )
        if acknowledged:
            assert await h.schedule() == "delivered"
        else:
            _no_receipt(h, tmp_path)

    run(scenario)
    assert (
        tmp_path / "state/voice-calls/delivered/standup-1.json"
    ).is_file() == acknowledged


@pytest.mark.parametrize("endpoint", ["speech", "stop"])
def test_a_cut_in_the_playout_lag_does_not_credit_the_whole_reply(
    run, tmp_path, short_lag, endpoint, monkeypatch
):
    monkeypatch.setattr("gptme_voice.realtime.playback.PLAYOUT_LAG_SECONDS", 1.0)

    async def scenario(h):
        async with h.call() as client:
            assert await h.schedule(wait_seconds=0) == "unconfirmed"
            await _until(lambda: client.injected)
            await client.speak_queued(BRIEF, seconds=1, audible=True)
            # Estimated audio is over, but with the default 1 s lag only its
            # first 10% has reached the caller. Exercise both endpoint callbacks.
            short_lag.now += 1.1
            playback = h.server._live_calls._calls[0].is_playing.__self__
            assert not playback.is_playing()
            assert playback.is_delivery_pending()
            if endpoint == "speech":
                await _speak_over(client)
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}
        _no_receipt(h, tmp_path)
        assert playback.cuts[-1].heard == 0
        assert playback.cuts[-1].partial == pytest.approx(0.1)

    run(scenario)


@pytest.mark.parametrize("next_reply", [False, True])
def test_a_poll_after_estimated_playout_keeps_a_dropped_brief_owed(
    run, tmp_path, short_lag, next_reply
):
    async def scenario(h):
        h.server._twilio_body_grant_idle_s = 0.3
        async with h.call(stop=False) as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            await client.speak_queued(BRIEF, seconds=3, audible=True)
            short_lag.now += 4.5
            if next_reply:
                # A provider can generate more speech while the stream silently
                # fails. Starting it must not forget the unconfirmed prior run.
                await client.speak_queued("Anything else?", seconds=1, audible=True)
                short_lag.now += 2
            await asyncio.sleep(0.2)
            assert not scheduled.done()
            _no_receipt(h, tmp_path)
        assert await scheduled == "no_live_call"
        _no_receipt(h, tmp_path)

    run(scenario)


def test_a_brief_generated_while_the_session_drains_is_not_delivered(run, tmp_path):
    async def scenario(h):
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)

            async def drain():
                # Teardown has committed the caller's last audio: the model answers
                # into the closed phone line. (Timestamps have millisecond
                # resolution; a model needs longer than that to start a reply.)
                await asyncio.sleep(0.01)
                client.callbacks["on_response_start"]()
                await client.speak(f"Your standup is due. {BRIEF}")
                client.callbacks["on_response_end"]()

            client.on_disconnect = drain
        assert await scheduled == "no_live_call"
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "not delivered"}
        _no_receipt(h, tmp_path)

    run(scenario)


def test_a_dropped_stream_is_not_the_end_of_the_call(run):
    async def scenario(h):
        async with h.call(stop=False) as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
        await asyncio.sleep(0.3)
        assert not scheduled.done(), "the stream may reconnect"
        async with h.call() as client:
            await _until(lambda: client.injected)
            await client.speak(BRIEF)
            assert await scheduled == "delivered"

    run(scenario)


@pytest.mark.parametrize("prewarmed", [False, True])
def test_the_reconnected_leg_is_told_to_cover_the_brief_again(run, prewarmed):
    async def scenario(h):
        async def bootstrap(**_kwargs):
            return SessionBootstrap("Test", context_sources=["prior_leg"])

        async def claim(*_args, **_kwargs):
            return ready

        async def activate():
            pass

        if prewarmed:
            ready = _Client(None)
            ready.activate_session = activate
            ready.session_config = SessionConfig(context_sources=["prior_leg"])
            h.clients.append(ready)
            h.server._claim_prewarm = claim
        else:
            h.server._build_session_bootstrap = bootstrap
        async with h.call() as client:
            scheduled = h.schedule()
            await _until(lambda: client.injected)
            assert "cover all of it again" in client.injected[0][1]
            assert len(h.clients) == 1
        assert await scheduled == "no_live_call"

    run(scenario)


def test_a_dropped_stream_that_never_returns_falls_back_to_dialing(run):
    async def scenario(h):
        h.server._twilio_body_grant_idle_s = 0.3
        async with h.call(stop=False):
            pass
        assert await h.schedule() == "no_live_call"

    run(scenario)


def test_an_old_leg_that_closes_after_the_reconnect_does_not_delay_dialing():
    from gptme_voice.realtime.live_calls import LiveCall, LiveCalls, LiveRequest

    async def main():
        calls = LiveCalls(None)
        old, new = (LiveCall("CA1", PHONE, [], lambda: False, ()) for _ in range(2))
        calls.open(old)
        calls.open(new)
        calls.close(old, reconnect_seconds=90)
        calls.close(new)
        request = LiveRequest("r", PHONE, "daily standup", BRIEF)
        assert await calls.deliver(request) == "no_live_call"

    asyncio.run(main())


class _Socket:
    """Records what the client sends; every send yields, as a real one can."""

    def __init__(self):
        self.sent: list[dict] = []
        self.on_send = None

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        if self.on_send is not None:
            await self.on_send(event)
        await asyncio.sleep(0)


def _realtime_client(**config):
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig

    client = OpenAIRealtimeClient(
        api_key="test", session_config=SessionConfig(**config)
    )
    client._ws = _Socket()
    client._session_ready = asyncio.Event()
    client._session_settled = asyncio.Event()
    return client, client._ws


def _types(socket):
    return [event["type"] for event in socket.sent]


def test_injection_waits_for_the_configured_session_and_its_greeting():
    async def main():
        client, socket = _realtime_client(initial_response_instructions="Say hello.")
        # Speech from before the session was ready is flushed ahead of the
        # greeting, which gives the waiting request a chance to run first.
        client._pending_audio = [b"\1\1", b"\1\1"]
        task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
        await asyncio.sleep(0.01)
        assert socket.sent == []

        await client._handle_event({"type": "session.updated"})
        await asyncio.sleep(0.01)
        assert _types(socket) == ["input_audio_buffer.append"] * 2 + ["response.create"]
        assert socket.sent[-1]["response"] == {"instructions": "Say hello."}

        await client._handle_event({"type": "response.created"})
        await client._handle_event({"type": "response.done"})
        await task
        assert _types(socket)[3:] == ["conversation.item.create", "response.create"]

    asyncio.run(main())


def test_injection_waits_for_a_reply_that_starts_while_it_is_sent():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})

        async def caller_speaks(event):
            if event["type"] == "conversation.item.create":
                await client._handle_event({"type": "response.created"})

        socket.on_send = caller_speaks
        task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
        await asyncio.sleep(0.01)
        assert _types(socket) == ["conversation.item.create"]

        await client._handle_event({"type": "response.done"})
        await task
        assert _types(socket) == ["conversation.item.create", "response.create"]

    asyncio.run(main())


def test_injection_waits_for_the_caller_who_is_speaking():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
        await asyncio.sleep(0.01)
        # The reply to them follows on its own; until it starts, a request for
        # another one would collide with it.
        await client._handle_event({"type": "input_audio_buffer.speech_stopped"})
        await asyncio.sleep(0.01)
        assert socket.sent == []
        await client._handle_event({"type": "response.created"})
        # They speak over that reply: it is their turn again.
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await client._handle_event({"type": "response.done"})
        await asyncio.sleep(0.01)
        assert socket.sent == []
        # Meanwhile a tool's reply is not held up.
        assert not client._tool_response_lock.locked()
        await client._handle_event({"type": "response.created"})
        await client._handle_event({"type": "response.done"})
        await task
        assert _types(socket) == ["conversation.item.create", "response.create"]

    asyncio.run(main())


def test_a_caller_who_starts_speaking_while_the_item_is_sent_is_not_spoken_over():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})

        async def caller_speaks(event):
            await client._handle_event({"type": "input_audio_buffer.speech_started"})

        socket.on_send = caller_speaks
        task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
        await asyncio.sleep(0.01)
        assert _types(socket) == ["conversation.item.create"]
        # Meanwhile a tool's reply is not held up.
        assert not client._tool_response_lock.locked()
        # The reply to the caller has the item in its context.
        await client._handle_event({"type": "response.created"})
        assert await task
        assert _types(socket) == ["conversation.item.create"]

    asyncio.run(main())


def test_noise_while_the_item_is_sent_does_not_leave_it_unspoken(monkeypatch):
    from gptme_voice.realtime import openai_client

    monkeypatch.setattr(openai_client, "_CALLER_TURN_TIMEOUT_SECONDS", 0.05)

    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})

        async def noise(event):
            if event["type"] == "conversation.item.create":
                await client._handle_event(
                    {"type": "input_audio_buffer.speech_started"}
                )

        socket.on_send = noise
        # Counted as speech, but the provider never replies to it.
        assert await asyncio.wait_for(
            client.inject_message("x", wait_until_idle=True), 2
        )
        assert _types(socket) == ["conversation.item.create", "response.create"]

    asyncio.run(main())


def test_injection_does_not_wait_forever_for_speech_that_gets_no_reply(monkeypatch):
    from gptme_voice.realtime import openai_client

    monkeypatch.setattr(openai_client, "_CALLER_TURN_TIMEOUT_SECONDS", 0.05)

    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event({"type": "input_audio_buffer.speech_started"})
        await asyncio.wait_for(client.inject_message("x", wait_until_idle=True), 2)
        assert _types(socket) == ["conversation.item.create", "response.create"]

    asyncio.run(main())


def test_a_reply_that_starts_right_after_the_handover_counts_as_delivery():
    from gptme_voice.realtime.live_calls import LiveCall, LiveCalls, LiveRequest

    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        turns: list[TranscriptTurn] = []

        async def caller_speaks(event):
            if event["type"] == "conversation.item.create":
                await client._handle_event({"type": "response.created"})
                at = utc_now_iso()
                turns.append(TranscriptTurn(role="assistant", text=BRIEF, at=at))

        socket.on_send = caller_speaks
        calls = LiveCalls(None)
        call = LiveCall("CA1", PHONE, turns, lambda: False, ())
        call.inject = functools.partial(
            client.inject_message, label="Scheduled request", wait_until_idle=True
        )
        calls.open(call)
        request = LiveRequest("r", PHONE, "daily standup", BRIEF)
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        # That reply is still being spoken; the call ends with it.
        assert _types(socket) == ["conversation.item.create"]
        assert calls.close(call) == {"r": "delivered"}

    asyncio.run(main())


def test_a_waiting_injection_asks_for_nothing_once_the_call_is_closing():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event({"type": "response.created"})
        task = asyncio.create_task(client.inject_message("x", wait_until_idle=True))
        await asyncio.sleep(0.01)
        client._closing = True
        await client._handle_event({"type": "response.done"})
        await task
        assert socket.sent == []

    asyncio.run(main())


def test_a_request_waiting_behind_a_farewell_is_not_spoken_after_it():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        await client._handle_event({"type": "response.created"})
        ending = False
        sent = []
        task = asyncio.create_task(
            client.inject_message(
                "x",
                wait_until_idle=True,
                on_send=lambda: sent.append(1),
                abandon=lambda: ending,
            )
        )
        await asyncio.sleep(0.01)
        # The farewell's hangup was requested; its reply asks for no follow-up.
        ending = True
        await client._handle_event({"type": "response.done"})
        await task
        assert socket.sent == [] and sent == []

    asyncio.run(main())


def test_a_hangup_while_the_item_is_sent_asks_for_no_reply():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        ending = False

        async def hang_up(event):
            nonlocal ending
            ending = True

        socket.on_send = hang_up
        requested = await client.inject_message(
            "x", wait_until_idle=True, abandon=lambda: ending
        )
        assert _types(socket) == ["conversation.item.create"]
        assert requested is False

    asyncio.run(main())


def test_a_reply_the_caller_spoke_over_is_not_the_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    at = "2026-12-30T09:00:00.000"
    injected = _Injected(LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at=at)
    reply = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:01.000")
    # Generation is done, but the caller spoke over the first seconds of playback.
    assert injected.was_spoken([reply], set())
    assert not injected.was_spoken(
        [reply], set(), [_cut("09:00:00.500", "09:00:03.000")]
    )
    # Its repetition afterwards is the delivery.
    again = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:08.000")
    assert injected.was_spoken(
        [reply, again], set(), [_cut("09:00:00.500", "09:00:03.000")]
    )
    # A cut before the request arrived belongs to an earlier reply.
    assert injected.was_spoken([reply], set(), [_cut("08:58:59.000", "08:59:00.000")])


def test_a_clear_drops_the_audio_of_every_reply_still_queued():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    # A generated the brief and queued 30 s of audio; B started generating after
    # A finished generating; the caller spoke over A's audio during B.
    a = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:01.000")
    b = TranscriptTurn(
        role="assistant", text="Anything else?", at="2026-12-30T09:00:06.000"
    )
    cut = _cut("09:00:00.900", "09:00:08.000")
    assert injected.was_spoken([a, b], set())
    assert not injected.was_spoken([a, b], set(), [cut])


def test_a_reply_that_finished_playing_before_the_cut_stays_delivered():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    # A delivered the brief (1 s of audio); B started generating while A was
    # queued and added 20 s. The caller spoke over B five seconds later: the clear
    # dropped B's audio, not A's, which had finished playing.
    a = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:01.000")
    b = TranscriptTurn(
        role="assistant", text="Anything else?", at="2026-12-30T09:00:01.500"
    )
    assert injected.was_spoken([a, b], set(), [_cut("09:00:00.900", "09:00:06.000", 1)])
    assert not injected.was_spoken(
        [a, b], set(), [_cut("09:00:00.900", "09:00:06.000")]
    )


def test_a_reply_cut_near_its_end_is_still_the_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    # A 40 s brief; the caller says "mm-hmm" at second 38 (a share of 0.9 heard).
    brief = TranscriptTurn(
        role="assistant",
        text=f"Your standup is due. {BRIEF}",
        at="2026-12-30T09:00:01.000",
    )
    late = _cut("09:00:00.900", "09:00:39.000", partial=0.9)
    assert injected.was_spoken([brief], set(), [late])
    # The same cut with no playout evidence stays conservative.
    assert not injected.was_spoken(
        [brief], set(), [_cut("09:00:00.900", "09:00:39.000")]
    )


def test_a_reply_cut_early_is_not_the_delivery_even_with_some_of_it_heard():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    brief = TranscriptTurn(
        role="assistant",
        text=f"Your standup is due. {BRIEF}",
        at="2026-12-30T09:00:01.000",
    )
    # Most of the brief is the part the caller did not hear: not even the words
    # that bring it up count, once the share is less than most of the brief.
    for partial in (0.0, 0.1, 0.3, 0.5):
        assert not injected.was_spoken(
            [brief], set(), [_cut("09:00:00.900", "09:00:09.000", partial=partial)]
        )


def test_only_the_heard_opening_of_a_cut_reply_is_credited():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    # The opening is all the caller heard: the words that are left of the brief
    # in the generated text must not count.
    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    brief = TranscriptTurn(
        role="assistant",
        text="Your standup is due. Release shipped yesterday. "
        "Decide pricing experiment before Friday.",
        at="2026-12-30T09:00:01.000",
    )
    cut = _cut("09:00:00.900", "09:00:09.000", partial=0.5)
    assert not injected.was_spoken([brief], set(), [cut])
    # Once the agent judged it covered, what was heard is the evidence, not the
    # generated text: half of the words are not enough for a paraphrase either.
    assert injected.was_spoken(
        [brief], {"r"}, [_cut("09:00:00.900", "09:00:09.000", partial=0.9)]
    )


def test_a_late_backchannel_leaves_the_partly_heard_reply_before_it_delivered():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    a = TranscriptTurn(
        role="assistant",
        text=f"Your standup is due. {BRIEF}",
        at="2026-12-30T09:00:01.000",
    )
    b = TranscriptTurn(
        role="assistant", text="Anything else?", at="2026-12-30T09:00:01.500"
    )
    # A finished playing (heard=1); B, queued behind it, was the one cut, and
    # none of B is credited.
    cut = _cut("09:00:00.900", "09:00:40.000", heard=1, partial=0.4)
    assert injected.was_spoken([a, b], set(), [cut])
    # The share of the cut applies to the first reply that was not heard in full:
    # a reply after it is unheard whatever the share is.
    again = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:02.000")
    assert not injected.was_spoken(
        [b, again], set(), [_cut("09:00:00.900", "09:00:40.000", partial=0.1)]
    )


def test_the_smaller_share_of_two_cuts_is_what_was_heard():
    from gptme_voice.realtime.live_calls import _heard_shares

    reply = TranscriptTurn(role="assistant", text="x y", at="2026-12-30T09:00:01.000")
    cuts = [
        _cut("09:00:00.900", "09:00:03.000", partial=0.9),
        _cut("09:00:00.900", "09:00:05.000", partial=0.2),
    ]
    assert _heard_shares([reply], cuts, None) == {0: 0.2}


def test_a_resumed_leg_is_told_to_cover_what_the_dropped_leg_may_not_have_said():
    from gptme_voice.realtime.live_calls import LiveRequest

    request = LiveRequest("r", PHONE, "daily standup", BRIEF)
    assert "Do not repeat" in request.message()
    resumed = request.message(resumed=True)
    assert "Do not repeat" not in resumed
    assert "cover all of it again" in resumed
    assert BRIEF in resumed


def test_a_reply_generated_after_the_transport_closed_is_not_the_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    # Teardown commits the caller's pending audio and drains the model, which
    # answers with the brief into a closed phone line.
    late = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:05.000")
    assert injected.was_spoken([late], set())
    assert not injected.was_spoken([late], set(), (), "2026-12-30T09:00:04.000")
    # A reply that began before the line closed was spoken to the caller.
    assert injected.was_spoken([late], set(), (), "2026-12-30T09:00:06.000")


def test_a_heard_reply_before_the_run_the_caller_cut_stays_delivered():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    # A delivered the brief and finished playing. B (a function call, no
    # transcript) began later and was spoken over: that cut is not A's.
    a = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T09:00:01.000")
    assert injected.was_spoken([a], set(), [_cut("09:00:20.000", "09:00:22.000")])


def test_part_of_a_brief_is_not_a_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 0, at="2026-12-30T09:00:00.000"
    )
    part = TranscriptTurn(
        role="assistant",
        text="Release shipped yesterday.",
        at="2026-12-30T09:00:01.000",
    )
    assert not injected.was_spoken([part], set())
    # Once the agent judged it covered, a paraphrase is enough.
    assert injected.was_spoken([part], {"r"})


def test_an_earlier_reply_the_caller_spoke_over_does_not_cover_the_brief():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    first = TranscriptTurn(role="assistant", text=BRIEF, at="2026-12-30T08:59:00.000")
    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 1, at="2026-12-30T09:00:00.000"
    )
    ack = TranscriptTurn(
        role="assistant",
        text="Your standup is due; we already covered it.",
        at="2026-12-30T09:00:02.000",
    )
    assert injected.was_spoken([first, ack], set())
    assert not injected.was_spoken(
        [first, ack], set(), [_cut("08:58:59.000", "08:59:01.000")]
    )


def test_delivery_waits_for_the_playback_the_caller_may_still_cut():
    from gptme_voice.realtime.live_calls import LiveCall, LiveCalls, LiveRequest

    async def main():
        playing = True
        cuts: list = []
        turns: list[TranscriptTurn] = []

        async def inject(text, *, on_send, abandon):
            on_send()
            turns.append(TranscriptTurn(role="assistant", text=BRIEF, at=utc_now_iso()))
            return True

        calls = LiveCalls(None)
        call = LiveCall(
            "CA1",
            PHONE,
            turns,
            lambda: False,
            (),
            cuts=cuts,
            is_playing=lambda: playing,
        )
        call.inject = inject
        calls.open(call)
        request = LiveRequest("r", PHONE, "daily standup", BRIEF)
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        # Generated, but still playing: the caller may speak over it.
        assert await calls.deliver(request) == "injected"
        playing = False
        assert await calls.deliver(request) == "delivered"

    asyncio.run(main())


def test_a_request_dropped_for_a_farewell_is_injected_again_if_the_call_goes_on():
    from gptme_voice.realtime.live_calls import LiveCall, LiveCalls, LiveRequest

    async def main():
        ending = False
        release = asyncio.Event()
        sent: list[str] = []

        async def inject(text, *, on_send, abandon):
            await release.wait()  # Waiting for the current reply to end.
            if abandon():
                return False  # The farewell's hangup is pending.
            on_send()
            sent.append(text)
            return True

        calls = LiveCalls(None)
        call = LiveCall("CA1", PHONE, [], lambda: ending, ())
        call.inject = inject
        calls.open(call)
        request = LiveRequest("r", PHONE, "daily standup", BRIEF)
        assert await calls.deliver(request) == "injected"
        ending = True
        release.set()
        await asyncio.sleep(0.01)
        assert sent == []
        # The caller spoke over the farewell and the call goes on.
        ending = False
        release.clear()
        assert await calls.deliver(request) == "injected"
        release.set()
        await asyncio.sleep(0.01)
        assert len(sent) == 1

    asyncio.run(main())


@pytest.mark.parametrize("said_before_hangup", [False, True])
def test_a_hangup_after_the_handover_leaves_the_request_owed(said_before_hangup):
    """The real client, with a hangup that starts while the item is sent."""
    from gptme_voice.realtime.live_calls import LiveCall, LiveCalls, LiveRequest

    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        ending = False
        turns: list[TranscriptTurn] = []

        async def hang_up(event):
            nonlocal ending
            ending = True
            if said_before_hangup:
                turns.append(
                    TranscriptTurn(role="assistant", text=BRIEF, at=utc_now_iso())
                )

        socket.on_send = hang_up
        calls = LiveCalls(None)
        call = LiveCall("CA1", PHONE, turns, lambda: ending, ())
        call.inject = functools.partial(client.inject_message, wait_until_idle=True)
        calls.open(call)
        request = LiveRequest("r", PHONE, "daily standup", BRIEF)
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        assert _types(socket) == ["conversation.item.create"]
        if said_before_hangup:
            # The reply that hangs up covered it: no second call is owed.
            assert await calls.deliver(request) == "delivered"
            return
        # Nothing is said after the farewell.
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        assert _types(socket) == ["conversation.item.create"]
        # The caller spoke over it and the call goes on.
        socket.on_send = None
        ending = False
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        assert _types(socket) == [
            "conversation.item.create",
            "conversation.item.create",
            "response.create",
        ]
        # A reply is now requested: later polls wait for it.
        assert await calls.deliver(request) == "injected"
        await asyncio.sleep(0.01)
        assert len(_types(socket)) == 3

    asyncio.run(main())


def test_injection_and_a_tool_result_do_not_request_replies_together():
    async def main():
        client, socket = _realtime_client()
        await client._handle_event({"type": "session.updated"})
        client.on_function_call = lambda _name, _arguments: {"ok": True}
        await client._handle_event({"type": "response.created"})
        tasks = [
            asyncio.create_task(client.inject_message("x", wait_until_idle=True)),
            asyncio.create_task(
                client._handle_event(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": "c1",
                        "name": "lookup",
                        "arguments": "{}",
                    }
                )
            ),
        ]
        await asyncio.sleep(0.01)
        assert "response.create" not in _types(socket)
        for expected in (1, 2):
            await client._handle_event({"type": "response.done"})
            await asyncio.sleep(0.01)
            assert _types(socket).count("response.create") == expected
            await client._handle_event({"type": "response.created"})
        await asyncio.gather(*tasks)

    asyncio.run(main())


def test_another_persons_call_does_not_receive_the_request(run):
    async def scenario(h):
        async with h.call(caller="+15559999") as client:
            assert await h.schedule() == "no_live_call"
            assert client.injected == []
        assert "live_requests" not in h.ended[0]

    run(scenario)


def test_delivery_is_remembered_when_no_receipt_can_be_written(
    run, monkeypatch, tmp_path
):
    def full_disk(*_args):
        raise OSError("no space")

    monkeypatch.setattr("gptme_voice.realtime.live_calls._write_once", full_disk)

    async def scenario(h):
        async with h.call() as client:
            # One poll only (no wait): the request is handed over, and no later
            # poll can settle it from the entry the call still holds. Only
            # the lookup of remembered IDs can answer the scheduler after the call.
            assert await h.schedule(wait_seconds=0) == "unconfirmed"
            await _until(lambda: client.injected)
            assert len(client.injected) == 1
            await client.speak(BRIEF)
        assert json.loads(h.ended[0]["live_requests"]) == {"standup-1": "delivered"}
        assert h.server._live_calls._calls == []
        assert not list(tmp_path.rglob("standup-1.json"))
        assert await h.schedule() == "delivered"

    run(scenario)


def test_no_live_call_dials_at_once(run):
    async def scenario(h):
        assert await h.schedule() == "no_live_call"

    run(scenario)


def test_a_call_that_is_hanging_up_or_refuses_the_message_is_waited_out(run):
    async def scenario(h):
        async with h.call() as client:
            h.server._live_calls._calls[0].is_ending = lambda: True
            ending = h.schedule()
            await asyncio.sleep(0.2)
            assert not ending.done() and client.injected == []
            h.server._live_calls._calls[0].is_ending = lambda: False
            client.fail = True
            await asyncio.sleep(0.2)
            assert not ending.done()
        assert await ending == "no_live_call"

    run(scenario)


def test_unsigned_requests_are_refused(run):
    async def scenario(h):
        async with h.call() as client:
            task = asyncio.to_thread(
                deliver_into_live_call,
                h.url,
                "wrong-token",
                request_id="x",
                caller=PHONE,
                purpose="p",
                text="t",
            )
            assert await task == "no_live_call"
            assert client.injected == []

    run(scenario)


def test_signature_is_bound_to_body_and_time():
    signature = sign_body(b"body", TOKEN, now=1000)
    assert verify_body(b"body", signature, TOKEN, now=1030)
    assert not verify_body(b"other", signature, TOKEN, now=1030)
    assert not verify_body(b"body", signature, TOKEN, now=1100)
    for bad in (None, "", "v1.x.y", "v1.²." + "0" * 64, signature + "é"):
        assert not verify_body(b"body", bad, TOKEN, now=1000)


def _outcome(statuses, wait_seconds=1000):
    """Run the client against scripted answers; the clock moves only in sleep."""
    now = [0.0]
    answers = iter(statuses)

    def post(*_args):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return deliver_into_live_call(
        "http://unused",
        TOKEN,
        request_id="r",
        caller=PHONE,
        purpose="p",
        text="t",
        wait_seconds=wait_seconds,
        post=post,
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        clock=lambda: now[0],
    )


def test_scheduler_outcomes():
    down = OSError("refused")
    # An old or stopped server must never cost the caller their standup.
    assert _outcome([down]) == "no_live_call"
    cut_off = http.client.IncompleteRead(b"")
    # An answer lost on the way may follow a request the server took: ask again.
    assert _outcome([cut_off, "delivered"]) == "delivered"
    assert _outcome([cut_off, "injected", "delivered"]) == "delivered"
    assert _outcome([cut_off] * 3) == "no_live_call"
    assert _outcome(["injected", cut_off, "delivered"]) == "delivered"
    # A reconnecting stream or a short outage is not the end of the call.
    assert _outcome(["injected", "no_live_call", "delivered"]) == "delivered"
    assert _outcome(["injected", down, down, "delivered"]) == "delivered"
    assert _outcome(["injected"] + [down] * 12) == "no_live_call"
    assert _outcome(["injected"] * 10, wait_seconds=20) == "unconfirmed"
    # Running out of time while the call is ending must not drop the request.
    ended = ["no_live_call"] * 2
    assert _outcome(["injected"] * 4 + ended, wait_seconds=20) == "no_live_call"
    assert _outcome(["injected"] * 4 + [down] * 12, wait_seconds=20) == "no_live_call"
    dropped = ["busy"] * 18 + ended
    assert _outcome(["injected"] * 4 + dropped, wait_seconds=20) == "no_live_call"


def test_a_refused_request_is_dialed_and_logged(caplog):
    def refusal(code):
        return urllib.error.HTTPError("http://unused", code, "refused", None, None)

    assert _outcome([refusal(404)]) == "no_live_call"  # A server without the route.
    assert not caplog.records
    assert _outcome([refusal(403)]) == "no_live_call"
    assert "403" in caplog.text


def test_the_whole_brief_repeated_after_injection_is_a_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    request = LiveRequest("r", PHONE, "daily standup", BRIEF)
    turns = [
        TranscriptTurn(
            role="assistant", text="Release shipped yesterday. Decide pricing."
        ),
        TranscriptTurn(role="assistant", text="Anything else?"),
    ]
    injected = _Injected(request, 1, at=utc_now_iso())
    assert not injected.was_spoken(turns, set())
    turns.append(TranscriptTurn(role="assistant", text=BRIEF))
    assert injected.was_spoken(turns, set())


def test_unrelated_talk_after_injection_is_not_delivery():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    request = LiveRequest("r", PHONE, "daily standup", BRIEF)
    talk = [
        TranscriptTurn(role="user", text=BRIEF),
        TranscriptTurn(role="assistant", text="Friday works, I will look at it."),
    ]
    at = "2026-12-30T09:00:00.000"
    assert not _Injected(request, 0, at=at).was_spoken(talk, set())


def test_a_brief_of_short_words_is_not_delivered_by_any_reply():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    at = "2026-12-30T09:00:00.000"
    injected = _Injected(LiveRequest("r", PHONE, "CI check", "Run CI"), 0, at=at)
    unrelated = [TranscriptTurn(role="assistant", text="Friday works for me.")]
    assert not injected.was_spoken(unrelated, set())
    due = [TranscriptTurn(role="assistant", text="Your CI run is due, so run CI.")]
    assert injected.was_spoken(due, set())


def test_a_word_of_the_purpose_or_another_due_is_not_bringing_it_up():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    at = "2026-12-30T09:00:00.000"
    injected = _Injected(LiveRequest("r", PHONE, "daily standup", BRIEF), 1, at=at)
    earlier = TranscriptTurn(
        role="assistant", text="Release shipped yesterday, we should decide pricing."
    )
    for reply in ("That's due to the cache.", "The daily numbers look fine."):
        later = TranscriptTurn(role="assistant", text=reply, at="2026-12-30T09:00:02")
        assert not injected.was_spoken([earlier, later], set()), reply
    later = TranscriptTurn(
        role="assistant", text="Your daily standup, then.", at="2026-12-30T09:00:02"
    )
    assert injected.was_spoken([earlier, later], set())


def test_a_reply_already_under_way_is_not_a_reaction():
    from gptme_voice.realtime.live_calls import LiveRequest, _Injected

    injected = _Injected(
        LiveRequest("r", PHONE, "daily standup", BRIEF), 1, at="2026-12-30T09:00:00.000"
    )
    covered = TranscriptTurn(role="assistant", text=BRIEF)
    under_way = TranscriptTurn(
        role="assistant", text="So, yes.", at="2026-12-30T08:59:59.000"
    )
    reaction = TranscriptTurn(
        role="assistant", text="It is due; we did that.", at="2026-12-30T09:00:02.000"
    )
    assert not injected.was_spoken([covered, under_way], set())
    assert injected.was_spoken([covered, under_way, reaction], set())

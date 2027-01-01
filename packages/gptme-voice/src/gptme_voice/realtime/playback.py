"""Twilio farewell drain: generation completion is not playback completion."""

import asyncio
import audioop
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from .call_record import utc_now_iso

logger = logging.getLogger(__name__)

# Safety bound for a lost provider response.done or Twilio mark, not a pause
# added to successful calls. Normal hangup proceeds as soon as playback ends.
HANGUP_DRAIN_TIMEOUT_SECONDS = 30.0

# Twilio media is 8 kHz mu-law: one byte per sample.
_TWILIO_BYTES_PER_SECOND = 8000

# Below this 16-bit RMS a chunk is silence (as in ``live_client``).
_QUIET_RMS = 60

# Audio sent is assumed to play in real time from the moment it is queued. Twilio
# buffers it first, so the caller is a little behind that estimate: this much of
# the elapsed time is not counted as heard, so the estimate errs towards unheard.
PLAYOUT_LAG_SECONDS = 1.0


def is_quiet(mulaw: bytes) -> bool:
    return audioop.rms(audioop.ulaw2lin(mulaw, 2), 2) < _QUIET_RMS


class Cut(NamedTuple):
    """The caller spoke over what was being played, from ``since`` to ``at``.

    ``since`` is when the current run of replies began: the clear drops the audio
    of every reply in it that was still queued, not only of the latest one.
    ``heard`` is how many of the run's first replies had already finished playing
    by then: the clear dropped nothing of those.
    ``partial`` is how much of the next reply, the one that was playing, the caller
    had heard (0 to 1, estimated from when its audio was queued and capped by the
    playout lag): the clear dropped the rest of it. 0 when nothing is known.
    """

    since: str
    at: str
    heard: int = 0
    partial: float = 0.0


class TwilioPlayback:
    """Connection-scoped playback barrier and cancellable hangup ownership.

    Twilio echoes marks after playback OR clear. Cancel the hangup before
    sending clear, so cleared audio can never authorize graceful termination.
    """

    def __init__(self, websocket, stream_sid: str) -> None:
        self.websocket = websocket
        self.stream_sid = stream_sid
        self.hangup_task: asyncio.Task[None] | None = None
        # Set by caller speech, cleared when the provider starts its next
        # response. Until then, hangup triggers belong to the interrupted one.
        self.interrupted = False
        self.terminating = False
        self.stopped = False
        # The media stream dropped without Twilio's ``stop``: playback can no
        # longer be confirmed, but the platform call still has to be completed.
        self.disconnected = False
        self.send_lock = asyncio.Lock()
        self._response_done = asyncio.Event()
        self._response_done.set()
        self._revision = 0
        self._mark_number = 0
        self._pending_mark: str | None = None
        self._played = asyncio.Event()
        # When the audio sent so far will have been played, if played in real
        # time. Generation outruns playback, so a reply's text can be complete
        # while the caller has heard only its opening.
        self._playing_until = 0.0
        # The same for the last of it that was not silence: GPT-Live ends a reply
        # only after some quiet audio, and a caller who answers within that has
        # heard the reply.
        self._audible_until = 0.0
        # A matching, revision-stable farewell mark confirms playout directly;
        # unlike inbound media it does not need the estimated buffer lag.
        self._acknowledged_until = 0.0
        self._last_media_at = time.monotonic()
        # When the caller spoke over a reply that was still generating or
        # playing. The transcript holds what was generated, not what was heard.
        self.cuts: list[Cut] = []
        # When the last reply finished generating and when the audio sent so far
        # plays out: the player was idle from the later of the two. A run of
        # replies cannot have begun before that, and may have begun a moment
        # before it is noticed here (the client stamps ``response.created``
        # before it calls ``response_started``).
        self._generated_at = utc_now_iso()
        self._played_out_at = self._generated_at
        self._playing_since: str | None = None
        # When each finished reply of the current run, which sent audio, starts and
        # finishes playing (monotonic), if played in real time. Replies play in the
        # order they were generated.
        self._run_playouts: list[tuple[float, float]] = []
        self._reply_sent_audio = False
        self._reply_playing_from = 0.0

    def response_started(self) -> None:
        # The provider runs one response at a time, so every late event of an
        # interrupted response precedes this one. Do not wait for the caller's
        # transcript here: it is asynchronous and often arrives afterwards.
        self._mark_playing_since()
        self._reply_sent_audio = False
        self.interrupted = False
        self._revision += 1
        self._response_done.clear()

    def response_finished(self) -> None:
        self._response_done.set()
        self._generated_at = utc_now_iso()
        # Not a reply that was cut: audio of it that arrives late plays in the next
        # run, but its turn belongs to the run that was cut.
        if self._reply_sent_audio and not self.interrupted:
            self._run_playouts.append((self._reply_playing_from, self._audible_until))
        self._reply_sent_audio = False

    def _mark_playing_since(self) -> None:
        if not self.is_delivery_pending():
            self._playing_since = max(self._generated_at, self._played_out_at)
            self._run_playouts = []

    def audio_sent(
        self, size: int = 0, *, reply: bool = True, quiet: bool = False
    ) -> None:
        """Count ``size`` bytes of audio queued for playing.

        A tool sound cue is no ``reply``: it has no transcript turn, but what is
        queued after it plays later. ``quiet`` audio is silence.
        """
        self._mark_playing_since()
        self._revision += 1
        now = time.monotonic()
        queued_from = max(now, self._playing_until)
        self._playing_until = queued_from + size / _TWILIO_BYTES_PER_SECOND
        if size and reply and not quiet:
            if not self._reply_sent_audio:
                # Its first sound: the quiet before it is not speech.
                self._reply_playing_from = queued_from
            self._reply_sent_audio = True
            self._audible_until = self._playing_until
        self._played_out_at = (
            datetime.now(timezone.utc) + timedelta(seconds=self._playing_until - now)
        ).isoformat(timespec="milliseconds")

    def acknowledge(self, name: str) -> None:
        if name == self._pending_mark:
            self._played.set()

    def is_playing(self) -> bool:
        """Whether a reply is generating or its audio is still being played."""
        return (
            not self._response_done.is_set() or time.monotonic() < self._playing_until
        )

    def media_received(self) -> None:
        self._last_media_at = time.monotonic()

    def is_delivery_pending(self) -> bool:
        """Wait for live media after estimated speech playout before settling.

        A scheduler poll can outlive a silently dropped link. Elapsed time alone
        must not write a receipt before disconnect detection can record its cut.
        Twilio sends inbound media continuously, including silence. This is a
        liveness check on the estimate, not a playback acknowledgement. A
        successfully drained farewell mark confirms its audio directly.
        """
        return self.is_playing() or (
            max(
                self._last_media_at - PLAYOUT_LAG_SECONDS,
                self._acknowledged_until,
            )
            < self._audible_until
        )

    def cancel_hangup(self) -> None:
        if self.is_playing() or (self._run_playouts and self.is_delivery_pending()):
            now = utc_now_iso()
            at = time.monotonic()
            # A dropped stream may be detected long after audio stopped reaching
            # the caller. An elapsed run without post-playout media is still
            # unconfirmed, but a later drop must not revoke a confirmed run.
            # In a continuous run, earlier replies may already be confirmed
            # while later ones are pending. Keep only that confirmed prefix on
            # disconnect; detection time must not credit the later replies.
            confirmed_until = max(
                (self._last_media_at if self.disconnected else at)
                - PLAYOUT_LAG_SECONDS,
                self._acknowledged_until,
            )
            heard = sum(end <= confirmed_until for _, end in self._run_playouts)
            self.cuts.append(
                Cut(
                    self._playing_since or now,
                    now,
                    heard,
                    0.0 if self.disconnected else self._played_fraction(heard, at),
                )
            )
            # What is generated from here on is a new run: the next cut must not
            # cover this one again, with the replies that played counted as lost.
            self._playing_since = now
        self._run_playouts = []
        # The clear emptied the buffer: nothing is left to play out.
        self._played_out_at = utc_now_iso()
        self._playing_until = 0.0
        self._audible_until = 0.0
        self._acknowledged_until = 0.0
        self.interrupted = True
        if self.hangup_task is not None and not self.terminating:
            self.hangup_task.cancel()
        # A clear echo must not satisfy a later farewell's mark.
        self._pending_mark = None

    def _played_fraction(self, heard: int, at: float) -> float:
        """How much of the reply that was playing at ``at`` the caller had heard.

        Only a reply that finished generating has a known length, and its first
        sound is when it was queued: a reply still generating, or one not yet
        started, counts as unheard. The playout lag is taken off what has elapsed.
        """
        if heard >= len(self._run_playouts):
            return 0.0
        start, end = self._run_playouts[heard]
        if end <= start:
            return 0.0
        return min(1.0, max(0.0, (at - start - PLAYOUT_LAG_SECONDS) / (end - start)))

    async def wait_until_played(self) -> None:
        """Wait for all generated audio, then the exact transport acknowledgement."""
        deadline = asyncio.get_running_loop().time() + HANGUP_DRAIN_TIMEOUT_SECONDS
        try:
            while True:
                remaining = max(0.0, deadline - asyncio.get_running_loop().time())
                try:
                    revision = await asyncio.wait_for(self._drain(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise
                except Exception as exc:
                    # The media stream closed while the mark was being sent or
                    # awaited (``websockets.ConnectionClosed`` and friends).
                    # Playback cannot be confirmed, but a transport error must
                    # not skip the caller's authoritative kill: closing the
                    # WebSocket does not end the call at the platform level.
                    # Cancellation stays a BaseException and still propagates.
                    logger.warning(
                        "Farewell playback unconfirmed: transport error for "
                        "stream %s: %s",
                        self.stream_sid,
                        exc,
                    )
                    return
                # wait_for resumes us after its child task finishes: recheck here
                # too, in case audio arrived during that event-loop handoff.
                if revision == self._revision and self._response_done.is_set():
                    self._acknowledged_until = self._playing_until
                    logger.info(
                        "Farewell playback acknowledged: stream=%s mark=%s",
                        self.stream_sid,
                        self._pending_mark,
                    )
                    return
        except asyncio.TimeoutError:
            logger.warning(
                "Farewell playback unconfirmed: drain timed out for stream %s",
                self.stream_sid,
            )
        finally:
            self._pending_mark = None

    async def _drain(self) -> int:
        await self._response_done.wait()
        # Serialize with media writes, including concurrent tool sound cues.
        async with self.send_lock:
            revision = self._revision
            self._mark_number += 1
            self._pending_mark = f"farewell-{self._mark_number}"
            self._played.clear()
            await self.websocket.send_text(
                json.dumps(
                    {
                        "event": "mark",
                        "streamSid": self.stream_sid,
                        "mark": {"name": self._pending_mark},
                    }
                )
            )
        await self._played.wait()
        return revision

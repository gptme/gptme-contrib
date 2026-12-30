"""Prepare a call's greeting while the phone still rings, here or at the callee.

A pre-warmed session saves the connection time, but generating the greeting
takes another 1.5 s or so. This starts it before the call is answered and holds
the result, so the caller hears it right after pickup.
"""

import asyncio
import contextlib
import inspect
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .call_record import current_transcript_start, transcript_start

logger = logging.getLogger(__name__)

# How long an incoming call may keep ringing while the greeting is prepared.
# Twilio gives up on the webhook after 15 s. When this runs out the call is
# answered anyway and starts the way it did before.
ANSWER_WAIT_SECONDS = 6.0

# How long the session for a call we place is kept. Twilio lets the callee's
# phone ring for 60 s, and reports a call nobody answers, which closes it sooner.
OUTBOUND_TTL_SECONDS = 75.0

# Stop feeding silence to a session nobody picks up (the caller hung up while
# it rang). GPT-Live stands still without input, so this also stops it talking.
_FEED_LIMIT_SECONDS = 10.0
_FRAME_SECONDS = 0.02

_HELD_CALLBACKS = (
    "on_response_start",
    "on_audio",
    "on_ai_transcript",
    "on_response_end",
)


@dataclass
class CallContext:
    """What an authenticated operator's call is about, loaded before pickup."""

    pending_plans: list[dict] = field(default_factory=list)
    callback_brief: str | None = None

    @property
    def private(self) -> bool:
        return bool(self.pending_plans or self.callback_brief)


def _silent_frame(session_config: Any) -> bytes:
    fmt = getattr(session_config, "input_format", "pcm16")
    if fmt == "g711_ulaw":
        return b"\xff" * int(8000 * _FRAME_SECONDS)
    if fmt == "g711_alaw":
        return b"\xd5" * int(8000 * _FRAME_SECONDS)
    return bytes(2 * int(session_config.input_sample_rate * _FRAME_SECONDS))


def _no_handler(_name: str, _arguments: dict) -> dict:
    return {"error": "This tool is not available."}


class PreparedGreeting:
    """Holds what a session says until a call is there to hear it.

    ``ready`` is set once the call can be answered: greeting audio is held, the
    session is up and has nothing to say first, or it failed.
    """

    def __init__(self, client: Any, *, greets: bool, context: CallContext) -> None:
        self.client = client
        self.greets = greets
        self.context = context
        self.ready = asyncio.Event()
        # Set when preparing failed: the session is not fit to answer a call.
        self.failed = False
        self._held: deque[tuple[str, tuple, str]] = deque()
        self._task: asyncio.Task[None] | None = None
        self._released = asyncio.Event()
        self._audio_held = False
        self._said = False
        for name in _HELD_CALLBACKS:
            setattr(client, name, self._recorder(name))
        client.before_function_call = self._wait_for_call
        # The client runs a tool off its receive loop, and keeps track of the
        # call, only if a handler is set. The wait above ends after the call's
        # own handler has replaced this one.
        client.on_function_call = _no_handler

    def _recorder(self, name: str) -> Callable[..., None]:
        # Not a coroutine: recording must not yield, or release() could swap
        # the callbacks while an event is on its way into the queue.
        def record(*args: Any) -> None:
            # The call record dates a turn by when it was said, not replayed.
            self._held.append((name, args, current_transcript_start()))
            if name == "on_audio":
                self._audio_held = True
            elif name == "on_response_end" and self._audio_held:
                self._said = True
            # A reply that ends without audio has nothing more to wait for.
            if name in ("on_audio", "on_response_end"):
                self.ready.set()

        return record

    async def _wait_for_call(self) -> None:
        """Keep a tool call until the call's tool handler is attached."""
        # Answer now: the greeting may depend on this tool's result.
        self.ready.set()
        await self._released.wait()

    @property
    def usable(self) -> bool:
        """Whether the session can still take a call."""
        # The provider may have closed an idle session while the phone rang.
        receiving = getattr(self.client, "_receive_task", None)
        closed = isinstance(receiving, asyncio.Task) and receiving.done()
        return not (self.failed or closed)

    def start(self) -> None:
        """Watch the connected session, and feed it if it needs input to speak."""
        self._task = asyncio.create_task(self._prepare())

    async def _prepare(self) -> None:
        try:
            await self.client.wait_until_ready()
            if not self.greets:
                self.ready.set()
            elif getattr(self.client, "NEEDS_INPUT_TO_SPEAK", False):
                await self._feed_silence()
        except Exception as exc:
            logger.warning("Preparing the greeting failed: %s", exc)
            self.failed = True
            self.ready.set()

    async def _feed_silence(self) -> None:
        frame = _silent_frame(self.client.session_config)
        deadline = time.monotonic() + _FEED_LIMIT_SECONDS
        # Once the greeting is said, more silence only makes the session ask
        # whether anyone is there, and the callee would hear that too.
        while not self._said and time.monotonic() < deadline:
            await self.client.send_audio(frame)
            await asyncio.sleep(_FRAME_SECONDS)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def release(self, callbacks: Mapping[str, Callable | None]) -> None:
        """Play what was held, in order, then connect the call's callbacks."""
        await self.stop()
        # Events that arrive during an await below are queued behind the held
        # ones. Nothing is awaited between the last check and the swap.
        while self._held:
            name, args, at = self._held.popleft()
            callback = callbacks.get(name)
            if callback is None:
                continue
            with transcript_start(at):
                result = callback(*args)
                if inspect.isawaitable(result):
                    await result
        for name in _HELD_CALLBACKS:
            setattr(self.client, name, callbacks.get(name))
        self._released.set()

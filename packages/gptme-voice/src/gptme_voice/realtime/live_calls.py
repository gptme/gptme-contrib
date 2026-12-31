"""Live calls that can receive a scheduled request instead of a second call.

The server registers a call under the party it authenticated, never under a
number claimed by the stream or the Call SID. A request is ``delivered`` only
once the assistant has spoken it; injecting it into the session is not enough,
because the caller may hang up first and then the outbound call is still owed.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Collection, Sequence

from .call_record import utc_now_iso
from .planned_calls import (
    _DELIVERED_SHARE,
    _DELIVERED_SHARE_AFTER_ATTEMPT,
    _PLAN_ID,
    _turns,
    _words,
    _write_once,
    is_planned_call_fulfilled,
)
from .playback import Cut

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveRequest:
    request_id: str
    caller: str
    purpose: str
    text: str
    notes: str = ""

    @classmethod
    def parse(cls, payload: object) -> "LiveRequest":
        if not isinstance(payload, dict):
            raise ValueError("request must be an object")
        values = {
            key: payload.get(key, "")
            for key in ("request_id", "caller", "purpose", "text", "notes")
        }
        if not all(isinstance(value, str) for value in values.values()):
            raise ValueError("fields must be strings")
        if not _PLAN_ID.fullmatch(values["request_id"]):
            raise ValueError("invalid request_id")
        if not all(values[key].strip() for key in ("caller", "purpose", "text")):
            raise ValueError("caller, purpose and text are required")
        return cls(**values)

    def message(self, resumed: bool = False) -> str:
        if resumed:
            # What the earlier leg said may have been cut off before they heard it.
            covered = (
                "This call reconnected after a drop, and they may not have heard what "
                "you said before it: cover all of it again, briefly, in this call."
            )
        else:
            covered = (
                "Do not repeat what you already told them; if all of it was covered, "
                "say so in one sentence."
            )
        text = (
            f"The scheduled call '{self.purpose}' is due now. The caller is already on "
            "this call, so deliver it here instead; their phone will not ring for it. "
            "Do not interrupt the current topic. At the next natural pause, say that "
            f"it is due and cover what this call has not covered yet. {covered}"
            f"\n\nTo cover:\n{self.text}"
        )
        if self.notes:
            text += (
                "\n\nBackground for follow-up questions, not to be read out:\n"
                + self.notes
            )
        return text


def _spoken(transcript: Sequence[object]) -> set[str]:
    return set(_words(" ".join(_turns(transcript, "assistant"))))


def _brings_up(transcript: Sequence[object], purpose: str) -> bool:
    """Whether one reply says the request is due or names its whole purpose.

    One word of the purpose ("daily numbers look fine") or a "due" that means
    something else ("due to the cache") is no evidence that the request was
    brought up.
    """
    about = {word for word in _words(purpose) if len(word) > 3}
    for text in _turns(transcript, "assistant"):
        words = _words(text)
        if "due" in {w for i, w in enumerate(words) if words[i + 1 : i + 2] != ["to"]}:
            return True
        if about and about <= set(words):
            return True
    return False


def _heard_shares(
    transcript: Sequence[object], cuts: Sequence[Cut], ended: str | None
) -> dict[int, float]:
    """The share of each assistant turn the caller did not hear in full.

    Maps the index of a turn to the share of its opening that was heard, for each
    turn that was not heard in full; 0 is none of it. A turn missing from the map
    was heard in full.

    That is a reply started after the phone transport closed (the teardown still
    drains replies the model generates), and every reply started in a run that
    the caller spoke over: the clear drops the audio queued for all of them,
    except the first ``cut.heard`` replies of the run, which had finished
    playing, and the opening of the next, which had played by then
    (``cut.partial``). Turns without a start time are never cut.
    """
    starts = [
        (index, start)
        for index, turn in enumerate(transcript)
        if getattr(turn, "role", None) == "assistant"
        and (start := getattr(turn, "at", None)) is not None
    ]
    shares = {
        index: 0.0 for index, start in starts if ended is not None and start > ended
    }
    for cut in cuts:
        run = sorted(
            (start, index) for index, start in starts if cut.since <= start <= cut.at
        )
        for position, (_, index) in enumerate(run[cut.heard :]):
            share = cut.partial if position == 0 else 0.0
            shares[index] = min(shares.get(index, 1.0), share)
    return shares


def _heard(turn: object, share: float) -> object:
    """``turn`` as far as the caller heard it: its first ``share`` of the words."""
    words = (getattr(turn, "text", "") or "").split()
    return replace(turn, text=" ".join(words[: int(len(words) * share)]))  # type: ignore[type-var]


@dataclass
class _Injected:
    request: LiveRequest
    turns_before: int
    at: str | None = None  # When the session received it; None until then.
    task: asyncio.Task[None] | None = None
    # A hangup was pending once the session had it, so no reply was requested.
    unanswered: bool = False

    def was_spoken(
        self,
        transcript: Sequence[object],
        attempted: Collection[str],
        cuts: Sequence[Cut] = (),
        ended: str | None = None,
    ) -> bool:
        """Whether the assistant conveyed the request after receiving it.

        ``cuts`` are the times the caller spoke over a reply still generating or
        playing; ``ended`` is when the phone transport closed. The transcript
        holds what was generated, so a cut reply may hold the whole brief of
        which the caller heard the opening.
        """
        # A reply already under way when the request arrived is not a reaction to
        # it: turns are stamped with the time their speech started.
        at = self.at
        if at is None:
            return False
        # What the caller heard: not a reply they spoke over, whenever it began,
        # except the opening of the one that was playing when they did.
        shares = _heard_shares(transcript, cuts, ended)
        turns = [
            _heard(turn, shares[index]) if index in shares else turn
            for index, turn in enumerate(transcript)
        ]
        heard = [turn for index, turn in enumerate(turns) if shares.get(index) != 0.0]
        before = [
            turn
            for index, turn in enumerate(turns[: self.turns_before])
            if shares.get(index) != 0.0
        ]
        after = [
            turn
            for index, turn in enumerate(turns)
            if index >= self.turns_before
            and shares.get(index) != 0.0
            and (getattr(transcript[index], "at", None) or at) >= at
        ]
        if not any(turn.strip() for turn in _turns(after, "assistant")):
            return False
        words = set(_words(self.request.text))
        # A brief of only short words ("Run CI") is compared on all of them: any
        # reply is not the evidence.
        prepared = {word for word in words if len(word) > 3} or words
        if not prepared:
            return _brings_up(after, self.request.purpose)
        # Most of it was said on this call, possibly before the request came, and
        # the assistant has since brought it up ("your standup is due"). Any other
        # reply may just finish the current topic.
        # A fulfillment attempt means the agent judged it covered: see
        # ``planned_calls.unasked_skip_question``.
        needed = (
            _DELIVERED_SHARE_AFTER_ATTEMPT
            if self.request.request_id in attempted
            else _DELIVERED_SHARE
        )
        if _brings_up(after, self.request.purpose) and (
            len(prepared & _spoken(heard)) / len(prepared) >= needed
        ):
            return True
        # Or one reply that says most of it, repeated or not.
        if any(
            len(prepared & set(_words(text))) / len(prepared) >= _DELIVERED_SHARE
            for text in _turns(after, "assistant")
        ):
            return True
        # Or a paraphrase that never names it. Only words new to the call count,
        # so ordinary conversation does not add up to a delivery, and a part of
        # the brief is no more a delivery here than above.
        new = prepared & _spoken(after) - _spoken(before)
        return len(new) / len(prepared) >= needed


@dataclass
class LiveCall:
    call_sid: str
    party: str
    transcript: Sequence[object]
    is_ending: Callable[[], bool]
    # Plan IDs the agent tried to fulfill on this call (shared with the server).
    attempted: Collection[str]
    # When the caller spoke over a reply still generating or playing (shared
    # with the playback; empty without Twilio playback).
    cuts: Sequence[Cut] = ()
    # When the phone transport closed (set by the server before teardown drains
    # the session); None while the call is up.
    ended_at: str | None = None
    # True when the session began from the prior leg of a dropped call: its
    # speech is in the model's context but may not have been heard.
    resumed: bool = False
    # True while a reply is generating or its audio is playing: what was said
    # is not yet what was heard.
    is_playing: Callable[[], bool] = lambda: False
    # None until the realtime client is connected. It waits for the session to be
    # configured itself.
    # Called with the message, ``on_send`` (to be called as it is handed over)
    # and ``abandon`` (true once the call is ending). Returns whether a reply was
    # requested.
    inject: Callable[..., Awaitable[bool]] | None = None
    injected: dict[str, _Injected] = field(default_factory=dict)


class LiveCalls:
    def __init__(self, workspace: str | None):
        self._workspace = workspace
        self._calls: list[LiveCall] = []
        # Also kept here: without a workspace, or when the write fails, there is
        # no receipt, and the scheduler may ask only after the call has ended.
        self._delivered: set[str] = set()
        # Parties whose stream dropped and may reconnect, with the time limit.
        self._dropped: dict[str, float] = {}

    def open(self, call: LiveCall) -> None:
        self._dropped.pop(call.party, None)
        self._calls.append(call)

    def close(
        self, call: LiveCall | None, *, reconnect_seconds: float = 0.0
    ) -> dict[str, str]:
        """Forget the call and return each injected request's outcome.

        An unspoken request is forgotten with it, so its scheduler sees no live
        call and dials, or delivers it into the next call. During
        ``reconnect_seconds`` the person still counts as on the phone.
        """
        if call is None or call not in self._calls:
            return {}
        self._calls = [other for other in self._calls if other is not call]
        # The old leg can finish closing after the new one has opened.
        reconnected = any(other.party == call.party for other in self._calls)
        if reconnect_seconds > 0 and not reconnected:
            self._dropped[call.party] = time.monotonic() + reconnect_seconds
        for injected in call.injected.values():
            if injected.task is not None:
                injected.task.cancel()
        return {
            request_id: "delivered" if self._settle(call, injected) else "not delivered"
            for request_id, injected in call.injected.items()
        }

    def _receipt(self, request_id: str) -> Path | None:
        if not self._workspace:
            return None
        folder = Path(self._workspace) / "state" / "voice-calls" / "delivered"
        return folder / f"{request_id}.json"

    def _settle(self, call: LiveCall, injected: _Injected) -> bool:
        """Record the delivery if the request has been spoken.

        This is not a fulfillment receipt: it claims no caller confirmation.
        """
        if not injected.was_spoken(
            call.transcript, call.attempted, call.cuts, call.ended_at
        ):
            return False
        request = injected.request
        self._delivered.add(request.request_id)
        path = self._receipt(request.request_id)
        if path is not None:
            try:
                _write_once(
                    path,
                    {
                        "request_id": request.request_id,
                        "caller": request.caller,
                        "purpose": request.purpose,
                        "call_sid": call.call_sid,
                        "delivered_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except FileExistsError:
                pass
            except OSError:
                logger.exception("Could not record delivery of %s", request.request_id)
        return True

    async def deliver(self, request: LiveRequest) -> str:
        """Return ``delivered``, ``injected``, ``busy`` or ``no_live_call``.

        ``injected`` means handed over or waiting for the current reply to end.
        """
        path = self._receipt(request.request_id)
        if (
            request.request_id in self._delivered
            or path is not None
            and (
                path.is_file()
                or is_planned_call_fulfilled(self._workspace or "", request.request_id)
            )
        ):
            return "delivered"
        calls = [call for call in reversed(self._calls) if call.party == request.caller]
        for call in calls:
            injected = call.injected.get(request.request_id)
            if injected is not None:
                # A caller may still speak over what has been generated.
                if call.is_playing():
                    return "injected"
                if self._settle(call, injected):
                    return "delivered"
                if not injected.unanswered or call.is_ending():
                    return "injected"
                # The caller spoke over the farewell and the call goes on, but
                # nobody asked for a reply to the request: inject it again.
                del call.injected[request.request_id]
        for call in calls:
            if call.inject is None or call.is_ending():
                continue
            # In the background: a reply under way can outlast the HTTP request.
            injected = _Injected(request, len(call.transcript))
            call.injected[request.request_id] = injected
            injected.task = asyncio.create_task(
                self._inject(call, call.inject, injected)
            )
            return "injected"
        # A call is starting or ending: ask again rather than ring over it.
        dropped = time.monotonic() < self._dropped.get(request.caller, 0.0)
        return "busy" if calls or dropped else "no_live_call"

    async def _inject(
        self,
        call: LiveCall,
        inject: Callable[..., Awaitable[bool]],
        injected: _Injected,
    ) -> None:
        request_id = injected.request.request_id

        def on_send() -> None:
            # Not when ``inject`` returns: a reply that starts right after the
            # handover, before its own is requested, can already deliver it.
            injected.at = utc_now_iso()

        try:
            replying = await inject(
                injected.request.message(call.resumed),
                on_send=on_send,
                abandon=call.is_ending,
            )
        except Exception:
            # Forgotten, so the scheduler's next poll tries again.
            logger.exception("Could not inject request %s", request_id)
            call.injected.pop(request_id, None)
            return
        if injected.at is None:
            # Abandoned: the call is ending. A caller who speaks over the
            # farewell keeps the call, and the next poll must inject again.
            call.injected.pop(request_id, None)
            return
        # Kept while the call is ending: the reply that hangs up may have started
        # after the handover and delivered the request.
        injected.unanswered = not replying
        logger.info(
            "Scheduled request %s injected into live call %s", request_id, call.call_sid
        )


def outcomes_metadata(outcomes: dict[str, str]) -> dict[str, str]:
    """Call-record metadata naming the scheduled requests this call received."""
    return {"live_requests": json.dumps(outcomes)} if outcomes else {}

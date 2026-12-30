"""Live calls that can receive a scheduled request instead of a second call.

The server registers a call under the party it authenticated, never under a
number claimed by the stream or the Call SID. A request is ``delivered`` only
once the assistant has spoken it; injecting it into the session is not enough,
because the caller may hang up first and then the outbound call is still owed.
"""

import json
import logging
from dataclasses import dataclass, field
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

    def message(self) -> str:
        text = (
            f"The scheduled call '{self.purpose}' is due now. The caller is already on "
            "this call, so deliver it here instead; their phone will not ring for it. "
            "Do not interrupt the current topic. At the next natural pause, say that "
            "it is due and cover what this call has not covered yet. Do not repeat "
            "what you already told them; if all of it was covered, say so in one "
            f"sentence.\n\nTo cover:\n{self.text}"
        )
        if self.notes:
            text += (
                "\n\nBackground for follow-up questions, not to be read out:\n"
                + self.notes
            )
        return text


def _spoken(transcript: Sequence[object]) -> set[str]:
    return set(_words(" ".join(_turns(transcript, "assistant"))))


@dataclass
class _Injected:
    request: LiveRequest
    turns_before: int
    at: str = field(default_factory=utc_now_iso)

    def was_spoken(
        self, transcript: Sequence[object], attempted: Collection[str]
    ) -> bool:
        """Whether the assistant conveyed the request after receiving it."""
        # A reply already under way when the request arrived is not a reaction to
        # it: turns are stamped with the time their speech started.
        after = [
            turn
            for turn in transcript[self.turns_before :]
            if (getattr(turn, "at", None) or self.at) >= self.at
        ]
        if not any(turn.strip() for turn in _turns(after, "assistant")):
            return False
        prepared = {word for word in _words(self.request.text) if len(word) > 3}
        if not prepared:  # Too short to compare: the reply is the evidence.
            return True
        # Most of it was said on this call, possibly before the request came.
        # A fulfillment attempt means the agent judged it covered: see
        # ``planned_calls.unasked_skip_question``.
        needed = (
            _DELIVERED_SHARE_AFTER_ATTEMPT
            if self.request.request_id in attempted
            else _DELIVERED_SHARE
        )
        if len(prepared & _spoken(transcript)) / len(prepared) >= needed:
            return True
        # Or a paraphrase of what was still missing. Only words new to the call
        # count, so ordinary conversation does not add up to a delivery.
        missing = prepared - _spoken(transcript[: self.turns_before])
        return bool(missing) and (
            len(missing & _spoken(after)) / len(missing)
            >= _DELIVERED_SHARE_AFTER_ATTEMPT
        )


@dataclass
class LiveCall:
    call_sid: str
    party: str
    transcript: Sequence[object]
    is_ending: Callable[[], bool]
    # Plan IDs the agent tried to fulfill on this call (shared with the server).
    attempted: Collection[str]
    # None until the realtime session is ready.
    inject: Callable[[str], Awaitable[None]] | None = None
    injected: dict[str, _Injected] = field(default_factory=dict)


class LiveCalls:
    def __init__(self, workspace: str | None):
        self._workspace = workspace
        self._calls: list[LiveCall] = []
        # Also kept here: without a workspace, or when the write fails, there is
        # no receipt, and the scheduler may ask only after the call has ended.
        self._delivered: set[str] = set()

    def open(self, call: LiveCall) -> None:
        self._calls.append(call)

    def close(self, call: LiveCall | None) -> dict[str, str]:
        """Forget the call and return each injected request's outcome.

        An unspoken request is forgotten with it, so its scheduler sees no live
        call and dials, or delivers it into the next call.
        """
        if call is None or call not in self._calls:
            return {}
        self._calls = [other for other in self._calls if other is not call]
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
        if not injected.was_spoken(call.transcript, call.attempted):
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
        """Return ``delivered``, ``injected``, ``busy`` or ``no_live_call``."""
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
                return "delivered" if self._settle(call, injected) else "injected"
        for call in calls:
            if call.inject is None or call.is_ending():
                continue
            # Recorded before the await, so a concurrent retry cannot inject twice.
            call.injected[request.request_id] = _Injected(request, len(call.transcript))
            try:
                await call.inject(request.message())
            except Exception:
                logger.exception("Could not inject request %s", request.request_id)
                call.injected.pop(request.request_id, None)
                continue
            logger.info(
                "Scheduled request %s injected into live call %s",
                request.request_id,
                call.call_sid,
            )
            return "injected"
        # A call is starting or ending: ask again rather than ring over it.
        return "busy" if calls else "no_live_call"


def outcomes_metadata(outcomes: dict[str, str]) -> dict[str, str]:
    """Call-record metadata naming the scheduled requests this call received."""
    return {"live_requests": json.dumps(outcomes)} if outcomes else {}

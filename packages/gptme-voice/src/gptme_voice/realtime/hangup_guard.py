"""Hold back a model's hangup once when the caller never ended the call.

The model sometimes calls ``hangup`` in the middle of a conversation, for
example right after a failed tool call. Only the caller's words can be checked:
the assistant's own goodbye reaches the transcript after the tool call.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence

logger = logging.getLogger(__name__)

# A goodbye is often followed by a short extra turn ("yeah, thanks").
_RECENT_CALLER_TURNS = 2
# Some providers transcribe the caller after the model already acted on the audio.
_LATE_TRANSCRIPT_SECONDS = 1.5
_POLL_SECONDS = 0.05

# Transcripts keep fillers and stray punctuation: "done with this uh, call".
_NOISE_RE = re.compile(r"(?:[^\w']|\b(?:uh|uhm|um|er|erm|eh|ehm)\b)+", re.IGNORECASE)
_NOT_AN_END_RE = re.compile(
    r"\b(?:\w+n't|not|never)\s+(?:\w+\s+){0,2}?"
    r"(?:hang(?:ing)?\s*up|disconnect|say\s+(?:good)?bye"
    r"|(?:done|finished)\s+(?:here|with\s+(?:the|this|our)\s+call|for\s+(?:now|today))"
    r"|(?:end|ending|conclude|finish|stop)\s+(?:the|this|our)\s+call)\b",
    re.IGNORECASE,
)
_CALLER_ENDS_CALL_RE = re.compile(
    r"\b(?:"
    r"(?:good)?bye|good\s*night|hang(?:ing)?\s*up|disconnect"
    r"|(?:end|ends|ending|conclude|concludes|finish|stop)\s+(?:the|this|our)\s+call"
    r"|(?:done|finished)\s+(?:here|with\s+(?:the|this|our)\s+call|for\s+(?:now|today))"
    r"|that's\s+(?:it|all|everything)|that\s+(?:is|will\s+be)\s+all"
    r"|(?:talk|speak)\s+(?:to\s+you\s+)?(?:later|soon|tomorrow)"
    r"|see\s+you|got(?:ta|\s+to)\s+go|have\s+to\s+go"
    r"|hej\s*då|hejdå|vi\s+hörs|lägg\s+på"
    r")(?!\w)",
    re.IGNORECASE,
)

# The wording was tried on the delegate model: it keeps the call open while the
# caller waits for something and repeats the hangup after an unusual goodbye.
HANGUP_NOT_REQUESTED = {
    "status": "goodbye_not_recognised",
    "message": (
        "Not hung up yet: no goodbye was recognised in the caller's last words. "
        "Decide from those words, not from your own reply. Is the caller waiting "
        "for an answer or for something to be done? Then the call goes on: do "
        "not hang up. Otherwise, if they took leave in any wording or do not "
        "want this call, call hangup again now: it goes through."
    ),
}


def _says_the_call_is_over(text: str) -> bool:
    words = _NOISE_RE.sub(" ", text.replace("’", "'"))
    return bool(_CALLER_ENDS_CALL_RE.search(_NOT_AN_END_RE.sub(" ", words)))


def caller_ended_call(caller_turns: Sequence[str]) -> bool:
    """Whether one of the caller's latest turns says goodbye or asks to end."""
    return any(map(_says_the_call_is_over, caller_turns[-_RECENT_CALLER_TURNS:]))


class UnrequestedHangupGuard:
    """Defer a hangup at most once per caller turn, so a caller is never trapped."""

    def __init__(
        self,
        transcript_provider: Callable[[], Sequence[object]] | None,
        extract_turn: Callable[[object], tuple[str, str] | None],
    ) -> None:
        self._transcript_provider = transcript_provider
        self._extract_turn = extract_turn
        self._deferred_at_turn = 0
        self._allowed_until_turn = 0

    def _caller_turns(self) -> list[str]:
        if self._transcript_provider is None:
            return []
        try:
            turns = map(self._extract_turn, self._transcript_provider() or [])
            return [turn[1] for turn in turns if turn and turn[0] == "user"]
        except Exception:
            logger.exception("Could not read the transcript; not holding the hangup")
            return []

    def allow_next(self) -> None:
        """Let the hangup after the caller's answer through.

        The model was just told to ask something and then hang up. Later in the
        conversation the hangup is checked again.
        """
        self._allowed_until_turn = len(self._caller_turns()) + _RECENT_CALLER_TURNS

    async def should_defer(self) -> bool:
        caller_turns = self._caller_turns()
        allowed = len(caller_turns) <= self._allowed_until_turn
        self._allowed_until_turn = 0
        # No caller words: voicemail, silence or no transcript. Nothing to judge.
        if allowed or not caller_turns or self._deferred_at_turn == len(caller_turns):
            return False
        deadline = asyncio.get_running_loop().time() + _LATE_TRANSCRIPT_SECONDS
        while not caller_ended_call(caller_turns):
            if asyncio.get_running_loop().time() >= deadline:
                self._deferred_at_turn = len(caller_turns)
                return True
            await asyncio.sleep(_POLL_SECONDS)
            caller_turns = self._caller_turns()
        return False

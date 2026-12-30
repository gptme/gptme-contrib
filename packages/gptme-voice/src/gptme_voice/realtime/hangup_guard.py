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
# Holds at one transcript count before a repeat goes through even if speech
# detection fired meanwhile (noise or a voicemail beep never gets a transcript).
_MAX_HOLDS_PER_TURN = 2
# Some providers transcribe the caller after the model already acted on the audio.
_LATE_TRANSCRIPT_SECONDS = 1.5
_POLL_SECONDS = 0.05

# Transcripts keep fillers and stray punctuation: "done with this uh, call".
_FILLER_RE = re.compile(r"\b(?:uh|uhm|um|er|erm|eh|ehm)\b[\s,.…]*", re.IGNORECASE)
# Sentence and clause boundaries stay as a "," token: a negation must not reach
# across them ("I don't mind, I have to go" ends the call).
_BOUNDARY_RE = re.compile(r"[.,;:!?…]+")
_NOISE_RE = re.compile(r"[^\w',]+")
_ENDING_PHRASE = (
    r"(?:hang(?:ing)?\s*up|disconnect|say(?:ing)?\s+(?:good)?bye"
    r"|(?:done|finished)\s+(?:here|with\s+(?:(?:the|this|our)\s+)?call|for\s+(?:now|today))"
    r"|(?:end|ending|conclude|finish|stop)\s+(?:(?:the|this|our)\s+)?call"
    r"|(?:have\s+to|got(?:ta|\s+to))\s+go|(?:say\s+)?good\s*night)"
)
# One negation covers a whole list: "don't hang up or disconnect". It stops at a
# new clause (transcripts often drop the comma): "I don't want to but I have to
# go", "I'm not well so I have to go". "because" stays inside the negation:
# "it's not because I have to go" is no goodbye.
_NOT_AN_END_RE = re.compile(
    r"\b(?:\w+n't|not|never)\s+"
    # A clause may drop its pronoun: "not feeling well so gotta go".
    r"(?:(?!but\b|(?:so|and)\s+(?:i|we|have\s+to\s+go|got(?:ta|\s+to)\s+go)\b)\w+\s+){0,4}?"
    + _ENDING_PHRASE
    + r"(?:(?:\s*,)?\s+(?:(?:or|and|nor)\s+)?"
    + _ENDING_PHRASE
    + r"|(?:\s*,)?\s+(?:or|and|nor)\s+(?:good)?bye)*\b",
    re.IGNORECASE,
)
# A turn that reopens the conversation without saying "don't hang up". "Wait" and
# "a minute" count only as an interjection that opens a clause: "can't wait to see
# you" and "I'll call you back in a minute" are farewells.
_MOMENT = r"(?:a|one)\s+(?:sec|second|moment|minute)"
_TAKES_BACK_RE = re.compile(
    r"(?:^|,)\s*(?:(?:oh|no|sorry|actually|please|okay|ok|well|but|and|just)\s+)*"
    r"(?:wait|hold\s+on|hang\s+on|not\s+yet|" + _MOMENT + r")(?!\w)"
    r"|\b(?:wait|hold\s+on|hang\s+on)\s+(?:just\s+)?" + _MOMENT + r"(?!\w)"
    r"|\b(?:before\s+you\s+go"
    r"|(?:one\s+(?:more|last)|another|a\s+second)\s+(?:\w+\s+)?(?:question|thing))(?!\w)",
    re.IGNORECASE,
)
_CALLER_ENDS_CALL_RE = re.compile(
    r"\b(?:"
    r"(?:good)?bye|good\s*night|hang(?:ing)?\s*up|disconnect"
    r"|(?:end|ends|ending|conclude|concludes|finish|stop)\s+(?:(?:the|this|our)\s+)?call"
    r"|(?:done|finished)\s+(?:here|with\s+(?:(?:the|this|our)\s+)?call|for\s+(?:now|today))"
    r"|that's\s+(?:it|all|everything)|that\s+(?:is|will\s+be)\s+all"
    r"|(?:talk|speak)\s+(?:to\s+you\s+)?(?:later|soon|tomorrow)"
    r"|see\s+you|got(?:ta|\s+to)\s+go|have\s+to\s+go"
    r"|hej\s*då|hejdå|vi\s+hörs|lägg\s+på"
    r")(?!\w)",
    re.IGNORECASE,
)

# The original wording was tried on the delegate model; the retry scope and
# voicemail instructions below are clarified but not yet model-evaluated.
HANGUP_NOT_REQUESTED = {
    "status": "goodbye_not_recognised",
    "message": (
        "Not hung up yet: no goodbye was recognised in the caller's last words. "
        "If this is voicemail and you have finished leaving your voicemail message, "
        "call hangup again now. Otherwise, decide from the caller's words, not "
        "from your own reply. Is the caller waiting for an answer or for something "
        "to be done? Then the call goes on: do not hang up. Otherwise, if they "
        "took leave in any wording or do not want this call, call hangup again now. "
        "With no new caller words the repeat goes through; new caller words "
        "are checked again."
    ),
}


def _normalise(text: str) -> str:
    words = _FILLER_RE.sub(" ", text.replace("’", "'"))
    return _NOISE_RE.sub(" ", _BOUNDARY_RE.sub(" , ", words))


def _says_the_call_is_over(text: str) -> bool:
    return bool(_CALLER_ENDS_CALL_RE.search(_NOT_AN_END_RE.sub(" ", _normalise(text))))


def _withdraws_a_goodbye(text: str) -> bool:
    """The turn takes an earlier goodbye back, with no goodbye of its own.

    Either by telling the model not to end the call, or by reopening the
    conversation ("Wait, I have one more question.").
    """
    if _says_the_call_is_over(text):
        return False
    normalised = _normalise(text)
    return bool(_NOT_AN_END_RE.search(normalised) or _TAKES_BACK_RE.search(normalised))


def caller_ended_call(caller_turns: Sequence[str]) -> bool:
    """Whether one of the caller's latest turns says goodbye or asks to end.

    An earlier goodbye does not count once the latest turn takes it back
    ("Bye." then "Wait, don't hang up." or "Bye." then "Wait, one more question.").
    """
    recent = caller_turns[-_RECENT_CALLER_TURNS:]
    if recent and _withdraws_a_goodbye(recent[-1]):
        return False
    return any(map(_says_the_call_is_over, recent))


class UnrequestedHangupGuard:
    """Defer once per caller turn; repeats with no new caller words pass."""

    def __init__(
        self,
        transcript_provider: Callable[[], Sequence[object]] | None,
        extract_turn: Callable[[object], tuple[str, str] | None],
        caller_speech_generation: Callable[[], int] | None = None,
    ) -> None:
        self._caller_speech_generation = caller_speech_generation
        self._transcript_provider = transcript_provider
        self._extract_turn = extract_turn
        self._deferred_at_turn: tuple[str, ...] = ()
        self._deferred_at_speech_generation: int | None = None
        self._holds_at_turn: tuple[str, ...] = ()
        self._holds = 0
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

    def _count_hold(self, turns: tuple[str, ...]) -> None:
        if self._holds_at_turn != turns:
            self._holds_at_turn, self._holds = turns, 0
        self._holds += 1

    async def should_defer(self) -> bool:
        speech_generation = (
            self._caller_speech_generation() if self._caller_speech_generation else None
        )
        caller_turns = self._caller_turns()
        allowed = len(caller_turns) <= self._allowed_until_turn
        self._allowed_until_turn = 0
        # Silence or no transcript: no caller words to judge. A transcribed
        # voicemail greeting is checked like any other caller turn.
        repeated = (
            self._deferred_at_turn == tuple(caller_turns)
            and self._deferred_at_speech_generation == speech_generation
        )
        exhausted = (
            self._holds_at_turn == tuple(caller_turns)
            and self._holds >= _MAX_HOLDS_PER_TURN
        )
        if allowed or not caller_turns or repeated or exhausted:
            return False
        latest_turns = caller_turns
        deadline = asyncio.get_running_loop().time() + _LATE_TRANSCRIPT_SECONDS
        while True:
            # Speech can interrupt this tool, then a new response can clear the
            # playback interruption flag before our transcript wait finishes.
            # Do not let that old tool register teardown, or arm its retry.
            if (
                self._caller_speech_generation
                and self._caller_speech_generation() != speech_generation
            ):
                self._count_hold(tuple(caller_turns))
                return True
            if not latest_turns:
                # Same as the entry check: no readable caller words to judge.
                return False
            caller_turns = latest_turns
            if caller_ended_call(caller_turns):
                return False
            if asyncio.get_running_loop().time() >= deadline:
                self._deferred_at_turn = tuple(caller_turns)
                self._deferred_at_speech_generation = speech_generation
                self._count_hold(tuple(caller_turns))
                return True
            await asyncio.sleep(_POLL_SECONDS)
            latest_turns = self._caller_turns()

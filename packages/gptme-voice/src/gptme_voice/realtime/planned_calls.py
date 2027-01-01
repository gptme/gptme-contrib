"""Prepared call purposes, offered context and explicit fulfillment receipts.

Registration never marks a plan fulfilled. Only a caller-confirmed tool action
bound to a plan offered during an authenticated call can write the receipt.
"""

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from .missed_call_context import SPOKEN_BRIEF_GUIDANCE

logger = logging.getLogger(__name__)

MAX_PLAN_AGE = timedelta(hours=24)
MAX_CONTEXT_BYTES = 16000
_PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")


def _now(now: datetime | None) -> datetime:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("now must include timezone")
    return value.astimezone(timezone.utc)


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    try:
        return result.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("timestamp is outside the UTC range") from exc


def _path(workspace: str, plan_id: str, *, receipt: bool = False) -> Path:
    if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
        raise ValueError("invalid plan_id")
    folder = "fulfilled" if receipt else "planned"
    return Path(workspace) / "state" / "voice-calls" / folder / f"{plan_id}.json"


def _write_once(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish complete JSON exclusively. Readers never see a half-written plan,
    # and a crashed writer cannot poison the permanent occurrence ID.
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False, encoding="utf-8"
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def register_planned_call(
    workspace: str,
    plan_id: str,
    caller: str,
    scheduled_at: str,
    purpose: str,
    context: dict,
) -> dict:
    """Create an immutable prepared plan; retries return its existing snapshot.

    IDs identify one scheduled purpose, not a recurring timer. A later occurrence
    needs a new ID. The context is copied inline so mutable brief paths cannot
    silently replace the purpose the caller was offered.
    """
    path = _path(workspace, plan_id)
    _timestamp(scheduled_at)
    _timestamp(context.get("generated_at"))
    if not caller.strip() or not purpose.strip():
        raise ValueError("caller and purpose are required")
    if not isinstance(context.get("text"), str) or not context["text"].strip():
        raise ValueError("context text is required")
    if len(json.dumps(context, ensure_ascii=False).encode()) > MAX_CONTEXT_BYTES:
        raise ValueError("context exceeds size limit")
    plan = {
        "plan_id": plan_id,
        "caller": caller,
        "scheduled_at": scheduled_at,
        "purpose": purpose,
        "context": context,
    }
    try:
        _write_once(path, plan)
    except FileExistsError:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            raise ValueError("existing planned call is invalid")
        # Compare the scheduled instant, not its spelling: equivalent timezone
        # offsets are accepted, but even a microsecond difference is rejected.
        try:
            same_instant = _timestamp(existing.get("scheduled_at")) == _timestamp(
                scheduled_at
            )
        except ValueError:
            same_instant = False
        if (
            existing.get("caller") != caller
            or not same_instant
            or existing.get("purpose") != purpose
        ):
            raise ValueError(
                "plan_id already identifies a different scheduled purpose"
            ) from None
        return existing
    return plan


def is_planned_call_fulfilled(workspace: str, plan_id: str) -> bool:
    """Return whether a valid explicit fulfillment receipt exists for this ID."""
    try:
        receipt = json.loads(
            _path(workspace, plan_id, receipt=True).read_text(encoding="utf-8")
        )
        _timestamp(receipt.get("fulfilled_at"))
        return bool(
            receipt.get("plan_id") == plan_id
            and receipt.get("call_sid")
            and receipt.get("caller_confirmation")
            and receipt.get("summary")
        )
    except (OSError, ValueError, AttributeError):
        return False


def load_pending_planned_calls(
    workspace: str | None, caller: str, *, now: datetime | None = None
) -> list[dict]:
    """Load bounded, fresh plans for this caller scheduled in the next 24 hours."""
    if not workspace:
        return []
    current = _now(now)
    plans = []
    for path in sorted((Path(workspace) / "state/voice-calls/planned").glob("*.json")):
        try:
            if path.stat().st_size > MAX_CONTEXT_BYTES + 4096:
                continue
            plan = json.loads(path.read_text(encoding="utf-8"))
            plan_id = plan["plan_id"]
            if path != _path(workspace, plan_id) or plan["caller"] != caller:
                continue
            scheduled = _timestamp(plan["scheduled_at"])
            context = plan["context"]
            generated = _timestamp(context["generated_at"])
            if not (
                timedelta(0) <= scheduled - current <= MAX_PLAN_AGE
                and timedelta(0) <= current - generated <= MAX_PLAN_AGE
                and isinstance(context.get("text"), str)
                and context["text"].strip()
                and isinstance(plan.get("purpose"), str)
                and plan["purpose"].strip()
            ):
                continue
            if not is_planned_call_fulfilled(workspace, plan_id):
                plans.append(plan)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    # A faulty producer must not inflate every voice session without bound.
    return sorted(plans, key=lambda plan: _timestamp(plan["scheduled_at"]))[:3]


def skip_question(plan: dict) -> str:
    """The combined coverage-and-skip question ``fulfill_planned_call`` accepts."""
    return f"Does that cover the {plan['purpose']}, so I can skip the later call?"


def reconfirm_question(plan: dict) -> str:
    """The skip question again, after an answer that could not be accepted."""
    return f"Just to confirm: does that cover the {plan['purpose']}, so I can skip the later call?"


def _turns(transcript: Sequence[object], role: str) -> list[str]:
    return [
        getattr(turn, "text", "") or ""
        for turn in transcript
        if getattr(turn, "role", None) == role
    ]


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _is_combined_question(text: str, purpose: str) -> bool:
    """Whether ``text`` asks for both purpose coverage and skipping the call."""
    text = text.lower()
    words = set(_words(text))
    return (
        "?" in text
        and bool(re.search(r"\b(?:cover|complete|fulfill)(?:s|d)?\b", text))
        and not re.search(r"\b(?:not|never|keep)\b|don.t", text)
        and words.issuperset(_words(purpose))
        and bool(re.search(r"\b(?:later|scheduled|planned) call\b", text))
        and bool(re.search(r"\b(?:skip|cancel|unnecessary|no longer needed)\b", text))
    )


_DELIVERED_SHARE = 0.6
# After a fulfillment attempt, a paraphrased brief is enough. The share still
# has to be well above zero, so a reflexive attempt on an unrelated call does
# not make the question owed.
_DELIVERED_SHARE_AFTER_ATTEMPT = 0.3


def _brief_delivered(
    plan: dict, transcript: Sequence[object], share: float = _DELIVERED_SHARE
) -> bool:
    """Whether the assistant has spoken most of the plan's prepared text.

    An unrelated early call must not end with a question about a brief the
    caller never heard, so this compares what was said with what was prepared.
    """
    prepared = {word for word in _words(plan["context"]["text"]) if len(word) > 3}
    spoken = set(_words(" ".join(_turns(transcript, "assistant"))))
    return bool(prepared) and len(prepared & spoken) / len(prepared) >= share


def _keeps_later_call(answer: str) -> bool:
    """Whether an answer to the skip question asks for the later call anyway.

    A wrong yes ends the questions, so the scheduled call rings: "Yeah, no, that
    covers it" is assent, and a bare "no", "nope" or "nah" counts only as the way
    the answer begins. A wrong no asks once more.
    """
    answer = answer.lower()
    # "Don't call me later" and "no need to keep the call" ask for the opposite.
    answer = re.sub(
        r"\b(?:don.t|do not|not|never|no need|needn.t|no reason)"
        r"(?:\s+(?:have|need|want|you|to|ever|even|bother|please))*"
        r"\s+(?:call me|calling me|keep|still call)\b",
        "",
        answer,
    )
    answer = re.sub(r"\bno (?:need|problem|worries)\b", "", answer)
    return bool(
        re.match(r"\W*(?:no|nope|nah)\b", answer)
        or re.search(
            r"\bcall me (?:later|anyway|back|again|instead|then)\b|"
            r"\bkeep (?:the |that |this |my |your |it )?(?:(?:later|scheduled|planned) )?call\b|"
            r"\bstill (?:call|want (?:the |that |this |a |you to )?(?:(?:later|scheduled|planned) )?call)\b|"
            r"(?:don.t|do not|not) (?:skip|cancel)\b",
            answer,
        )
    )


def unasked_skip_question(
    workspace: str,
    plans: list[dict],
    transcript: Sequence[object],
    attempted: Mapping[str, int] = MappingProxyType({}),
) -> str | None:
    """The skip question still owed before hanging up, or None.

    The hangup rules tell the model to end the call on the caller's goodbye, so
    prompt guidance alone lost the question (2026-12-03): the brief was
    delivered, nobody asked, and the scheduled call rang anyway.

    ``attempted`` maps plan IDs this call already tried to fulfill to the
    transcript length at the last attempt. A rejected
    attempt shows the agent judged the purpose covered, so a paraphrased brief
    counts as delivered at a lower share: on 2026-12-21 a paraphrased standup
    matched 53% of the prepared words, the confirmation was rejected, nobody
    asked again, and the scheduled call rang 25 minutes after the standup.
    """
    for plan in plans:
        # On 2026-12-30 the caller answered "Yeah. But how many ...?". That was
        # rejected, the question counted as asked, and the scheduled call rang.
        # Only a question asked since the rejected answer counts, unless that
        # answer kept the later call: then there is nothing left to ask.
        attempt = attempted.get(plan["plan_id"], 0)
        questions = [
            index
            for index, turn in enumerate(transcript)
            if any(
                _is_combined_question(text, plan["purpose"])
                for text in _turns([turn], "assistant")
            )
        ]
        # The caller can correct an answer in another turn before the assistant
        # responds. Honour a request to keep the call in any of those turns, but
        # stop when the assistant speaks: a "no" to "anything else?" answers that.
        answers = []
        for turn in transcript[questions[-1] + 1 :] if questions else ():
            if getattr(turn, "role", None) == "assistant":
                break
            answers.extend(_turns([turn], "user"))
        asked = bool(questions) and (
            questions[-1] >= attempt
            or any(_keeps_later_call(answer) for answer in answers)
        )
        if (
            _brief_delivered(
                plan,
                transcript,
                _DELIVERED_SHARE_AFTER_ATTEMPT
                if plan["plan_id"] in attempted
                else _DELIVERED_SHARE,
            )
            and not is_planned_call_fulfilled(workspace, plan["plan_id"])
            and not asked
        ):
            return (
                reconfirm_question(plan)
                if plan["plan_id"] in attempted
                else skip_question(plan)
            )
    return None


class DeferOnce:
    """Yield an owed question once, so it can delay a hangup but never trap a caller.

    A different question, such as a reconfirmation after a rejected answer, may
    delay it once more. Two is the limit for a call.

    Only a question actually returned spends it, so a goodbye before the brief
    does not use it up. A failing check yields nothing and the hangup proceeds.
    """

    def __init__(self, check: Callable[[], str | None] | None):
        self._check = check
        self._yielded: set[str] = set()

    def __call__(self) -> str | None:
        if self._check is None or len(self._yielded) >= 2:
            return None
        try:
            question = self._check()
        except Exception:
            logger.exception("Pre-hangup question check failed")
            return None
        if not question or question in self._yielded:
            return None
        self._yielded.add(question)
        return question


# Shared by the outbound standup guidance and the early-inbound planned-call
# guidance. Live call time is for the brief and decisions; feedback and new
# investigations belong after the call. Whether something acts on them then
# depends on the deployment's post-call hook (GPTME_VOICE_POST_CALL_COMMAND).
_LIVE_FEEDBACK_HEAD = (
    "If the caller gives feedback on the call or the brief, or asks for something "
    "to be investigated, fixed or changed, acknowledge it in one sentence, note "
    "that it belongs after the call, "
)
_LIVE_FEEDBACK_TAIL = (
    "Do not investigate it during the call. Use the subagent tool for it only when "
    "a single quick lookup answers a question the caller is waiting on."
)
# No post-call hook: nothing acts on the request after hangup.
LIVE_FEEDBACK_DEFERRAL = (
    _LIVE_FEEDBACK_HEAD
    + "ask the caller to record the request in their usual follow-up channel "
    "afterwards, and move on. Do not promise automatic follow-up. "
    + _LIVE_FEEDBACK_TAIL
)
# Post-call hook configured: the post-call session reads the transcript and owns
# follow-through, so asking the caller to re-file a request or decision is wrong.
LIVE_FEEDBACK_POST_CALL = (
    _LIVE_FEEDBACK_HEAD
    + "say the automatic post-call session will follow up on it, and move on. "
    "That session reads this transcript after hangup and owns follow-through on "
    "requests, commitments and decisions made in the call; the caller reviews "
    "what it did afterwards. Never ask the caller to record, file, re-submit or "
    "decide it again after the call. You may commit to things the post-call "
    "session will do, but do not claim it has already started. " + _LIVE_FEEDBACK_TAIL
)


def live_feedback_guidance(*, post_call_configured: bool) -> str:
    """The live-feedback deferral that matches the deployment's post-call hook."""
    return LIVE_FEEDBACK_POST_CALL if post_call_configured else LIVE_FEEDBACK_DEFERRAL


def planned_call_guidance(
    plans: list[dict],
    *,
    defer_live_feedback: bool = True,
    post_call_configured: bool = False,
) -> str:
    return (
        "PREPARED UPCOMING CALLS:\n"
        "The caller called before these planned calls. Their prepared context is below. "
        "Answer brief-covered questions directly from it, at a high level focused on "
        "outcomes and decisions. Do not recite detailed in-progress PR status. "
        "Offer the relevant brief naturally and follow the caller's lead. "
        + (
            live_feedback_guidance(post_call_configured=post_call_configured) + " "
            if defer_live_feedback
            else ""
        )
        + "These calls remain scheduled unless their purpose is actually completed. "
        "Once you have delivered a plan's brief and the caller is done with it, ask "
        "exactly one combined question, naming the purpose, such as: "
        + " / ".join(f"'{skip_question(plan)}'" for plan in plans)
        + " Ask it when the caller starts wrapping up, BEFORE any farewell and before "
        "calling hangup. This is the one exception to the rule against asking for "
        "confirmation at goodbye. Ask at most once, or once more if "
        "fulfill_planned_call asks you to; if the caller ignores it, says "
        "no, or repeats goodbye, hang up and leave the call scheduled. "
        "Do not ask it if the brief was not delivered. If the caller "
        "explicitly confirms (for example, 'yes, skip it'), "
        "call fulfill_planned_call with their exact words and the covered summary. "
        "An unrelated, partial, or interrupted discussion does not fulfill a plan. "
        "A yes qualifies only after an explicit question confirming both full purpose coverage and skipping the later call. Never report cancellation before the tool succeeds.\n\n"
        + SPOKEN_BRIEF_GUIDANCE
        + "\n\n"
        + json.dumps(plans, ensure_ascii=False)
    )


def fulfillment_tool_schema() -> dict:
    return {
        "type": "function",
        "name": "fulfill_planned_call",
        "description": (
            "Record that an offered planned call's full purpose was covered during this "
            "call and the caller explicitly confirmed coverage and that the later "
            "call is unnecessary. Quote their exact confirmation. A yes qualifies only "
            "after an explicit combined purpose-coverage and skip-call question; "
            "a greeting or partial discussion never qualifies."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "plan_id": {"type": "string"},
                "caller_confirmation": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["plan_id", "caller_confirmation", "summary"],
            "additionalProperties": False,
        },
    }


_ASK_AGAIN = (
    "If they agreed and went on to something else, respond to that first, then ask the "
    "same question once more before the call ends. If they want to keep the later call, "
    "leave it and do not ask again."
)


def fulfill_planned_call(
    workspace: str,
    *,
    offered_plans: list[dict],
    caller: str,
    call_sid: str,
    transcript: Sequence[object],
    plan_id: str,
    caller_confirmation: str,
    summary: str,
    now: datetime | None = None,
) -> dict:
    """Record explicit coverage only for a purpose offered on this call.

    Transcript binding rejects invented confirmation quotes. Purpose assessment
    remains the agent's responsibility; the receipt retains the evidence for audit.
    """
    plan = next((p for p in offered_plans if p.get("plan_id") == plan_id), None)
    if not plan or plan.get("caller") != caller or not call_sid:
        return {
            "error": "This planned call was not offered to this authenticated caller."
        }
    if not all(
        isinstance(value, str) and value.strip()
        for value in (caller_confirmation, summary)
    ):
        return {
            "error": "Exact caller confirmation and a covered-purpose summary are required."
        }
    confirmation = " ".join(caller_confirmation.lower().split())
    purpose_words = re.findall(r"[a-z0-9]+", plan["purpose"].lower())
    # A superseded positive quote cannot override a later retraction.
    latest_user = next(
        (
            index
            for index in range(len(transcript) - 1, -1, -1)
            if getattr(transcript[index], "role", None) == "user"
        ),
        None,
    )
    if (
        latest_user is None
        or " ".join(getattr(transcript[latest_user], "text", "").lower().split())
        != confirmation
    ):
        return {
            "error": f"The exact confirmation must be the latest caller turn. {_ASK_AGAIN}"
        }
    if not any(
        getattr(turn, "role", None) == "assistant" and getattr(turn, "text", "").strip()
        for turn in transcript[:latest_user]
    ):
        return {"error": "The planned purpose must be discussed before confirmation."}
    preceding_turn = transcript[latest_user - 1] if latest_user > 0 else None
    preceding_assistant = (
        getattr(preceding_turn, "text", "").lower()
        if getattr(preceding_turn, "role", None) == "assistant"
        else ""
    )
    # Coverage alone does not authorize suppressing a later call. The quote
    # either says it is unnecessary or answers an explicit combined question.
    explicit_cancellation = bool(
        re.search(
            r"\b(?:no need (?:for )?(?:the )?(?:later|scheduled|planned) call|"
            r"(?:the )?(?:later|scheduled|planned) call is unnecessary)\b",
            confirmation,
        )
    )
    combined_question = _is_combined_question(preceding_assistant, plan["purpose"])
    # Accept only complete affirmative clauses. Unknown trailing speech requires
    # reconfirmation rather than trusting an ever-growing retraction blacklist.
    assent_clause = r"(?:yes|yeah|yep|correct|exactly|that['’]s right)"
    # purpose_words drops punctuation, so rejoin the words with the separators
    # a caller speaks: "check-in" and "weekly team's review" must match their purpose.
    purpose_clause = r"[\s'’-]+".join(re.escape(word) for word in purpose_words)
    coverage_clause = (
        r"(?:that|this) (?:covers|completes|fulfills) "
        rf"(?:it|everything|(?:the )?{purpose_clause})"
    )
    cancellation_clause = (
        r"(?:no need (?:for )?(?:the )?(?:later|scheduled|planned) call|"
        r"(?:the )?(?:later|scheduled|planned) call is unnecessary)"
    )
    # Direct answers to the skip question. They carry no coverage claim of their
    # own, so they count only after the combined question (see ``affirmative``).
    skip_clause = (
        r"(?:(?:please |just |go ahead and |(?:and )?you can )*(?:skip|cancel) "
        r"(?:it|that|(?:the |that )?(?:(?:later|scheduled|planned) )?call)"
        r"(?: please)?|you can|please do|go ahead|sounds good|that['’]s fine)"
    )
    soft_assent = r"(?:sure|absolutely|definitely|indeed|of course)"
    # Speech padding that neither confirms nor retracts. A bare "okay" is often
    # just an acknowledgement, so it is not enough to drop a scheduled call.
    courtesy = r"(?:ok|okay|please|thanks|thank you|bye|goodbye|uh|um)"
    answer = rf"(?:{assent_clause}|{soft_assent}|{skip_clause})"
    clause = rf"(?:{answer}|{coverage_clause}|{cancellation_clause}|{courtesy})"
    if not re.fullmatch(rf"{clause}(?:[.!?, ]+{clause})*[.!, ]*", confirmation):
        return {
            "error": "Only a plain yes confirms full coverage and skipping the later "
            f"call. {_ASK_AGAIN}"
        }
    # Confirmations arrive as ordinary speech, so evaluate sentence by sentence:
    # a caller may split coverage from the skip decision into two sentences
    # ("That covers the standup. No need for the later call.").
    sentences = [
        part for part in re.split(r"(?<=[.!?])\s+", confirmation) if part.strip()
    ]
    # The fullmatch above admits only positive clauses and padding, so one real
    # answer anywhere is a yes; padding alone ("Thanks, bye.") is not.
    affirmative = bool(re.search(rf"\b{answer}(?![a-z])", confirmation))
    # A later clause can retract an initial yes. Apply this veto to every
    # acceptance path, not just explicit coverage.
    negative_or_partial = bool(
        re.search(
            r"\b(?:not|no|never|partly|partially|except|but|only|still|keep|incomplete)\b|don.t|"
            r"\bcall me (?:again |back )?later\b",
            confirmation.replace("no need", ""),
        )
    )
    explicit_coverage = any(
        re.fullmatch(
            r"(?:(?:yes|yeah|yep|correct|exactly|that['’]s right)[.!, ]+)?"
            r"(?:that|this) (?:covers|completes|fulfills) [a-z0-9 ,.’'-]+[.!]?",
            sentence,
        )
        for sentence in sentences
    ) and all(word in re.findall(r"[a-z0-9]+", confirmation) for word in purpose_words)
    if negative_or_partial or not (
        (combined_question and (affirmative or explicit_coverage))
        or (explicit_coverage and explicit_cancellation)
    ):
        return {
            "error": "Caller must also confirm the later planned call is unnecessary."
        }
    receipt = {
        "plan_id": plan_id,
        "caller": caller,
        "call_sid": call_sid,
        "fulfilled_at": _now(now).isoformat(),
        "caller_confirmation": caller_confirmation,
        "summary": summary,
        "purpose": plan["purpose"],
    }
    try:
        _write_once(_path(workspace, plan_id, receipt=True), receipt)
    except FileExistsError:
        if not is_planned_call_fulfilled(workspace, plan_id):
            return {
                "error": "Existing fulfillment receipt is invalid; planned call remains scheduled."
            }
    except OSError as exc:
        return {
            "error": f"Could not record fulfillment; planned call remains scheduled: {exc}"
        }
    return {
        "status": "fulfilled",
        "plan_id": plan_id,
        "message": "This planned call is fulfilled; its scheduler may suppress the redundant call.",
    }

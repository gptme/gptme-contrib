"""Speech gate: the pure pieces (prompt, tag, decision parsing).

The gate itself runs in ``OpenAIRealtimeClient._run_speech_gate``.
"""

import asyncio
import contextlib
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# response.create metadata key that identifies a speech-gate decision response.
SPEECH_GATE_KEY = "gptme_speech_gate"
# Asked out-of-band (text only, not added to the conversation) after each
# committed caller turn when SessionConfig.speech_gate is on. The model hears the
# turn itself, so no client-side phrase matching decides who speaks. Judging the
# latest turn only (not "has the caller asked for quiet earlier?") measured far
# better on xAI at releasing quiet on an invitation (12/14 vs 3/8, 2026-12-17)
# while holding quiet on every thinking-aloud turn.
SPEECH_GATE_INSTRUCTIONS = (
    "Do not speak and call no tools. Answer with exactly one word, SPEAK or "
    "QUIET, about the caller's latest turn only. SPEAK if it is directed at the "
    "assistant: a question to it, its name, asking what it thinks, 'go ahead', "
    "checking it is there, or a goodbye. QUIET if the caller is asking for quiet "
    "or time to think, or is thinking aloud; a statement made after the caller "
    "asked for time to think, without addressing the assistant, is thinking "
    "aloud. Any other statement: SPEAK."
)


def speech_gate_tag(event: dict) -> str | None:
    """The speech-gate tag on a response lifecycle event, if any."""
    response = event.get("response")
    metadata = response.get("metadata") if isinstance(response, dict) else None
    return metadata.get(SPEECH_GATE_KEY) if isinstance(metadata, dict) else None


def speech_gate_decision(response: dict) -> str | None:
    """``"speak"``/``"quiet"`` from a completed gate response; None if unclear."""
    if response.get("status") != "completed":
        return None
    words: list[str] = []
    for item in response.get("output") or []:
        for part in (item.get("content") or []) if isinstance(item, dict) else []:
            if isinstance(part, dict):
                words.append(str(part.get("text") or part.get("transcript") or ""))
    # Whole words only; an answer naming both ("SPEAK (not asking for quiet)")
    # is unclear, and an unclear gate answers the turn.
    found = set(re.findall(r"\b(SPEAK|QUIET)\b", " ".join(words).upper()))
    if found == {"QUIET"}:
        return "quiet"
    if found == {"SPEAK"}:
        return "speak"
    return None


def gate_outcome(response: object) -> str | None:
    """A finished gate response as ``"cancelled"``, ``"speak"``, ``"quiet"`` or None."""
    response = response if isinstance(response, dict) else {}
    if response.get("status") == "cancelled":
        return "cancelled"
    return speech_gate_decision(response)


async def wait_response_done(
    pending_ids: set[str], response_id: str | None, timeout: float
) -> None:
    """Wait (bounded) until a cancelled gate's ``response.done`` clears its id.

    A slow cancel acknowledgement still counts as a response in flight: the
    fail-open reply is rejected until the provider confirms. On timeout the id
    is dropped so the turn is answered anyway.
    """
    if response_id is None:
        return
    deadline = asyncio.get_running_loop().time() + timeout
    while response_id in pending_ids:
        if asyncio.get_running_loop().time() >= deadline:
            logger.warning("Cancelled speech gate never confirmed; answering")
            pending_ids.discard(response_id)
            return
        await asyncio.sleep(0.05)


async def delete_response_items(ws: Any, response: dict, timeout: float) -> None:
    """Delete a gate response's items from the conversation (bounded sends)."""
    for item in response.get("output") or []:
        item_id = item.get("id") if isinstance(item, dict) else None
        if item_id:
            payload = json.dumps(
                {"type": "conversation.item.delete", "item_id": item_id}
            )
            # A stalled send must not stop the caller's receive loop.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ws.send(payload), timeout)

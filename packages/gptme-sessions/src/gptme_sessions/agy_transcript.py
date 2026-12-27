"""Normalize agy trajectories into :class:`NormalizedMessage` lists.

Kept apart from :mod:`gptme_sessions.agy` because :mod:`transcript` imports that
module for identity and model lookups, and this one needs ``NormalizedMessage``.
"""

from __future__ import annotations

import re

from .agy import is_agy_wrapper_meta
from .cc_usage import token_counter
from .source_evidence import attach_usage
from .transcript import NormalizedMessage

# Anchored to the start so a turn that merely mentions the tags is not mistaken
# for a wrapped one; greedy so a request that quotes ``</USER_REQUEST>`` keeps
# its tail (the capture runs to the last closing tag).
_USER_REQUEST = re.compile(r"\A\s*<USER_REQUEST>(.*)</USER_REQUEST>", re.DOTALL)


def unwrap_user_request(content: str) -> str:
    """The user's words from an agy ``<USER_REQUEST>`` turn.

    agy wraps each typed request and appends harness metadata
    (``<ADDITIONAL_METADATA>``, the local time and so on). The wrapper and that
    metadata are dropped so the turn compares with other harnesses' user turns.
    Only a turn that starts with the wrapper is unwrapped; anything else, including
    text that merely quotes the tags, passes through unchanged.
    """
    match = _USER_REQUEST.match(content)
    return match.group(1).strip() if match else content


def normalize_agy(msgs: list[dict]) -> list[NormalizedMessage]:
    """Normalize native agy step events or a runner-wrapper summary.

    Native planner tool calls and ``GENERIC`` results carry no call IDs, so
    ``tool_call_id`` stays ``None`` instead of a guessed pairing. A wrapper
    summary only carries the prompt and final response.
    """
    messages: list[NormalizedMessage] = []
    if msgs and is_agy_wrapper_meta(msgs[0]):
        for record in msgs[1:]:
            ts = record.get("recorded_at") if isinstance(record.get("recorded_at"), str) else None
            if record.get("type") == "user":
                content = record.get("content")
                if isinstance(content, str) and (content := unwrap_user_request(content)):
                    messages.append(NormalizedMessage(role="user", content=content, timestamp=ts))
            elif record.get("type") == "result":
                response = record.get("response")
                if isinstance(response, str) and response:
                    messages.append(
                        NormalizedMessage(role="assistant", content=response, timestamp=ts)
                    )
                error = record.get("error_message")
                if isinstance(error, str) and error:
                    messages.append(
                        NormalizedMessage(role="system", content=error, is_error=True, timestamp=ts)
                    )
        return messages

    for record in msgs:
        rec_type = record.get("type")
        ts = record.get("created_at") if isinstance(record.get("created_at"), str) else None
        content = record.get("content") if isinstance(record.get("content"), str) else ""
        if rec_type == "USER_INPUT":
            if request := unwrap_user_request(str(content)):
                messages.append(NormalizedMessage(role="user", content=request, timestamp=ts))
        elif rec_type == "SYSTEM_MESSAGE":
            if content:
                messages.append(NormalizedMessage(role="system", content=content, timestamp=ts))
        elif rec_type == "PLANNER_RESPONSE":
            first = len(messages)
            thinking = record.get("thinking")
            if isinstance(thinking, str) and thinking:
                messages.append(
                    NormalizedMessage(
                        role="assistant", content=thinking, is_reasoning=True, timestamp=ts
                    )
                )
            if content:
                messages.append(NormalizedMessage(role="assistant", content=content, timestamp=ts))
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    continue
                args = call.get("args")
                messages.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        tool_name=call["name"],
                        tool_input=args if isinstance(args, dict) else None,
                        timestamp=ts,
                    )
                )
            # agy keeps the counters on the step itself; input excludes cached tokens.
            usage = {
                key: count
                for key in ("input_tokens", "output_tokens", "cache_read_tokens")
                if (count := token_counter(record.get(key))) is not None and count >= 0
            }
            if usage and len(messages) == first:
                messages.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        is_reasoning=True,
                        timestamp=ts,
                        usage_only=True,
                    )
                )
            attach_usage(messages[first:], usage or None)
            model = record.get("model")
            if isinstance(model, str) and model:
                for message in messages[first:]:
                    message.model = model
        elif rec_type == "GENERIC":
            error = record.get("error")
            is_error = record.get("status") == "ERROR"
            text = content or (error if isinstance(error, str) else "")
            if text or is_error:
                messages.append(
                    NormalizedMessage(
                        role="tool_result",
                        content=text,
                        tool_result=text,
                        is_error=is_error,
                        timestamp=ts,
                    )
                )
    return messages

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
    summary only carries the prompt and final response; newer wrappers also
    record text deltas and tool steps, paired by their recorded step identity.
    """
    messages: list[NormalizedMessage] = []
    if msgs and is_agy_wrapper_meta(msgs[0]):
        completed: set[tuple[str | None, int]] = set()
        active: dict[tuple[str | None, int], tuple[str | None, dict, NormalizedMessage]] = {}
        text_steps: dict[tuple[str | None, int] | None, NormalizedMessage] = {}
        for record in msgs[1:]:
            ts = record.get("recorded_at") if isinstance(record.get("recorded_at"), str) else None
            if record.get("type") == "user":
                content = record.get("content")
                if isinstance(content, str) and (content := unwrap_user_request(content)):
                    messages.append(NormalizedMessage(role="user", content=content, timestamp=ts))
            elif record.get("type") == "result":
                response = record.get("response")
                # Skip reservations of tool steps that have not completed: they
                # are the only assistant messages without content or a tool name.
                last = next(
                    (
                        m
                        for m in reversed(messages)
                        if m.role != "assistant" or m.content or m.tool_name
                    ),
                    None,
                )
                if (
                    isinstance(response, str)
                    and response
                    and not (
                        last
                        and last.role == "assistant"
                        and not last.tool_name
                        and last.content == response
                    )
                ):
                    messages.append(
                        NormalizedMessage(role="assistant", content=response, timestamp=ts)
                    )
                error = record.get("error_message")
                if isinstance(error, str) and error:
                    messages.append(
                        NormalizedMessage(role="system", content=error, is_error=True, timestamp=ts)
                    )
            elif record.get("type") == "stream_event":
                event = record.get("event")
                update = event.get("step_update") if isinstance(event, dict) else None
                if not isinstance(update, dict):
                    continue
                index = update.get("step_index")
                conversation = update.get("conversation_id")
                key = (
                    (conversation if isinstance(conversation, str) else None, index)
                    if isinstance(index, int) and not isinstance(index, bool)
                    else None
                )
                if update.get("step_type") == "agent_response":
                    delta = update.get("text_delta")
                    if isinstance(delta, str) and delta:
                        if key in text_steps and (
                            key is not None or (messages and messages[-1] is text_steps[key])
                        ):
                            text_steps[key].content += delta
                        else:
                            message = NormalizedMessage(
                                role="assistant", content=delta, timestamp=ts
                            )
                            messages.append(message)
                            text_steps[key] = message
                    if update.get("state") in ("DONE", "ERROR"):
                        text_steps.pop(None, None)
                    continue
                if update.get("step_type") != "tool":
                    continue
                text_steps.pop(None, None)
                state = update.get("state")
                if state == "ACTIVE":
                    if key is not None and key not in active and key not in completed:
                        # Reserve the invocation's position; discard it if no
                        # terminal update ever supplies a completed tool step.
                        pending_call = NormalizedMessage(role="assistant", content="", timestamp=ts)
                        messages.append(pending_call)
                        active[key] = (ts, update, pending_call)
                    continue
                if state not in ("DONE", "ERROR") or (key is not None and key in completed):
                    continue
                started_at, started, call = (
                    active.get(key, (ts, {}, None)) if key is not None else (ts, {}, None)
                )
                before = started.get("tool_info")
                after = update.get("tool_info")
                info = {
                    **(before if isinstance(before, dict) else {}),
                    **(after if isinstance(after, dict) else {}),
                }
                name = update.get("tool_name") or info.get("name") or started.get("tool_name")
                if not isinstance(name, str) or not name:
                    continue
                if key is not None:
                    completed.add(key)
                call_id = f"{key[0] or 'agy'}:{key[1]}" if key is not None else None
                params = info.get("parameters")
                output = info.get("output")
                output = output if isinstance(output, str) else ""
                if call is None:
                    call = NormalizedMessage(role="assistant", content="", timestamp=ts)
                    messages.append(call)
                call.tool_name = name
                call.tool_input = params if isinstance(params, dict) else None
                call.tool_call_id = call_id
                call.timestamp = started_at or ts
                messages.append(
                    NormalizedMessage(
                        role="tool_result",
                        content=output,
                        tool_result=output,
                        tool_call_id=call_id,
                        is_error=state == "ERROR",
                        timestamp=ts,
                    )
                )
        unfinished = {id(call) for key, (_, _, call) in active.items() if key not in completed}
        return [message for message in messages if id(message) not in unfinished]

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

"""Normalize the active branch of a Pi session into :class:`NormalizedMessage` lists.

Kept apart from :mod:`gptme_sessions.pi` for the reason :mod:`agy_transcript` is.
"""

from __future__ import annotations

from typing import Any

from .cc_usage import token_counter
from .pi import pi_content_text
from .source_evidence import annotate_models, attach_usage, known, normalize_usage
from .trajectory import _parse_timestamp
from .transcript import NormalizedMessage, _ts_str
from .transcript_source import thinking_blocks

_PI_USAGE_FIELDS: dict[str, str] = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cacheRead": "cache_read_tokens",
    "cacheWrite": "cache_creation_tokens",
    "reasoning": "reasoning_tokens",
}


def _pi_usage(record: dict) -> dict | None:
    """Per-reply usage in the shared shape, with the cost when Pi recorded one."""
    raw = record.get("usage")
    usage: dict[str, Any] | None = normalize_usage(raw, _PI_USAGE_FIELDS)
    cost = raw.get("cost") if isinstance(raw, dict) else None
    total = cost.get("total") if isinstance(cost, dict) else None
    if usage is not None and isinstance(total, (int, float)) and not isinstance(total, bool):
        usage["cost"] = float(total)
    return usage


def normalize_pi_active(
    entries: list[dict], *, include_reasoning: bool = False
) -> list[NormalizedMessage]:
    normalized: list[NormalizedMessage] = []
    model_starts: list[tuple[int, object]] = []
    for entry in entries:
        entry_type = entry.get("type")
        ts = _ts_str(_parse_timestamp(entry.get("timestamp", "")))

        if entry_type in ("compaction", "branch_summary"):
            summary = entry.get("summary")
            if isinstance(summary, str) and summary:
                normalized.append(NormalizedMessage(role="system", content=summary, timestamp=ts))
                if entry_type == "compaction":
                    normalized[-1].compaction = known(
                        tokens_before=token_counter(entry.get("tokensBefore")), is_summary=True
                    )
                    normalized[-1].usage = _pi_usage(entry)
            continue

        if entry_type == "custom_message":
            content = pi_content_text(entry.get("content"))
            if content:
                normalized.append(NormalizedMessage(role="system", content=content, timestamp=ts))
            continue

        if entry_type != "message":
            continue
        message = entry.get("message") or {}
        if not isinstance(message, dict):
            continue
        role = message.get("role")

        if role == "user":
            content = pi_content_text(message.get("content"))
            if content:
                normalized.append(NormalizedMessage(role="user", content=content, timestamp=ts))

        elif role == "assistant":
            content_blocks = message.get("content")
            if not isinstance(content_blocks, list):
                continue
            first = len(normalized)
            model_starts.append((first, message.get("model")))
            if include_reasoning:
                thought, _ = thinking_blocks(content_blocks)
                if thought:
                    normalized.append(
                        NormalizedMessage(
                            role="assistant", content=thought, timestamp=ts, is_reasoning=True
                        )
                    )
            text = pi_content_text(content_blocks).strip()
            if text:
                normalized.append(NormalizedMessage(role="assistant", content=text, timestamp=ts))
            for block in content_blocks:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                tool_name = block.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    continue
                arguments = block.get("arguments")
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        timestamp=ts,
                        tool_name=tool_name,
                        tool_input=arguments if isinstance(arguments, dict) else {},
                        tool_call_id=block.get("id") or None,
                    )
                )
            usage = _pi_usage(message)
            if usage and len(normalized) == first:
                # A reply that showed nothing still spent tokens: keep them.
                normalized.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        timestamp=ts,
                        is_reasoning=True,
                        usage_only=True,
                    )
                )
            attach_usage(normalized[first:], usage)

        elif role == "toolResult":
            content = pi_content_text(message.get("content"))
            normalized.append(
                NormalizedMessage(
                    role="tool_result",
                    content=content,
                    timestamp=ts,
                    tool_result=content,
                    is_error=message.get("isError") is True,
                    tool_call_id=message.get("toolCallId") or None,
                )
            )

        elif role == "bashExecution":
            command = message.get("command")
            output = message.get("output")
            # The user ran this, not the model: it has no model and no unknown cost.
            model_starts.append((len(normalized), None))
            normalized.append(
                NormalizedMessage(
                    role="assistant",
                    content="",
                    timestamp=ts,
                    tool_name="bash",
                    tool_input={"command": command} if isinstance(command, str) else {},
                    usage_carried=True,
                )
            )
            output_text = output if isinstance(output, str) else ""
            exit_code = message.get("exitCode")
            normalized.append(
                NormalizedMessage(
                    role="tool_result",
                    content=output_text,
                    timestamp=ts,
                    tool_result=output_text,
                    is_error=(isinstance(exit_code, int) and exit_code != 0)
                    or message.get("cancelled") is True,
                )
            )

        elif role == "custom":
            content = pi_content_text(message.get("content"))
            if content:
                normalized.append(NormalizedMessage(role="system", content=content, timestamp=ts))

    annotate_models(normalized, model_starts)
    return normalized

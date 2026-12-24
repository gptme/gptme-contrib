"""Validation and active-branch selection for Pi native sessions."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any

from .cc_usage import _served_model_fields, _served_model_value
from .cc_usage import token_counter as _as_int

PI_SESSION_VERSION = 3
# Bump whenever Pi extraction output or field semantics change. Sync persists
# this separately from the source-file revision so unchanged trajectories are
# reprocessed once after parser/schema improvements.
PI_EXTRACTION_SCHEMA_VERSION = 1

_PI_ENTRY_TYPES = frozenset(
    {
        "message",
        "model_change",
        "thinking_level_change",
        "compaction",
        "branch_summary",
        "custom",
        "custom_message",
        "label",
        "session_info",
    }
)


class PiSessionFormatError(ValueError):
    """Raised when a Pi-looking JSONL file is not a supported native session."""


def reject_nonfinite_json(value: str) -> None:
    """Match JavaScript ``JSON.parse`` by rejecting NaN and infinities."""
    raise ValueError(f"invalid JSON constant {value}")


def parse_finite_json_float(value: str) -> float:
    """Parse a JSON float while rejecting values outside finite float range."""
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"JSON number is not finite: {value}")
    return parsed


_STRICT_JSON_DECODER = json.JSONDecoder(
    parse_constant=reject_nonfinite_json, parse_float=parse_finite_json_float
)


def loads_strict_json(text: str) -> Any:
    """``json.loads(text)`` with NaN, infinities and out-of-range floats rejected.

    Same result and errors as ``json.loads(text, parse_constant=reject_nonfinite_json,
    parse_float=parse_finite_json_float)``, but the decoder is built once: the
    keyword form makes ``json.loads`` allocate a new one for every line.
    """
    if text.startswith("\ufeff"):
        # json.loads rejects a BOM before decoding; JSONDecoder.decode does not.
        raise json.JSONDecodeError("Unexpected UTF-8 BOM (decode using utf-8-sig)", text, 0)
    return _STRICT_JSON_DECODER.decode(text)


def is_pi_session_header(record: object) -> bool:
    """Return whether *record* has the identifying shape of a Pi session header.

    Version is deliberately not part of the predicate. Once a file identifies
    itself as Pi, an unsupported version must fail visibly instead of falling
    through to the gptme parser.
    """
    return (
        isinstance(record, dict)
        and record.get("type") == "session"
        and isinstance(record.get("id"), str)
        and isinstance(record.get("timestamp"), str)
        and isinstance(record.get("cwd"), str)
    )


def validate_pi_records(records: list[dict]) -> list[dict]:
    """Validate and return every record in a Pi v3 tree-JSONL session."""
    if not records or not is_pi_session_header(records[0]):
        raise PiSessionFormatError("not a Pi native session header")

    header = records[0]
    version = header.get("version")
    if version != PI_SESSION_VERSION:
        raise PiSessionFormatError(
            f"unsupported Pi session version {version!r}; expected {PI_SESSION_VERSION}"
        )

    entries = records[1:]
    if not entries:
        return records

    by_id: dict[str, dict] = {}
    roots = 0
    for index, entry in enumerate(entries, start=2):
        if not isinstance(entry, dict):
            raise PiSessionFormatError(f"Pi entry on JSONL line {index} is not an object")
        entry_type = entry.get("type")
        if not isinstance(entry_type, str) or entry_type not in _PI_ENTRY_TYPES:
            raise PiSessionFormatError(
                f"unsupported Pi v3 entry type {entry_type!r} on JSONL line {index}"
            )

        entry_id = entry.get("id")
        parent_id = entry.get("parentId")
        timestamp = entry.get("timestamp")
        if not isinstance(entry_id, str) or not entry_id:
            raise PiSessionFormatError(f"Pi entry on JSONL line {index} has no string id")
        if entry_id in by_id:
            raise PiSessionFormatError(f"duplicate Pi entry id {entry_id!r}")
        if parent_id is not None and not isinstance(parent_id, str):
            raise PiSessionFormatError(f"Pi entry {entry_id!r} has invalid parentId")
        if not isinstance(timestamp, str) or not timestamp:
            raise PiSessionFormatError(f"Pi entry {entry_id!r} has no timestamp")
        if parent_id is None:
            roots += 1
        elif parent_id not in by_id:
            raise PiSessionFormatError(
                f"Pi entry {entry_id!r} references missing or forward parent {parent_id!r}"
            )
        by_id[entry_id] = entry

    if roots != 1:
        raise PiSessionFormatError(f"Pi session tree has {roots} roots; expected exactly one")

    return records


def active_pi_records(records: list[dict]) -> list[dict]:
    """Validate a Pi v3 tree-JSONL session and return its active branch.

    Pi appends all branches to one file. The last tree entry is the current
    leaf, so following ``parentId`` pointers back to the root selects exactly
    the branch visible to the agent. Signal and cost accounting should use
    :func:`validate_pi_records` instead because abandoned branches still ran;
    transcripts use this active-path view.

    The returned list includes the session header followed by active entries in
    chronological tree order. Unsupported versions, print/event streams,
    unknown entry types, duplicate IDs, and broken parent links fail closed.
    """
    records = validate_pi_records(records)
    header = records[0]
    entries = records[1:]
    if not entries:
        return [header]

    by_id = {entry["id"]: entry for entry in entries}

    branch_reversed: list[dict] = []
    current = entries[-1]
    seen: set[str] = set()
    while True:
        entry_id = current["id"]
        if entry_id in seen:
            raise PiSessionFormatError(f"cycle in Pi session tree at entry {entry_id!r}")
        seen.add(entry_id)
        branch_reversed.append(current)
        parent_id = current["parentId"]
        if parent_id is None:
            break
        current = by_id[parent_id]

    return [header, *reversed(branch_reversed)]


def pi_content_text(content: object) -> str:
    """Return visible text from a Pi message content value.

    Thinking and image blocks are intentionally excluded, matching the other
    normalized transcript adapters.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    )


def pi_usage_sources(records: Iterable[dict]) -> Iterable[dict]:
    """Yield non-duplicated Pi usage objects from active records.

    ``retainedTail`` messages inside compactions are snapshots of messages
    already present earlier in the file and are therefore never traversed.
    """
    for entry in records:
        if entry.get("type") == "message":
            message = entry.get("message") or {}
            usage = message.get("usage") if isinstance(message, dict) else None
        elif entry.get("type") in ("compaction", "branch_summary"):
            usage = entry.get("usage")
        else:
            usage = None
        if isinstance(usage, dict):
            yield usage


_PI_STOP_REASONS = {"stop", "length", "toolUse", "error", "aborted"}


def _pi_message_usage(message: object) -> dict | None:
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    return usage if isinstance(usage, dict) else None


def _pi_cost_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def extract_usage_pi(msgs: list[dict]) -> dict:
    """Normalize Pi provider/model/token/cache/cost/stop metadata.

    Usage is summed once across assistant, tool, compaction, and branch-summary
    records in the full retained tree because abandoned branches were billed.
    ``retainedTail`` snapshots are not traversed, preventing compaction from
    duplicating earlier message usage. Provider/model/stop metadata follows the
    active branch.
    """
    records = validate_pi_records(msgs)
    active_records = active_pi_records(msgs)
    provider: str | None = None
    model: str | None = None
    served_models: list[str] = []
    stop_reason: str | None = None
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    reasoning_tokens = 0
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    cost_breakdown = {
        "input": 0.0,
        "output": 0.0,
        "cache_read": 0.0,
        "cache_creation": 0.0,
        "total": 0.0,
    }
    cost_found = False

    for entry in active_records:
        entry_type = entry.get("type")
        if entry_type == "model_change":
            raw_provider = entry.get("provider")
            raw_model = entry.get("modelId")
            if isinstance(raw_provider, str) and raw_provider:
                provider = raw_provider
            if isinstance(raw_model, str) and raw_model:
                model = raw_model
            continue
        if entry_type != "message":
            continue
        message = entry.get("message") or {}
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        raw_provider = message.get("provider")
        raw_model = message.get("model")
        if isinstance(raw_provider, str) and raw_provider:
            provider = raw_provider
        if isinstance(raw_model, str) and raw_model:
            model = raw_model
        # Pi stamps ``responseModel`` only when the response's model differs
        # from the requested id, and only on Chat Completions providers; its
        # absence is "not reported", not "verified equal".
        _sm = _served_model_value(message.get("responseModel"))
        if _sm is not None:
            served_models.append(_sm)
        reason = message.get("stopReason")
        if reason is not None:
            if reason not in _PI_STOP_REASONS:
                raise ValueError(f"unsupported persisted Pi stop reason {reason!r}")
            stop_reason = reason
    for entry in records:
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = _pi_message_usage(message)
        if not usage:
            continue
        context_tokens = (
            (_as_int(usage.get("input")) or 0)
            + (_as_int(usage.get("cacheRead")) or 0)
            + (_as_int(usage.get("cacheWrite")) or 0)
        )
        if sys_prompt_tokens is None:
            sys_prompt_tokens = context_tokens
        context_peak_tokens = (
            context_tokens
            if context_peak_tokens is None
            else max(context_peak_tokens, context_tokens)
        )

    usage_found = False
    for usage in pi_usage_sources(records):
        usage_found = True
        turn_input = _as_int(usage.get("input")) or 0
        turn_output = _as_int(usage.get("output")) or 0
        turn_cache_read = _as_int(usage.get("cacheRead")) or 0
        turn_cache_write = _as_int(usage.get("cacheWrite")) or 0
        turn_reasoning = _as_int(usage.get("reasoning")) or 0
        computed_total = turn_input + turn_output + turn_cache_read + turn_cache_write
        reported_total = _as_int(usage.get("totalTokens"))
        if reported_total is not None and reported_total != computed_total:
            raise ValueError(
                "Pi usage totalTokens does not equal input+output+cacheRead+cacheWrite: "
                f"{reported_total} != {computed_total}"
            )
        input_tokens += turn_input
        output_tokens += turn_output
        cache_read_tokens += turn_cache_read
        cache_creation_tokens += turn_cache_write
        reasoning_tokens += turn_reasoning

        cost = usage.get("cost") or {}
        if isinstance(cost, dict):
            turn_cost = {
                "input": _pi_cost_number(cost.get("input")),
                "output": _pi_cost_number(cost.get("output")),
                "cache_read": _pi_cost_number(cost.get("cacheRead")),
                "cache_creation": _pi_cost_number(cost.get("cacheWrite")),
            }
            for key, value in turn_cost.items():
                if value is not None:
                    cost_breakdown[key] += value
            reported_cost = _pi_cost_number(cost.get("total"))
            if reported_cost is not None:
                cost_breakdown["total"] += reported_cost
                cost_found = True
            elif any(value is not None for value in turn_cost.values()):
                cost_breakdown["total"] += sum(
                    value for value in turn_cost.values() if value is not None
                )
                cost_found = True

    if not usage_found and provider is None and model is None and stop_reason is None:
        return {}
    result: dict[str, object] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens,
    }
    if cost_found:
        result["cost"] = cost_breakdown["total"]
        result["cost_breakdown"] = cost_breakdown
    if provider is not None:
        result["provider"] = provider
    if model is not None:
        result["model"] = model
    if stop_reason is not None:
        result["stop_reason"] = stop_reason
    result.update(_served_model_fields(served_models))
    if reasoning_tokens:
        result["reasoning_tokens"] = reasoning_tokens
    if sys_prompt_tokens is not None:
        result["sys_prompt_tokens"] = sys_prompt_tokens
    if context_peak_tokens is not None:
        result["context_peak_tokens"] = context_peak_tokens
    return result

"""Antigravity CLI (``agy``) transcript support.

Two on-disk shapes exist:

* **Native** logs written by agy itself under
  ``~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl``.
  Each line is one step (``USER_INPUT``, ``PLANNER_RESPONSE``, ``GENERIC``,
  ``SYSTEM_MESSAGE``) keyed by ``step_index``. Long fields are cut in the
  compact log and listed in ``truncated_fields``; the untruncated event sits on
  the same ``step_index`` in ``transcript_full.jsonl`` beside it.
* **Wrapper** summaries written by a headless runner: a ``session_meta`` row with
  ``harness: "agy"``, then ``user`` and ``result`` rows. They carry the prompt
  and final response only, never the tool steps.

Native planner tool calls carry ``{name, args}`` and no call ID, and ``GENERIC``
results carry no reference back to a call. This module does not invent links
between the two.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

AGY_HARNESS = "agy"
AGY_FULL_COMPANION = "transcript_full.jsonl"
# Tool names whose ``Path`` argument is a file the agent wrote.
AGY_WRITE_TOOLS = frozenset({"write_file", "edit_file"})


def is_agy_native_record(record: object) -> bool:
    """Return whether *record* has the shape of a native agy step event."""
    if not isinstance(record, dict):
        return False
    step_index = record.get("step_index")
    return (
        isinstance(step_index, int)
        and not isinstance(step_index, bool)
        and isinstance(record.get("type"), str)
        and isinstance(record.get("source"), str)
        and isinstance(record.get("created_at"), str)
    )


def is_agy_wrapper_meta(record: object) -> bool:
    """Return whether *record* is a runner-wrapper ``session_meta`` for agy."""
    return (
        isinstance(record, dict)
        and record.get("type") == "session_meta"
        and record.get("harness") == AGY_HARNESS
    )


def is_agy_records(msgs: list[dict]) -> bool:
    """Return whether *msgs* is an agy trajectory (native or wrapper)."""
    return bool(msgs) and (is_agy_wrapper_meta(msgs[0]) or is_agy_native_record(msgs[0]))


def is_agy_native(msgs: list[dict]) -> bool:
    return bool(msgs) and is_agy_native_record(msgs[0])


def _read_jsonl_tolerant(path: Path) -> list[dict]:
    """Read JSON objects from *path*, skipping blank/malformed (e.g. partial) lines."""
    records: list[dict] = []
    try:
        # Decode each line independently: a writer can leave a partial UTF-8
        # code point at EOF without invalidating earlier complete records.
        with open(path, "rb") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except (OSError, UnicodeDecodeError):
        return []
    return records


def full_companion_path(path: Path) -> Path | None:
    """Return the full-log companion for a native compact log, if one is named."""
    if path.name == AGY_FULL_COMPANION:
        return None
    return path.with_name(AGY_FULL_COMPANION)


def native_full_companion(path: Path) -> Path | None:
    """Return the full companion when *path* is a native compact log, else ``None``.

    Index freshness must include this file: agy can rewrite the full event
    without touching the compact line that points at it.
    """
    companion = full_companion_path(path)
    if companion is None:
        return None
    if (
        path.name == "transcript.jsonl"
        and path.parent.name == "logs"
        and path.parent.parent.name == ".system_generated"
    ):
        return companion
    # Explicit archive paths can have any basename. Match the parser's first
    # JSON object, not the original directory layout, when a companion exists.
    if companion.is_file():
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(record, dict):
                        return companion if is_agy_native_record(record) else None
        except (OSError, UnicodeDecodeError):
            pass
    return None


def _event_key(record: dict) -> tuple[object, object, object]:
    return (record.get("step_index"), record.get("type"), record.get("created_at"))


def restore_truncated_fields(msgs: list[dict], path: Path) -> list[dict]:
    """Restore fields the compact log marked as truncated from the full companion.

    Only fields named in ``truncated_fields`` are replaced, and only from the
    full event with the same ``step_index``, ``type`` and ``created_at``. A
    missing or partially written companion leaves the compact event as is.
    """
    if not any(isinstance(r.get("truncated_fields"), list) for r in msgs):
        return msgs
    companion = full_companion_path(path)
    if companion is None or not companion.is_file():
        return msgs
    full_by_key: dict[tuple[object, object, object], dict] = {}
    for record in _read_jsonl_tolerant(companion):
        if is_agy_native_record(record):
            full_by_key.setdefault(_event_key(record), record)
    restored: list[dict] = []
    for record in msgs:
        fields = record.get("truncated_fields")
        full = full_by_key.get(_event_key(record))
        if not isinstance(fields, list) or full is None:
            restored.append(record)
            continue
        merged = dict(record)
        remaining = []
        for name in fields:
            if isinstance(name, str) and name in full:
                merged[name] = full[name]
            else:
                remaining.append(name)
        if remaining:
            merged["truncated_fields"] = remaining
        else:
            merged.pop("truncated_fields", None)
        restored.append(merged)
    return restored


def agy_session_id(msgs: list[dict], path: Path) -> str:
    """Return the full agy conversation UUID for *path*.

    Native logs live at ``brain/<uuid>/.system_generated/logs/transcript.jsonl``,
    so the file stem (``transcript``) is never the identity.
    """
    if msgs and is_agy_wrapper_meta(msgs[0]):
        for key in ("session_id", "conversation_id"):
            value = msgs[0].get(key)
            if isinstance(value, str) and value:
                return value
        return path.stem
    if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
        return path.parent.parent.parent.name
    return path.stem


def agy_model(msgs: list[dict]) -> str | None:
    """Return the last model recorded by the trajectory."""
    if msgs and is_agy_wrapper_meta(msgs[0]):
        model = msgs[0].get("model")
        return str(model) if model else None
    for record in reversed(msgs):
        model = record.get("model")
        if record.get("type") == "PLANNER_RESPONSE" and isinstance(model, str) and model:
            return model
    return None


def _as_count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def extract_usage_agy(msgs: list[dict]) -> dict[str, Any]:
    """Extract token usage from an agy trajectory.

    Native logs report usage per planner step; ``input_tokens`` excludes the
    cached prefix (``cache_read_tokens``), so per-step context is their sum.
    Wrapper logs only carry the runner's terminal totals, which are used as-is
    and never added to step usage. No price is recorded by agy, so ``cost`` is
    left unknown rather than reported as zero.
    """
    result: dict[str, Any] = {}
    model = agy_model(msgs)
    if model:
        result["model"] = model
    if msgs and is_agy_wrapper_meta(msgs[0]):
        for record in reversed(msgs):
            if record.get("type") != "result":
                continue
            usage = record.get("usage")
            if isinstance(usage, dict):
                for field in ("input_tokens", "output_tokens", "cache_read_tokens"):
                    value = _as_count(usage.get(field))
                    if value is not None:
                        result[field] = value
                total = _as_count(usage.get("total_tokens"))
                if total is not None:
                    result["total_tokens"] = total
                elif all(
                    field in result
                    for field in ("input_tokens", "output_tokens", "cache_read_tokens")
                ):
                    result["total_tokens"] = sum(
                        result[field]
                        for field in ("input_tokens", "output_tokens", "cache_read_tokens")
                    )
            break
        return result

    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
    observed: set[str] = set()
    for record in msgs:
        if record.get("type") != "PLANNER_RESPONSE":
            continue
        context = 0
        for field in totals:
            value = _as_count(record.get(field))
            if value is None:
                continue
            observed.add(field)
            totals[field] += value
            if field != "output_tokens":
                context += value
        if context > 0:
            result.setdefault("sys_prompt_tokens", context)
            result["context_peak_tokens"] = max(result.get("context_peak_tokens", 0), context)
    result.update({field: value for field, value in totals.items() if field in observed})
    if observed:
        result["total_tokens"] = sum(totals.values())
    return result


def extract_signals_agy(msgs: list[dict]) -> dict[str, Any]:
    """Extract productivity signals from an agy trajectory.

    Counts tool calls and file writes from planner ``tool_calls`` and errors
    from ``GENERIC`` results with ``status == "ERROR"``. Git commits are not
    inferred: results are not linked to the command that produced them.
    """
    from .signals import _parse_timestamp

    timestamp_key = "recorded_at" if msgs and is_agy_wrapper_meta(msgs[0]) else "created_at"
    timestamps = [
        ts
        for record in msgs
        if isinstance(value := record.get(timestamp_key), str)
        and (ts := _parse_timestamp(value)) is not None
    ]
    duration_s = (
        int((max(timestamps) - min(timestamps)).total_seconds()) if len(timestamps) >= 2 else None
    )
    tool_calls: dict[str, int] = {}
    file_writes: list[str] = []
    journal_paths: list[str] = []
    steps = 0
    error_count = 0
    for record in msgs:
        rec_type = record.get("type")
        if rec_type == "PLANNER_RESPONSE":
            calls = record.get("tool_calls")
            if not isinstance(calls, list) or not calls:
                continue
            steps += 1
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name = call.get("name")
                if not isinstance(name, str) or not name:
                    continue
                tool_calls[name] = tool_calls.get(name, 0) + 1
                args = call.get("args")
                if name in AGY_WRITE_TOOLS and isinstance(args, dict):
                    target = args.get("Path")
                    if isinstance(target, str) and target:
                        (journal_paths if "/journal/" in target else file_writes).append(target)
        elif rec_type == "GENERIC" and record.get("status") == "ERROR":
            error_count += 1
        elif rec_type == "result" and record.get("status") not in (None, "success", "DONE"):
            error_count += 1
    file_writes = list(dict.fromkeys(file_writes))
    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": [],
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": 0,
        "deliverables": list(file_writes),
        "summarizer_fired": False,
    }

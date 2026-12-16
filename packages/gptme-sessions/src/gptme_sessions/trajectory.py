"""Trajectory file parsing and format detection (transcript layer).

Read-only: these helpers parse a harness's JSONL session file into records
and name its format. They must not import from the records ledger or the
analytics modules (``signals``, ``judge``, ``store``); see
``tests/test_transcript_layer_imports.py``.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .agy import is_agy_native, is_agy_records, restore_truncated_fields
from .pi import (
    PiSessionFormatError,
    is_pi_session_header,
    parse_finite_json_float,
    reject_nonfinite_json,
    validate_pi_records,
)


def _codex_output_text(raw_output: object) -> str:
    """Normalize Codex string or content-block-list tool output to text."""
    if isinstance(raw_output, str):
        return raw_output
    if isinstance(raw_output, list):
        return "\n".join(
            str(block.get("text", "")) for block in raw_output if isinstance(block, dict)
        )
    return ""


def parse_trajectory(jsonl_path: Path) -> list[dict]:
    """Parse a JSONL trajectory file into a list of records."""
    msgs: list[dict] = []
    pi_session = False
    with open(jsonl_path, "rb") as f:
        for line_number, raw_line in enumerate(f, start=1):
            try:
                line = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                # Native agy is a live append stream, including non-ASCII
                # tool output. Keep complete events before a partial UTF-8 tail.
                if is_agy_native(msgs):
                    continue
                raise
            if not line:
                continue
            try:
                record = json.loads(
                    line,
                    parse_constant=reject_nonfinite_json,
                    parse_float=parse_finite_json_float,
                )
            except json.JSONDecodeError as exc:
                if pi_session:
                    raise PiSessionFormatError(
                        f"invalid JSON in Pi session on line {line_number}: {exc.msg}"
                    ) from exc
                continue
            except (ValueError, RecursionError) as exc:
                if pi_session:
                    raise PiSessionFormatError(
                        f"invalid JSON in Pi session on line {line_number}: {exc}"
                    ) from exc
                continue
            if not isinstance(record, dict):
                # A bare array/string/number line is not a trajectory record;
                # downstream format detection calls .get() on every record.
                if pi_session:
                    raise PiSessionFormatError(
                        f"non-object record in Pi session on line {line_number}"
                    )
                continue
            msgs.append(record)
            if len(msgs) == 1 and is_pi_session_header(record):
                pi_session = True
    if is_agy_native(msgs):
        msgs = restore_truncated_fields(msgs, jsonl_path)
    return msgs


def _detect_format(msgs: list[dict]) -> str:
    """Detect trajectory format from parsed JSONL records.

    Returns one of: 'gptme', 'claude_code', 'codex', 'copilot', 'grok', 'pi',
    'agy'.

    Detection heuristics (checked in order):
    - **Codex**: first record has type='session_meta' with originator='codex_exec'
    - **Copilot**: first record has type='session.start' with producer='copilot-agent'
    - **Grok Build**: first record has type='available_commands' (capability broadcast)
    - **Pi**: first record is a native session header and all following records
      validate as the supported v3 tree schema
    - **gptme**: any record has a top-level 'role' field
    - **Claude Code**: any record has type in (user, assistant, result)

    Scans all records (not just the first few) to handle CC trajectories that
    begin with non-standard record types like 'queue-operation' or 'system_prompt'.
    """
    if msgs:
        first = msgs[0]
        # Pi: recognize the family before checking the exact version, then
        # validate the native tree immediately. Unsupported versions and Pi's
        # similarly headed print stream must fail here rather than falling
        # through to the gptme parser and manufacturing false NOOPs.
        if is_pi_session_header(first):
            validate_pi_records(msgs)
            return "pi"
        # agy: native step events, or a runner wrapper whose session_meta names
        # the harness. Checked before the generic heuristics: the wrapper's
        # user/result rows would otherwise read as Claude Code.
        if is_agy_records(msgs):
            return "agy"
        # Codex: first line is always session_meta
        if first.get("type") == "session_meta":
            payload = first.get("payload") or {}
            # "codex_exec" / "codex_interactive" = older CLI shapes;
            # "codex-tui" = interactive TUI (gpt-5.5 era);
            # "codex_cli_rs" = Rust-rewrite CLI.
            # All share the same JSONL schema and extractor.
            if payload.get("originator") in (
                "codex_exec",
                "codex_interactive",
                "codex-tui",
                "codex_cli_rs",
            ):
                return "codex"
        # Copilot: first line is always session.start
        if first.get("type") == "session.start":
            data = first.get("data") or {}
            if data.get("producer") == "copilot-agent":
                return "copilot"
        # Grok Build: first line is always available_commands capability broadcast
        if first.get("type") == "available_commands":
            return "grok"

    for msg in msgs:
        if "role" in msg:
            return "gptme"
        if msg.get("type") in ("user", "assistant", "result"):
            return "claude_code"
    return "gptme"  # default


def detect_format(msgs: list[dict]) -> str:
    """Public alias for trajectory format detection.

    Exposes format detection as stable API while preserving _detect_format for
    internal callers and backward compatibility.
    """
    return _detect_format(msgs)


def _parse_timestamp(ts_str: str) -> datetime | None:
    """Parse an ISO 8601 timestamp string, returning None on failure."""
    if not ts_str:
        return None
    try:
        from datetime import timezone as _tz

        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=_tz.utc)
        return ts
    except ValueError:
        return None

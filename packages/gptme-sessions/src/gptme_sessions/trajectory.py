"""Trajectory file parsing and format detection (transcript layer).

Read-only: these helpers parse a harness's JSONL session file into records
and name its format. They must not import from the records ledger or the
analytics modules (``signals``, ``judge``, ``store``); see
``tests/test_transcript_layer_imports.py``.
"""

from __future__ import annotations

import json
import logging
import re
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

logger = logging.getLogger(__name__)


def _codex_output_text(raw_output: object) -> str:
    """Normalize Codex string or content-block-list tool output to text."""
    if isinstance(raw_output, str):
        return raw_output
    if isinstance(raw_output, list):
        return "\n".join(
            str(block.get("text", "")) for block in raw_output if isinstance(block, dict)
        )
    return ""


# The JS ``exec``/``wait`` wrapper identifies itself with ``Script completed``.
# Legacy ``exec_command`` output has no such marker, so its status is trusted only
# when the caller is known to be that tool. This keeps arbitrary JS-tool output
# beginning with ``Process exited with code N`` from impersonating metadata.
_CODEX_SCRIPT_WRAPPER_HEADER_RE = re.compile(
    r"^Script completed\nWall time [^\n]+" r"(?:\nProcess exited with code \d+)?\nOutput:"
)
_CODEX_EXEC_COMMAND_HEADER_RE = re.compile(r"^Process exited with code \d+(?:\nOutput:)?")


def _codex_output_metadata(
    output: str, *, allow_legacy_exec_command: bool = False
) -> tuple[str, int | None]:
    """Decode nested command output and exit code from a Codex wrapper."""
    header_match = _CODEX_SCRIPT_WRAPPER_HEADER_RE.match(output)
    if header_match is None and allow_legacy_exec_command:
        header_match = _CODEX_EXEC_COMMAND_HEADER_RE.match(output)
    code_match = (
        re.search(r"Process exited with code (\d+)", header_match.group(0))
        if header_match
        else None
    )
    wrapper_exit_code = int(code_match.group(1)) if code_match else None
    nested_parts: list[str] = []
    nested_exit_codes: list[int] = []
    if header_match:
        remainder = output[header_match.end() :].lstrip("\n")
        for line in remainder.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("{"):
                break
            try:
                value = json.loads(stripped)
            except (json.JSONDecodeError, TypeError):
                break
            if not isinstance(value, dict):
                break
            nested_output = value.get("output")
            nested_code = value.get("exit_code")
            if isinstance(nested_output, str) and isinstance(nested_code, int):
                nested_parts.append(nested_output)
                nested_exit_codes.append(nested_code)
            else:
                break
    # Raw JSON has escaped newlines that make commit regexes consume the whole
    # object as a message. Prefer decoded command output when it is available,
    # but never let command output override an explicit wrapper status.
    exit_code = (
        wrapper_exit_code
        if wrapper_exit_code is not None
        else nested_exit_codes[-1]
        if nested_exit_codes
        else None
    )
    return ("\n".join(nested_parts) if nested_parts else output, exit_code)


def _salvage_record_from_torn_line(
    raw_line: bytes, error: UnicodeDecodeError
) -> tuple[dict, int] | None:
    """Recover a complete record appended onto a torn, undecodable line.

    A writer killed mid-append can leave a partial multi-byte sequence with no
    trailing newline. The next process then appends its record onto the same
    physical line, so decoding the whole line fails even though the appended
    record is intact.

    The torn fragment precedes the first invalid byte, so the appended record
    starts at a ``{`` at or after that byte. Only candidates that directly
    follow the truncated sequence qualify: every byte between the first invalid
    byte and the record start is a UTF-8 continuation byte (the lead byte and
    any continuation bytes already written). Any other byte means the candidate
    is a nested object *inside* the fragment, not a separate record, so it must
    not be returned as a fabricated record.

    Returns the record and its start offset, or ``None``.
    """
    # ``error.end`` is past the truncated sequence itself; only the bytes after
    # it must be continuation bytes.
    start = error.end
    pos = raw_line.find(b"{", error.start)
    while pos >= 0:
        # Only a real appended record follows the torn bytes directly; see the
        # docstring. This keeps a nested ``{"x": 1}`` in a torn record from
        # being emitted as a record of its own.
        if pos >= start and all(0x80 <= byte <= 0xBF for byte in raw_line[start:pos]):
            try:
                record = json.loads(
                    raw_line[pos:].decode("utf-8"),
                    parse_constant=reject_nonfinite_json,
                    parse_float=parse_finite_json_float,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
                record = None
            if isinstance(record, dict):
                return record, pos
        pos = raw_line.find(b"{", pos + 1)
    return None


# Record types that identify a harness by their header line alone. A header
# that is itself undecodable must not let the file fall through to another
# harness's parser: a lost Codex ``session_meta`` reads as Claude Code, and a
# lost Pi header reads as gptme (manufacturing false NOOPs).
_FORMAT_HEADER_TYPES = frozenset({"session_meta", "session.start", "available_commands"})


def _lenient_json_object(raw_line: bytes) -> dict | None:
    """Parse a line whose only damage is undecodable bytes.

    Replacement decoding keeps the JSON structure, so a corrupt format header
    can still be recognized by its shape. Callers use this to stay strict
    instead of silently accepting the file as a different harness.
    """
    try:
        record = json.loads(
            raw_line.decode("utf-8", errors="replace"),
            parse_constant=reject_nonfinite_json,
            parse_float=parse_finite_json_float,
        )
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _is_format_header(record: dict) -> bool:
    """Return whether *record* is a harness-identifying header line."""
    return is_pi_session_header(record) or record.get("type") in _FORMAT_HEADER_TYPES


# A torn fragment is an incomplete record, so it cannot always be parsed to
# identify a format header. Match the leading ``"type"`` instead. Pi's header is
# ``"type": "session"``; the other harnesses use the types in
# ``_FORMAT_HEADER_TYPES``.
_HEADER_PREFIX_RE = re.compile(
    rb'^\s*\{\s*"type"\s*:\s*"(?:session_meta|session\.start|available_commands|session)"'
)


def _torn_prefix_is_format_header(raw_line: bytes, end: int) -> bool:
    """Return whether the torn bytes before *end* name a harness header.

    A complete header that lost only its newline parses normally; a truncated
    one is matched by its leading ``"type"``. Either way, a file whose header
    was the undecodable line must not be reclassified as another harness.
    """
    prefix = raw_line[:end]
    header = _lenient_json_object(prefix)
    if header is not None:
        return _is_format_header(header)
    return bool(_HEADER_PREFIX_RE.match(prefix))


def parse_trajectory(jsonl_path: Path) -> list[dict]:
    """Parse a JSONL trajectory file into a list of records.

    A line that is not valid UTF-8 is skipped like a malformed JSON line: a
    process killed mid-append leaves a partial multi-byte sequence, and the
    complete records around it are still worth keeping. A record the next
    writer appended onto that same physical line is recovered instead of
    discarded with the torn bytes. The loss is never silent. When records
    survive, the counts are logged as a warning, because the same symptom also
    covers a file that is not UTF-8 at all (for example a Latin-1 log), where
    real non-ASCII records are lost.
    """
    msgs: list[dict] = []
    pi_session = False
    undecodable_header = False
    decode_error: UnicodeDecodeError | None = None
    undecodable_lines = 0
    salvaged_lines = 0
    last_bad_line = 0
    # A malformed line skipped before the format is known. If a Pi header turns
    # up later, the file is Pi and that skip must surface instead of returning
    # partial records.
    skipped_malformed: tuple[int, str] | None = None
    with open(jsonl_path, "rb") as f:
        for line_number, raw_line in enumerate(f, start=1):
            record: dict | None = None
            try:
                line = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                # Keep the last error: for the common torn-tail case that is
                # the line the caller needs to see, and re-raising the first
                # one would point at an arbitrary earlier offset.
                decode_error = exc
                undecodable_lines += 1
                last_bad_line = line_number
                # A torn fragment with no trailing newline makes the next
                # writer's record share this physical line. Recover that
                # record instead of discarding it with the torn bytes.
                salvaged = _salvage_record_from_torn_line(raw_line, exc)
                # The torn bytes may be a format header, whether or not a
                # record follows them on the same line. Dropping it would
                # silently reclassify the file as another harness, so recognize
                # it and stay strict, as for any undecodable header before this
                # change.
                prefix_end = salvaged[1] if salvaged is not None else len(raw_line)
                if _torn_prefix_is_format_header(raw_line, prefix_end):
                    undecodable_header = True
                if salvaged is None:
                    continue
                record, _ = salvaged
                salvaged_lines += 1
            if record is None:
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
                    if skipped_malformed is None:
                        skipped_malformed = (line_number, exc.msg)
                    continue
                except (ValueError, RecursionError) as exc:
                    if pi_session:
                        raise PiSessionFormatError(
                            f"invalid JSON in Pi session on line {line_number}: {exc}"
                        ) from exc
                    if skipped_malformed is None:
                        skipped_malformed = (line_number, str(exc))
                    continue
                if not isinstance(record, dict):
                    # A bare array/string/number line is not a trajectory
                    # record; downstream format detection calls .get() on
                    # every record.
                    if pi_session:
                        raise PiSessionFormatError(
                            f"non-object record in Pi session on line {line_number}"
                        )
                    if skipped_malformed is None:
                        skipped_malformed = (line_number, "non-object record")
                    continue
            msgs.append(record)
            # Recognize a Pi session header wherever it appears, not only as
            # the first record: every skip below must stay strict for a Pi
            # session, and a header behind a readable non-header record (or a
            # torn first line) would otherwise slip past the guard.
            if is_pi_session_header(record):
                pi_session = True
    # Still reject a file with no readable record, stay strict for Pi, and
    # refuse a file whose format header was the undecodable line.
    if decode_error and (not msgs or pi_session or undecodable_header):
        raise decode_error
    # A malformed line seen before the Pi header was parsed was skipped while
    # the format was unknown. Now that the file is known to be Pi, surface it.
    if pi_session and skipped_malformed is not None:
        line_number, message = skipped_malformed
        raise PiSessionFormatError(f"invalid JSON in Pi session on line {line_number}: {message}")
    if undecodable_lines:
        skipped_lines = undecodable_lines - salvaged_lines
        details: list[str] = []
        if skipped_lines:
            details.append(f"skipped {skipped_lines} undecodable line(s)")
        if salvaged_lines:
            details.append(f"recovered {salvaged_lines} record(s) from torn lines")
        logger.warning(
            "%s: %s (last bad line %d); the file is not valid UTF-8, so "
            "non-ASCII records may be missing",
            jsonl_path,
            " and ".join(details),
            last_bad_line,
        )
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

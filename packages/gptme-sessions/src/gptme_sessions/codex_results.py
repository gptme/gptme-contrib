"""Decode the result of a Codex tool call (transcript layer).

One ``exec`` cell can run several commands and print each result as JSON: one
per content block, all of them in one array, or wrapped by
``Promise.allSettled``. Older rollouts hold plain text with a status header.
:func:`decode_codex_result` reads all of these. Transcripts and live event
streams both use it, so they agree on which commands failed.

A command can print anything, including text that looks like a status. Only
Codex's own framing counts: the header before ``Output:`` in the first block,
and JSON with the keys of a Codex result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

_EXIT_RE = re.compile(r"(?:exited with code|exit_code[\"']?\s*:|Exit code:)\s*(-?\d+)", re.I)
_RUNNING_RE = re.compile(
    r"^(?:Script running with (cell) ID|Process running with (session) ID)\s+([\w.-]+)",
    re.MULTILINE,
)
_OUTPUT_LINE_RE = re.compile(r"^Output:\s*$", re.MULTILINE)
_SCRIPT_RE = re.compile(r"Script (?:completed|failed)\b")
# Put in front of a block that Codex shortened; whole results can follow it.
_TRUNCATED_RE = re.compile(
    r"Warning: truncated output \([^\n]*\n(?:Total output lines: (\d+)\n)?\n?"
)
# How the status header above ``Output:`` starts.
_HEADER_RE = re.compile(r"(?:Chunk ID:|Wall time|Process |Exit code:|Script )")
# Codex's own reason for a command it could not run: ``exec_command failed: ...``.
# Tool names have an underscore; a script's own "Upload failed" does not.
_CODEX_REASON_RE = re.compile(r"[a-z]+(?:_[a-z]+)+ failed\b")
_RESULT_BODY = frozenset({"output", "exit_code"})


@dataclass(frozen=True)
class CodexPart:
    """One command result, or one piece of plain text, of a tool call's output."""

    text: str
    exit_code: int | None = None
    #: ``session:<id>`` / ``cell:<id>`` of commands that are still running.
    handles: tuple[str, ...] = ()
    #: A ``rejected`` entry with a reason: the command threw and never ran.
    #: A script may print rows of its own that look the same.
    rejected: bool = False
    #: The rejection carries Codex's own wording, so it is not a script's row.
    could_not_run: bool = False
    #: Whether this is a decoded result and not plain text.
    structured: bool = False
    #: Codex cut lines out of this block, so a result may be missing from it.
    cut: bool = False


@dataclass(frozen=True)
class CodexResult:
    """The decoded output of one Codex tool call."""

    parts: tuple[CodexPart, ...]
    #: The script of the ``exec`` cell itself failed.
    script_failed: bool = False

    @property
    def exit_code(self) -> int | None:
        """The first failure, else 0 if a command reported success, else None."""
        codes = [p.exit_code for p in self.parts if p.exit_code is not None]
        return next((c for c in codes if c != 0), codes[0] if codes else None)

    @property
    def handles(self) -> frozenset[str]:
        return frozenset(h for p in self.parts for h in p.handles)

    @property
    def rejected(self) -> bool:
        return any(p.rejected for p in self.parts)

    @property
    def cut(self) -> bool:
        """A result may be missing: an exit code of 0 does not cover every command."""
        return any(p.cut for p in self.parts)

    @property
    def could_not_run(self) -> bool:
        return any(p.could_not_run for p in self.parts)

    @property
    def text(self) -> str:
        return "\n".join(p.text for p in self.parts)


def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _settled(entry: Any) -> Any:
    """The value of a fulfilled ``Promise.allSettled`` entry that holds a result."""
    if isinstance(entry, dict) and entry.get("status") == "fulfilled":
        if _has_result_keys(entry.get("value")) or _older_result(entry.get("value")) is not None:
            return entry["value"]
    return entry


def _has_result_keys(value: Any) -> bool:
    # A failure can come without ``output``.
    return isinstance(value, dict) and "chunk_id" in value and bool(value.keys() & _RESULT_BODY)


def _is_rejection(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("status") == "rejected" and "reason" in entry


def _rejection(entry: dict[str, Any], raw: str, *, beside_results: bool = False) -> CodexPart:
    """A rejected entry. Beside real results it is the ``allSettled`` array's own."""
    reason = entry["reason"]
    own = isinstance(reason, str) and _CODEX_REASON_RE.match(reason)
    if beside_results or own:
        # ``reason`` is ``{}`` when the script rejected with an Error object.
        text = reason if isinstance(reason, str) else raw
        return CodexPart(text, rejected=True, could_not_run=True, structured=True)
    return CodexPart(raw, rejected=True)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    return int(value) if re.fullmatch(r"-?\d+", str(value).strip()) else None


def _result(data: dict[str, Any], raw: str) -> CodexPart:
    """A result object. Its ``output`` is stdout and never read for a status."""
    raw_code = data.get("exit_code")
    if raw_code is None and isinstance(data.get("metadata"), dict):
        raw_code = data["metadata"].get("exit_code")
    session = data.get("session_id")
    running = raw_code is None and session is not None
    code = _as_int(raw_code)
    if code is None and not running and "output" not in data:
        code = _exit_code(raw)
    output = data.get("output")
    return CodexPart(
        output if isinstance(output, str) else raw,
        exit_code=code,
        handles=(f"session:{session}",) if running else (),
        structured=True,
    )


def _exit_code(framing: str) -> int | None:
    match = _EXIT_RE.search(framing)
    return int(match.group(1)) if match else None


def _entries(data: Any, raw: str) -> list[CodexPart] | None:
    """Parts of a JSON value that holds Codex results, or None if it holds none."""
    entries = data if isinstance(data, list) else [data]
    has_result = any(_has_result_keys(_settled(e)) or _settled(e) is not e for e in entries)
    rejections = [_rejection(e, raw) for e in entries if _is_rejection(e)]
    if not has_result and not any(r.could_not_run for r in rejections):
        # At most rows that a script printed: keep them as they are.
        return [CodexPart(raw, rejected=True)] if rejections else None
    parts = []
    for entry in entries:
        text = json.dumps(entry, ensure_ascii=False) if isinstance(data, list) else raw
        value = _settled(entry)
        if _is_rejection(entry):
            parts.append(_rejection(entry, text, beside_results=has_result))
        elif _has_result_keys(value) or value is not entry:
            parts.append(_result(value, text))
        else:
            parts.append(CodexPart(text))
    return parts


def _older_result(data: Any) -> dict[str, Any] | None:
    """A result without a ``chunk_id``, as older rollouts print it below the header."""
    if isinstance(data, dict) and isinstance(data.get("value"), dict):
        data = data["value"]
    return data if isinstance(data, dict) and "output" in data else None


def _scan_lines(text: str, *, older: bool = False) -> Iterator[CodexPart]:
    """Results that stand on a line of their own, and the text between them."""
    plain: list[str] = []
    for line in text.split("\n"):
        data = _loads(line) if line[:1] in ("{", "[") else None
        found = _entries(data, line)
        if found is None and older and (result := _older_result(data)) is not None:
            found = [_result(result, line)]
        if found is None:
            plain.append(line)
            continue
        if plain:
            yield CodexPart("\n".join(plain))
            plain = []
        yield from found
    if plain:
        yield CodexPart("\n".join(plain))


def _block(
    block: Any, first: bool, *, allow_legacy_shell_result: bool = True
) -> Iterator[CodexPart]:
    if isinstance(block, dict) and "type" in block and not isinstance(block.get("text"), str):
        yield CodexPart("")  # an image, for example
        return
    if isinstance(block, dict) and isinstance(block.get("text"), str):
        block = block["text"]
    text = block if isinstance(block, str) else json.dumps(block, ensure_ascii=False)
    data = _loads(text)
    found = _entries(data, text)
    if found is not None:
        yield from found
        return
    if (
        allow_legacy_shell_result
        and isinstance(data, dict)
        and data.keys() & {"exit_code", "output", "metadata", "session_id"}
    ):
        yield _result(data, text)
        return
    truncated = _TRUNCATED_RE.match(text)
    if truncated:
        body = text[truncated.end() :]
        total = truncated.group(1)
        warning = text[: truncated.end()].removesuffix("\n")
        cut = total is None or len(body.splitlines()) < int(total)
        if first and _HEADER_RE.match(body.lstrip()) and _OUTPUT_LINE_RE.search(body):
            # The warning can stand above the header. A status in that header is
            # the command's own, so lines missing from its output don't matter.
            parts = list(_framed(body, allow_legacy_shell_result=allow_legacy_shell_result))
            known = parts[0].exit_code is not None or bool(parts[0].handles)
            yield CodexPart(warning, cut=cut and not known)
            yield from parts
            return
        yield CodexPart(warning, cut=cut)
        # Older results, with no ``chunk_id``, can follow the warning in a later block.
        yield from _scan_lines(body, older=not first)
        return
    if not first:
        # A block of serialized results can hold several lines. Mixed prose
        # stays stdout: a result-shaped line in a script's log is not status.
        parts = list(_scan_lines(text.strip(), older=True))
        if parts and all(p.structured or p.rejected for p in parts):
            yield from parts
        else:
            yield CodexPart(text)
        return
    yield from _framed(text, allow_legacy_shell_result=allow_legacy_shell_result)


def _below_header(body: str) -> Iterator[CodexPart]:
    """What follows ``Output:`` in an older block, possibly after a truncation warning."""
    truncated = _TRUNCATED_RE.match(body)
    if truncated is None:
        yield from _scan_lines(body, older=True)
        return
    rest = body[truncated.end() :]
    total = truncated.group(1)
    cut = total is None or len(rest.splitlines()) < int(total)
    yield CodexPart(body[: truncated.end()].removesuffix("\n"), cut=cut)
    yield from _scan_lines(rest, older=True)


def _framed(text: str, *, allow_legacy_shell_result: bool = True) -> Iterator[CodexPart]:
    """The first block of an output: Codex's header, then what was printed."""
    # Only Codex's own status header (before ``Output:``) counts; plain tool
    # payloads (e.g. MCP results) that merely mention an exit code stay text.
    if not _HEADER_RE.match(text.lstrip()):
        yield CodexPart(text)
        return
    if not allow_legacy_shell_result and text.lstrip().startswith("Process "):
        yield CodexPart(text)
        return
    end = _OUTPUT_LINE_RE.search(text)
    framing = text[: end.start()] if end else text
    handles = tuple(
        f"{m.group(1) or m.group(2)}:{m.group(3)}" for m in _RUNNING_RE.finditer(framing.lstrip())
    )
    # A malformed completed-script frame proves neither status nor handles.
    if end is None and text.lstrip().startswith("Script completed"):
        yield CodexPart(text)
        return
    code = _exit_code(framing)
    if end and code is not None and not handles and _SCRIPT_RE.match(text):
        # Older script wrappers serialize result text below their own status.
        # Decode that text without letting printed JSON override the wrapper's
        # exit code or invent running handles. It remains one wrapper result.
        body = text[end.end() :].removeprefix("\n")
        parts = tuple(_below_header(body))
        yield CodexPart(
            text[: end.end()] + "\n" + "\n".join(p.text for p in parts),
            exit_code=code,
            cut=any(p.cut for p in parts),
        )
        return
    if end and code is None and not handles and _SCRIPT_RE.match(text):
        # Older rollouts put the results in the same block as the header.
        yield CodexPart(text[: end.end()])
        body = text[end.end() :]
        if body:
            yield from _below_header(body[1:] if body[0] == "\n" else body)
        return
    yield CodexPart(text, exit_code=code, handles=handles)


def decode_codex_result(output: object, *, allow_legacy_shell_result: bool = True) -> CodexResult:
    """Decode the ``output`` of a Codex ``*_call_output`` record.

    Set ``allow_legacy_shell_result=False`` for JS ``exec``/``wait`` cells:
    their own header starts with Script, so bare Process lines and legacy
    result-shaped JSON in an unframed first block are application stdout.
    Older results printed below that script header remain supported; their
    fields alone cannot distinguish them from identically shaped printed data.
    """
    blocks = output if isinstance(output, list) else [output]
    first = (
        tuple(_block(blocks[0], True, allow_legacy_shell_result=allow_legacy_shell_result))
        if blocks
        else ()
    )
    rest = tuple(p for block in blocks[1:] for p in _block(block, False))
    if (
        len(first) == 1
        and first[0].exit_code is not None
        and _SCRIPT_RE.match(first[0].text)
        and rest
    ):
        # Content-block boundaries do not change the explicit wrapper contract.
        first = (
            replace(
                first[0],
                text="\n".join(p.text for p in first + rest),
                cut=any(p.cut for p in first + rest),
            ),
        )
        rest = ()
    # allSettled entries may be printed in separate blocks, in either order.
    # A decoded sibling establishes the same result context as an array does.
    if any(p.structured for p in first + rest):
        first = tuple(replace(p, could_not_run=True) if p.rejected else p for p in first)
        rest = tuple(replace(p, could_not_run=True) if p.rejected else p for p in rest)
    # The header is the first part, or the second one below a truncation warning.
    header = first[1:2] if first and _TRUNCATED_RE.match(first[0].text + "\n") else first[:1]
    return CodexResult(
        first + rest,
        script_failed=any(not p.structured and p.text.startswith("Script failed") for p in header),
    )

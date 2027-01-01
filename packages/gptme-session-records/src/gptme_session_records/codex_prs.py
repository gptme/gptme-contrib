"""Keep Codex PR creation evidence with the command that produced it."""

from __future__ import annotations

import json
import re

from gptme_sessions.codex_exec import mask_js
from gptme_sessions.codex_results import CodexPart, CodexResult, decode_codex_result
from gptme_sessions.shell_parse import has_pr_create_command

# Deliberately a small supported JS form, not a general JavaScript parser.
# Direct, sequential prints preserve invocation order. Variables, loops and
# reordered prints cannot establish which result belongs to a poll.
_STRING = r'"(?:[^"\\]|\\.)*"'
_DIRECT = re.compile(
    r"\s*text\(\s*await\s+tools\.(\w+)\s*\(\s*"
    r"(\{(?:" + _STRING + r"|[^{}\"])*\})\s*\)\s*\)\s*;?"
)
# The exec tool's ``// @exec: {...}`` directive and other leading comment lines.
_LEADING_COMMENTS = re.compile(r"(?:\s*//[^\n]*(?:\n|$))*")
_PROPERTY = re.compile(r"([,{]\s*)([A-Za-z_]\w*)(\s*:)")
_KEY = re.compile(r"""\s*(["']?)([A-Za-z_$][\w$]*)\1\s*(?::(.*))?""", re.DOTALL)
_TRAILING_COMMA = re.compile(r",(\s*\})")


def _literal_args(source: str) -> dict | None:
    # Quote JS property names only outside string literals: shell commands
    # can themselves contain text such as {session_id:123}.
    pieces = re.split("(" + _STRING + ")", source)
    for i in range(0, len(pieces), 2):
        pieces[i] = _TRAILING_COMMA.sub(r"\1", _PROPERTY.sub(r'\1"\2"\3', pieces[i]))
    try:
        value = json.loads("".join(pieces))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _split_top_level(body: str) -> list[str]:
    """Split an object literal's body on commas outside strings and brackets.

    Empty if a string or bracket is left open, or at a slash (a comment or a
    regex) or ``${...}`` that can hold quotes: then the split can't be trusted.
    """
    parts, depth, start, quote, i = [], 0, 0, "", 0
    while i < len(body):
        c = body[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
            elif quote == "`" and body.startswith("${", i):
                return []
        elif c in "\"'`":
            quote = c
        elif c == "/":
            return []
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(body[start:i])
            start = i + 1
        i += 1
    if quote or depth:
        return []
    if body[start:].strip():  # else a trailing comma
        parts.append(body[start:])
    return parts


def _exec_command_args(source: str) -> dict | None:
    """Arguments of one ``exec_command`` call, requiring only ``cmd`` to be literal.

    Other arguments (``workdir``, ``yield_time_ms``, ...) say where or how long
    the command ran, not which command ran, so they may be variables. As in
    JavaScript, the last ``cmd`` counts. A spread or computed key could set
    ``cmd`` too, so anything but plain ``key: value`` entries gives None.
    """
    if (args := _literal_args(source)) is not None:
        return args
    command = None
    for part in _split_top_level(source.strip()[1:-1]):
        if (entry := _KEY.fullmatch(part)) is None:
            return None
        if entry[2] == "cmd":
            try:
                command = json.loads(entry[3] or "")
            except ValueError:
                return None
    return {"cmd": command} if isinstance(command, str) else None


class CodexPRTracker:
    """Associate read-only polls with their original PR creation command."""

    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.calls: dict[str, list[tuple[str, str | None]]] = {}
        self.pending_inputs: dict[str, list[str]] = {}

    def _operation(self, tool: str, args: dict, release: bool = True) -> tuple[str, str | None]:
        if (
            tool == "exec_command"
            and isinstance(args.get("cmd"), str)
            and has_pr_create_command(args["cmd"])
        ):
            return "create", None
        if tool == "write_stdin":
            session = str(args.get("session_id"))
            if args.get("chars", ""):
                # Within one cell, ``outputs`` releases the handle in result
                # order so an earlier finished poll still gets credit.
                if release:
                    self.sessions.pop(session, None)
                return "input", session
            return "poll", session
        return ("shell" if tool in ("exec_command", "write_stdin") else "other"), None

    def call(self, call_id: str, tool: str, args: object) -> None:
        if isinstance(args, dict):
            self.calls[call_id] = [self._operation(tool, args)]

    def exec(self, call_id: str, source: str) -> None:
        operations = []
        position = _LEADING_COMMENTS.match(source).end()  # type: ignore[union-attr]
        while match := _DIRECT.match(source, position):
            args = _literal_args(match[2])
            if args is None:
                break
            operations.append(self._operation(match[1], args, release=False))
            position = match.end()
        if operations and not source[position:].strip():
            self.calls[call_id] = operations
            # Release on every outcome, including results that earn no credit.
            self.pending_inputs[call_id] = [s for op, s in operations if op == "input" and s]
            return
        # Retain historical single-command/poll wrappers, e.g. const r =
        # await tools.write_stdin(...); text(r). There is only one result.
        call_pattern = (
            r"tools\.(exec_command|write_stdin)\s*\(\s*(\{(?:" + _STRING + r"|[^{}\"])*\})"
        )
        # Look for calls in the code only: one inside a string or comment never ran.
        code = mask_js(source)
        calls = [m.start() for m in re.finditer(r"\btools\.\w+\s*\(", code)]
        literal_calls = [m for at in calls if (m := re.compile(call_pattern).match(source, at))]
        if len(calls) == 1:
            match = literal_calls[0] if literal_calls else None
            parse = _exec_command_args if match and match[1] == "exec_command" else _literal_args
            if match and (args := parse(match[2])) is not None:
                self.call(call_id, match[1], args)
                return
        # Ambiguous output ordering prevents credit, but a literal read-only
        # poll does not retire ownership. Invalidate only the shell receiving
        # input; an unknown poll target conservatively invalidates all shells.
        polls = [m for m in literal_calls if m[1] == "write_stdin"]
        if len(polls) != code.count("tools.write_stdin"):
            self.sessions.clear()
            return
        for poll in polls:
            args = _literal_args(poll[2])
            if args is None:
                self.sessions.clear()
                return
            self._operation("write_stdin", args)

    def outputs(self, call_id: str, result: CodexResult, raw_output: object = None) -> list[str]:
        try:
            return self._outputs(call_id, result, raw_output)
        finally:
            for session in self.pending_inputs.pop(call_id, []):
                self.sessions.pop(session, None)

    def _outputs(self, call_id: str, result: CodexResult, raw_output: object = None) -> list[str]:
        operations = self.calls.pop(call_id, [])
        if not operations or result.script_failed or result.cut:
            return []
        # The exec wrapper's own status-less header is not a command result.
        parts = [
            p
            for p in result.parts
            if (p.structured or p.handles or p.exit_code is not None or p.text.strip())
            and not (
                not p.structured
                and p.exit_code is None
                and not p.handles
                and re.fullmatch(r"Script completed\n(?:[^\n]*\n)?Output:\s*", p.text)
            )
        ]
        if len(operations) > 1 and any(op == "other" for op, _ in operations):
            # Opaque prints can split into several decoded parts or be empty.
            # Their physical print blocks, not flattened parts, establish order.
            if not isinstance(raw_output, list):
                return []
            blocks = list(raw_output)
            first = blocks[0].get("text", "") if blocks and isinstance(blocks[0], dict) else ""
            if re.fullmatch(r"Script completed\n(?:[^\n]*\n)?Output:\s*", first):
                blocks.pop(0)
            if len(blocks) != len(operations):
                return []
            parts = []
            for (operation, _), block in zip(operations, blocks):
                if operation == "other":
                    parts.append(CodexPart(""))
                    continue
                command = decode_codex_result(block)
                if command.cut or command.script_failed or len(command.parts) != 1:
                    return []
                parts.append(command.parts[0])
        if len(parts) != len(operations):
            return []
        created = []
        for (operation, session), part in zip(operations, parts):
            if operation == "input":
                # An earlier poll in this cell may have restored the handle.
                if session is not None:
                    self.sessions.pop(session, None)
                continue
            if operation in ("other", "shell"):
                continue
            if operation == "poll" and session not in self.sessions:
                continue
            previous = self.sessions.pop(session, "") if session else ""
            text = previous + "\n" + part.text
            if part.handles:
                for handle in part.handles:
                    if handle.startswith("session:"):
                        self.sessions[handle.removeprefix("session:")] = text
            elif part.exit_code == 0:
                created.append(text)
        return created

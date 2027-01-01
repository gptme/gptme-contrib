"""Classify a PM worker pass as ship / engage / observe, for every harness.

Split out of :mod:`gptme_runloops.worker_records`, which is at the file-size
limit. Reads the commands an agent actually ran from its trajectory, whatever
harness wrote it, and labels the pass by the most mutating command:

    ship    — created or merged a PR (highest mutating signal)
    engage  — pushed code, posted a comment/review (lower mutating signal)
    observe — read-only pass; no mutating commands detected
    unknown — no trajectory, or what the agent ran could not be (fully) read
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# --- PM worker outcome subtype detection ---
#
# Subtypes classify the mutating level of a PM worker pass:
#   ship    — created or merged a PR (highest mutating signal)
#   engage  — pushed code, posted a comment/review (lower mutating signal)
#   observe — read-only pass; no mutating commands detected
#   unknown — not enough of what the agent ran could be read to say "observe"
#
# Rules:
#   - Only inspect agent-authored entries (CC type='assistant' or gptme
#     role='assistant'). Never scan whole-file text or injected prompt text
#     (see lessons/infrastructure/trajectory-predicate-prompt-text-leak.md).
#   - Command-gate ship/engage: match the CLI command input, not output text.
#   - ship takes priority over engage; both take priority over observe.


def _iter_json_objects(text: str, start: int) -> Iterator[dict[str, Any]]:
    """Yield adjacent JSON objects from ``text`` beginning at ``start``.

    ``JSONDecoder.raw_decode`` understands braces nested inside objects and
    quoted strings, unlike a regular expression ending at the first ``}``.
    The caller invokes this at each AT-tool marker, so adjacent calls are
    decoded independently.
    """
    decoder = json.JSONDecoder()
    cursor = start
    while cursor < len(text):
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            return
        try:
            value, end = decoder.raw_decode(text, cursor)
        except json.JSONDecodeError:
            return
        if isinstance(value, dict):
            yield value
        cursor = end


def _iter_bash_commands(lines: Iterable[str]) -> Iterator[str]:
    """Yield Bash command strings from agent-authored trajectory entries only.

    Handles two trajectory formats (:func:`_iter_transcript_commands` reads the rest):
    - CC (Claude Code): ``type='assistant'`` records whose ``message.content``
      contains ``type='tool_use'`` blocks with ``name='Bash'``.
    - gptme: ``role='assistant'`` records whose ``content`` string embeds tool
      calls as ``@shell(id): {"command": "..."}`` or `` ```bash\\n...\\n``` ``.

    Skips system, user, and result records to avoid false positives from
    injected prompt text (CLAUDE.md, lessons, system prompts).
    """
    _at_tool_re = re.compile(r"@(?:shell|bash)\([^)]+\):\s*", re.DOTALL)
    _fence_re = re.compile(r"```(?:bash|sh)\n(.*?)\n```", re.DOTALL)

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        # CC format: type='assistant', message.content is a list of content blocks.
        if entry.get("type") == "assistant":
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content", [])
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use" and item.get("name") == "Bash":
                    args = item.get("input", {})
                    if not isinstance(args, dict):
                        continue
                    cmd = args.get("command") or args.get("code") or args.get("cmd", "")
                    if cmd:
                        yield str(cmd)

        # gptme format: role='assistant', content is a string with embedded tool calls.
        elif entry.get("role") == "assistant":
            content = entry.get("content", "")
            if not isinstance(content, str):
                continue
            # AT-format: @shell(call_id): {"command": "..."}
            for m in _at_tool_re.finditer(content):
                args = next(_iter_json_objects(content, m.end()), None)
                if args is None:
                    continue
                cmd = args.get("command") or args.get("code") or args.get("cmd", "")
                if cmd:
                    yield str(cmd)
            # Fence-format: ```bash\n...\n```
            for m in _fence_re.finditer(content):
                yield m.group(1)


# Models write the code-mode object key either bare (``{cmd: ...}``) or
# JSON-style (``{"cmd": ...}``).
_CODEX_CMD_KEY_RE = re.compile(r"""(["']?)cmd\1\s*:\s*""")
# ``${...}`` in a template string where the shell expects a command to start.
_TEMPLATE_COMMAND_RE = re.compile(r"(?:^|[;&|(\n])\s*\$\{")

# The call whose argument object holds the command that runs. A ``cmd`` key
# anywhere else in the script (a comment, a data object) runs nothing.
_CODEX_EXEC_CALL_RE = re.compile(r"exec_command\s*\(\s*\{")
# A ``/`` starts a regular expression only where a value can start; after one it
# divides. A quote inside ``/'/g`` does not open a string.
_JS_REGEX_RE = re.compile(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/[a-z]*")
_JS_BEFORE_VALUE = frozenset("(,=:[!&|?{};+>")
_CODEX_EXEC_NAME_RE = re.compile(r"(?<![\w$])exec_command(?![\w$])")
_CODEX_BRACKET_ACCESS_RE = re.compile(r"""(["'`])exec_command\1\s*\]""")

_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
_SHELL_INLINE_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")


_JS_ESCAPE_RE = re.compile(
    r"\\(?:u([0-9a-fA-F]{4})|u\{([0-9a-fA-F]{1,6})\}|x([0-9a-fA-F]{2})|(.))", re.DOTALL
)
_JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v"}


def _js_escape(match: re.Match[str]) -> str:
    code = match[1] or match[2] or match[3]
    if code:
        value = int(code, 16)
        # Half of a surrogate pair can't be encoded; no command name needs one.
        return "?" if 0xD800 <= value <= 0xDFFF or value > 0x10FFFF else chr(value)
    if match[4] == "\n":  # a line continuation
        return ""
    return _JS_ESCAPES.get(match[4], match[4])


def _codex_cmd_string(literal: str) -> str:
    """Decode the quoted ``cmd`` value found in code-mode JavaScript."""
    return _JS_ESCAPE_RE.sub(_js_escape, literal[1:-1])


def _codex_cmd_literals(source: str) -> Iterator[str | None]:
    """Yield each quoted ``cmd`` value in an ``exec_command({...})`` argument.

    Yields ``None`` for a use of ``exec_command`` whose command is not written
    there (``exec_command(args)``, ``exec_command({cmd})``): something ran, but
    finding out what would take evaluating the script.

    Scans the JavaScript so that comments, and strings that merely contain the
    call, are not read as code. Inside the argument object, comments are
    dropped before the ``cmd`` key is looked for.
    """
    i, n = 0, len(source)
    last = ";"  # the last character that is neither a space nor in a comment
    while i < n:
        ch = source[i]
        before, last = last, last if ch.isspace() or ch == "/" else ch
        if source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif before in _JS_BEFORE_VALUE and (regex := _JS_REGEX_RE.match(source, i)):
            i, last = regex.end(), "/"
        elif ch in "'\"`":
            end = _js_string_end(source, i)
            if _CODEX_BRACKET_ACCESS_RE.match(source, i):  # tools["exec_command"]
                yield None
            i = end
        elif name := _CODEX_EXEC_NAME_RE.match(source, i):
            call = _CODEX_EXEC_CALL_RE.match(source, i)
            if call is None:
                yield None
                i = name.end()
                continue
            i, literal, is_whole = _js_cmd_value(source, call.end() - 1)
            command = _codex_cmd_string(literal) if literal else ""
            if command:
                yield command
            if not is_whole or (
                literal.startswith("`") and _TEMPLATE_COMMAND_RE.search(command)
            ):
                yield None  # the command, or a part of it, is not written here
        else:
            if ch == "/":
                last = ch
            i += 1


def _js_string_end(source: str, start: int) -> int:
    """Index just past the string literal that opens at ``start``."""
    quote = source[start]
    i = start + 1
    while i < len(source):
        if source[i] == "\\":
            i += 2
        elif source[i] == quote:
            return i + 1
        else:
            i += 1
    return len(source)


def _js_cmd_value(source: str, start: int) -> tuple[int, str, bool]:
    """Read the ``cmd`` key of the object literal that opens at ``start``.

    Returns the index past the object, the quoted literal the value starts with
    (or ``""``), and whether that literal is the whole value. Only a key of the
    object itself counts, not one in a comment, a string or a nested object. An
    unterminated object runs to the end of the source.
    """
    literal, is_whole = "", False
    depth = 0
    last = ""  # the last character that is neither a space nor in a comment
    after_literal = False
    i, n = start, len(source)
    while i < n:
        ch = source[i]
        if source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch.isspace():
            i += 1
            continue
        if after_literal:
            is_whole = ch in ",}"
            after_literal = False
        if depth == 1 and last in ("{", ","):
            key = _CODEX_CMD_KEY_RE.match(source, i)
            if key:
                i, last = key.end(), ":"
                literal, is_whole = "", False  # a repeated key replaces the first
                if source[i : i + 1] in ("'", '"', "`"):
                    end = _js_string_end(source, i)
                    literal, after_literal = source[i:end], True
                    i, last = end, "'"
                continue
        last = ch
        if ch in "'\"`":
            i = _js_string_end(source, i)
            continue
        i += 1
        if ch in "{[(":
            depth += 1
        elif ch in "}])":
            depth -= 1
            if depth == 0:
                break
    return i, literal, is_whole


def _command_from_arg(cmd: object) -> str | None:
    """Return the command a tool-call argument describes, or ``None``.

    Codex's legacy ``shell`` tool takes a wrapper (``["bash", "-lc", "<script>"]``)
    or a direct argv (``["git", "push"]``); only the wrapper's last part is the command.
    """
    if isinstance(cmd, str):
        return cmd or None
    if not isinstance(cmd, list):
        return None
    parts = [part for part in cmd if isinstance(part, str) and part]
    if not parts:
        return None
    if Path(parts[0]).name in _SHELL_WRAPPERS:
        # The inline-script flag must come before a script path. In
        # `bash script.sh -lc "gh pr create"` the `-lc` belongs to the script,
        # and `gh pr create` is a positional parameter that never runs.
        for i in range(1, len(parts)):
            if _SHELL_INLINE_FLAG_RE.match(parts[i]):
                return parts[i + 1] if i + 1 < len(parts) else None
            if not parts[i].startswith("-"):
                return None
    # A direct argv is exec'd without a shell: quote it, so that a `;` or a
    # newline inside an element stays data when the command is parsed.
    return shlex.join(parts)


def _iter_transcript_commands(messages: Iterable[Any]) -> Iterator[str | None]:
    """Yield shell commands from messages normalized by gptme-sessions.

    ``None`` stands for a command that ran but could not be read.

    For trajectories :func:`_iter_bash_commands` finds nothing in: Grok Build,
    Codex and others keep their tool calls in a shape of their own.
    """
    for message in messages:
        args = message.tool_input
        if message.role != "assistant" or not isinstance(args, dict):
            continue
        cmd = _command_from_arg(args.get("command") or args.get("cmd"))
        if cmd is not None:
            yield cmd
        elif message.tool_name == "exec" and isinstance(args.get("raw"), str):
            # Codex code mode: JavaScript that calls exec_command({cmd: "..."})
            yield from _codex_cmd_literals(args["raw"])


def _has_native_assistant_entry(lines: Iterable[str]) -> bool:
    """True when the file has an agent entry in the Claude Code or gptme shape.

    Those two formats are what :func:`_iter_bash_commands` reads. A trajectory
    that has such entries but no command is a pass that ran none, so it stays
    ``observe``; only a file in some other harness's shape may be read by the
    fallback. That keeps every Claude Code and gptme label as it was.
    """
    for raw in lines:
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and (
            entry.get("type") == "assistant" or entry.get("role") == "assistant"
        ):
            return True
    return False


def _worker_commands(trajectory: Path) -> Sequence[str | None]:
    """Return the commands the agent ran, with ``None`` for each unread one.

    An empty list means the agent's turns were read and none ran a command. A
    trajectory in which no agent turn was found counts as one unread command.
    """
    with trajectory.open(encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    commands = list(_iter_bash_commands(lines))
    if commands or _has_native_assistant_entry(lines):
        return commands
    from gptme_sessions.transcript import read_transcript

    messages = read_transcript(trajectory).messages
    if not any(message.role == "assistant" for message in messages):
        return [None]
    return list(_iter_transcript_commands(messages))


def detect_worker_outcome_subtype(trajectory: Path | None) -> str:
    """Derive a PM worker outcome subtype from executed Bash commands.

    Returns one of:
    - ``"ship"``    — executed ``gh pr create`` or ``gh pr merge``
    - ``"engage"``  — pushed code or posted a PR/issue comment/review
    - ``"observe"`` — no mutating commands detected (read-only pass)
    - ``"unknown"`` — no trajectory, no agent turn in it could be read, or no
      mutating command was found but at least one command could not be read

    Only inspects agent-authored trajectory entries to avoid false positives
    from injected prompt text.
    """
    if trajectory is None or not trajectory.is_file():
        return "unknown"
    has_engage = has_unread = False
    try:
        from gptme_session_records.github_writes import merges_pr, writes_to_github
        from gptme_sessions.shell_parse import runs_pr_create

        for cmd in _worker_commands(trajectory):
            if cmd is None:
                has_unread = True
                continue
            if runs_pr_create(cmd) or merges_pr(cmd):
                return "ship"
            has_engage = has_engage or writes_to_github(cmd)
    except Exception:  # noqa: BLE001
        # The label is an extra: an odd transcript must not stop the caller from
        # writing the session record.
        logger.warning("could not label %s", trajectory, exc_info=True)
        return "unknown"
    if has_engage:
        return "engage"
    return "unknown" if has_unread else "observe"


def augment_with_outcome_subtype(
    payload: dict[str, Any],
    trajectory: Path | None,
) -> dict[str, Any]:
    """Add ``outcome_subtype`` to a PM session record when outcome is productive.

    Only annotates ``outcome='productive'`` records — failed, noop, and unknown
    outcomes get no subtype. Mutates and returns ``payload``.
    """
    if str(payload.get("outcome") or "").strip().lower() == "productive":
        payload["outcome_subtype"] = detect_worker_outcome_subtype(trajectory)
    return payload

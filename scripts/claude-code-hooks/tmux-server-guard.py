#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny commands that would kill the user's tmux server.

Agent sessions often run inside the user's own tmux, so ``$TMUX`` is set in
their shell. A tmux client picks its server socket in this order: ``-S path``,
then ``-L name``, then the socket in ``$TMUX``, and only then
``$TMUX_TMPDIR/tmux-UID/default``. A cleanup like

    TMUX_TMPDIR=/tmp/scratch tmux kill-server

meant for a scratch test server therefore kills the user's real server and
every pane in it (every agent session included). This happened on 2026-12-08.

Denied:

* ``tmux ... kill-server`` without ``-L`` or ``-S`` (abbreviations included:
  tmux accepts unambiguous prefixes such as ``kill-ser``).
* ``pkill``/``killall`` with a ``tmux`` pattern that does not name a socket
  (``pkill tmux``, ``pkill -f tmux``, ``killall tmux``).

Allowed: anything that names its server, e.g. ``env -u TMUX tmux -L test
kill-server`` or ``tmux -S /tmp/x/sock kill-server``; all other tmux commands.

The command is tokenized with the sibling ``shell_tokens`` module. When it
uses syntax outside that model (redirections, ``$(...)``, subshells), a
regex fallback looks for the same two shapes, so a ``2>/dev/null`` does not
open a hole. It guards against mistakes, not a determined bypass: tmux behind
``bash -c``, ``xargs`` or ``kill $(pgrep ...)`` is only caught when the
fallback sees it.

The matcher, :func:`detect`, is a pure function of the command text, so other
runtimes (e.g. a gptme tool-confirm plugin) can reuse it.

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/tmux-server-guard.py"}]}]}}
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shell_tokens  # noqa: E402

# tmux global options that take an argument: [-c shell-command] [-f file]
# [-L socket-name] [-S socket-path] [-T features].
_TMUX_ARG_OPTS = frozenset("cfLST")
# Wrappers that run the next word as the command.
_WRAPPERS = frozenset({"command", "exec", "nohup", "builtin"})
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_KILL_SERVER_PREFIX = "kill-ser"  # shortest unambiguous prefix of kill-server
_TMUX_PATTERN_RE = re.compile(r"^\^?tmux(?![\w-])")
_SOCKET_FLAG_RE = re.compile(r"(?:^|\s)-[A-Za-z0-9]*[LS]")

REASON = (
    "Blocked: this would kill the user's real tmux server (and every agent session in it). "
    "When $TMUX is set, tmux uses that socket over TMUX_TMPDIR, so only -L/-S select another server. "
    "Name the scratch server explicitly: `env -u TMUX tmux -L <name> kill-server` or "
    "`env -u TMUX tmux -S <path> kill-server`, and kill helper processes by PID. "
    "If the user really wants their main server killed, ask them to do it."
)


def _strip_wrappers(argv: Sequence[str]) -> list[str]:
    """Drop leading assignments and env/sudo/command-style wrappers."""
    args = list(argv)
    while args:
        head = Path(args[0]).name
        if _ASSIGNMENT_RE.match(args[0]):
            args.pop(0)
        elif head == "env":
            args.pop(0)
            while args and (args[0].startswith("-") or _ASSIGNMENT_RE.match(args[0])):
                opt = args.pop(0)
                if opt in ("-u", "--unset", "-C", "--chdir") and args:
                    args.pop(0)
        elif head == "sudo":
            args.pop(0)
            while args and args[0].startswith("-"):
                opt = args.pop(0)
                if opt in ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T") and args:
                    args.pop(0)
        elif head in _WRAPPERS:
            args.pop(0)
        else:
            break
    return args


def _tmux_kills_default_server(args: Sequence[str]) -> bool:
    """*args* starts after ``tmux``. True for kill-server without -L/-S."""
    named_socket = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        for j, ch in enumerate(tok[1:], start=1):
            if ch in "LS":
                named_socket = True
            if ch in _TMUX_ARG_OPTS:
                if j == len(tok) - 1:
                    i += 1  # argument is the next word
                break
        i += 1
    # The rest is one or more tmux commands separated by ";" words (typed as \;).
    expect_command = True
    for tok in args[i:]:
        if tok == ";":
            expect_command = True
            continue
        if (
            expect_command
            and tok.startswith(_KILL_SERVER_PREFIX)
            and "kill-server".startswith(tok)
        ):
            return not named_socket
        expect_command = False
    return False


def _pkill_targets_tmux(args: Sequence[str]) -> bool:
    """*args* starts after ``pkill``/``killall``."""
    return any(
        not a.startswith("-")
        and _TMUX_PATTERN_RE.match(a)
        and not _SOCKET_FLAG_RE.search(a)
        for a in args
    )


def _detect_argv(argv: Sequence[str]) -> bool:
    args = _strip_wrappers(argv)
    if not args:
        return False
    head = Path(args[0]).name
    if head == "tmux":
        return _tmux_kills_default_server(args[1:])
    if head in ("pkill", "killall"):
        return _pkill_targets_tmux(args[1:])
    return False


_FALLBACK_TMUX_RE = re.compile(
    r"\btmux\b(?P<mid>[^;&|\n]*?)\bkill-ser(?:v(?:e(?:r)?)?)?\b"
)
_FALLBACK_PKILL_RE = re.compile(r"\b(?:pkill|killall)\b(?P<rest>[^;&|\n]*)")


_HEREDOC_START_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SINGLE_QUOTED_RE = re.compile(r"'[^']*'")
# Double-quoted text with no command substitution inside is data, not a command.
_INERT_DOUBLE_QUOTED_RE = re.compile(r'"(?:[^"\\`$]|\\.|\$(?!\())*"')


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies: their text is stdin data, never run as a command."""
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    for line in command.split("\n"):
        if pending:
            delim, strip_tabs = pending[0]
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                pending.pop(0)
            continue
        out.append(line)
        for m in _HEREDOC_START_RE.finditer(line):
            pending.append((m.group(3), m.group(1) == "-"))
    return "\n".join(out)


def _detect_fallback(command: str) -> bool:
    """Regex scan for commands the tokenizer cannot model.

    Heredoc bodies and quoted text without command substitution are data, so
    prose that mentions the dangerous command (journals, commit messages) passes.
    """
    command = _strip_heredoc_bodies(command)
    unquoted = _INERT_DOUBLE_QUOTED_RE.sub('""', _SINGLE_QUOTED_RE.sub("''", command))
    for m in _FALLBACK_TMUX_RE.finditer(unquoted):
        if not _SOCKET_FLAG_RE.search(m.group("mid")):
            return True
    for m in _FALLBACK_PKILL_RE.finditer(command):
        rest = m.group("rest")
        if re.search(
            r"""(?:^|\s)["']?\^?tmux(?![\w-])""", rest
        ) and not _SOCKET_FLAG_RE.search(rest.split("tmux", 1)[1]):
            return True
    return False


def detect(command: str) -> str | None:
    """Return a deny reason if *command* would kill the default tmux server."""
    if "tmux" not in command:
        return None
    try:
        commands = shell_tokens.split_commands(command)
    except shell_tokens.Unsupported:
        return REASON if _detect_fallback(command) else None
    for words in commands:
        if _detect_argv([w.value for w in words]):
            return REASON
    return None


def check(payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return None
    reason = detect(command)
    if reason is None:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0  # never break the Bash tool on malformed hook input
    if not isinstance(payload, dict):
        return 0
    result = check(payload)
    if result is not None:
        json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())

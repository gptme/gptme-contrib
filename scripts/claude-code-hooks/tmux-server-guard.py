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
  tmux accepts unambiguous prefixes such as ``kill-ser``), also behind
  wrappers (``timeout``, ``nice``, ``setsid``, ``stdbuf``, ``time``, ``watch``,
  ``xargs``, ``sudo``/``doas``, ``env``, ``command``, ``exec``, ...) and shell
  keywords (``then``, ``do``, ``!``).
* ``-L default``, or ``-S`` naming a ``.../default`` socket, ``$TMUX`` or the
  session's own ``$TMUX`` socket path: those still reach the user's server.
* ``pkill``/``killall`` with a ``tmux`` pattern that does not name a socket
  (``pkill tmux``, ``pkill -f tmux``, ``killall tmux``).

Allowed: anything that names its server, e.g. ``env -u TMUX tmux -L test
kill-server`` or ``tmux -S /tmp/x/sock kill-server``; all other tmux commands.

The command is tokenized with the sibling ``shell_tokens`` module. When it
uses syntax outside that model (redirections, ``$(...)``, subshells), a
regex fallback looks for the same two shapes, so a ``2>/dev/null`` does not
open a hole; heredoc bodies, ``#`` comments and quoted text without command
substitution are treated as data. It guards against mistakes, not a determined bypass:
tmux behind ``bash -c``/``sh -c``/``eval``, ``kill $(pgrep tmux)`` or
``tmux display -p '#{pid}' | xargs kill`` is out of scope.

The matcher, :func:`detect`, is a pure function of the command text, so other
runtimes (e.g. a gptme tool-confirm plugin) can reuse it.

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/tmux-server-guard.py"}]}]}}
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shell_tokens  # noqa: E402

# tmux global options that take an argument: [-c shell-command] [-f file]
# [-L socket-name] [-S socket-path] [-T features].
_TMUX_ARG_OPTS = frozenset("cfLST")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_KILL_SERVER_PREFIX = "kill-ser"  # shortest unambiguous prefix of kill-server

REASON = (
    "Blocked: this would kill the user's real tmux server (and every agent session in it). "
    "When $TMUX is set, tmux uses that socket over TMUX_TMPDIR, so only -L/-S select another server "
    "(and -L default, or -S .../default or $TMUX, still reach the user's own server). "
    "Name the scratch server explicitly: `env -u TMUX tmux -L <name> kill-server` or "
    "`env -u TMUX tmux -S <path> kill-server`, and kill helper processes by PID. "
    "If the user really wants their main server killed, ask them to do it."
)

# Programs that run their remaining arguments as a command:
# name -> (options that take a separate argument, positionals before the command).
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "env": (frozenset({"-u", "--unset", "-C", "--chdir"}), 0),
    "sudo": (
        frozenset(
            {
                "-u",
                "-g",
                "-h",
                "-p",
                "-C",
                "-D",
                "-R",
                "-T",
                "-U",
                "--user",
                "--group",
                "--host",
                "--prompt",
                "--close-from",
                "--chdir",
                "--role",
                "--command-timeout",
                "--other-user",
            }
        ),
        0,
    ),
    "doas": (frozenset({"-u", "-C"}), 0),
    "timeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "ionice": (frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"}), 0),
    "setsid": (frozenset(), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), 0),
    "time": (frozenset({"-f", "-o", "--format", "--output"}), 0),
    "watch": (frozenset({"-n", "--interval", "-q", "--equexit"}), 0),
    "xargs": (
        frozenset(
            {
                "-I",
                "-n",
                "-P",
                "-L",
                "-s",
                "-d",
                "-a",
                "-E",
                "--max-args",
                "--max-procs",
                "--max-lines",
                "--max-chars",
                "--delimiter",
                "--arg-file",
                "--eof",
            }
        ),
        0,
    ),
    "flock": (frozenset({"-w", "--timeout", "-E", "--conflict-exit-code"}), 1),
    "chronic": (frozenset(), 0),
    "unbuffer": (frozenset(), 0),
    "command": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "nohup": (frozenset(), 0),
    "builtin": (frozenset(), 0),
}
# Shell keywords that may precede a command in the same simple command.
_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{"})


def _strip_wrappers(argv: Sequence[str]) -> list[str]:
    """Drop leading assignments, shell keywords and command-running wrappers."""
    args = list(argv)
    while args:
        word = args[0]
        head = Path(word).name
        if _ASSIGNMENT_RE.match(word) or word in _KEYWORDS:
            args.pop(0)
            continue
        if head not in _WRAPPERS:
            break
        with_arg, positionals = _WRAPPERS[head]
        args.pop(0)
        while args and args[0].startswith("-") and args[0] != "-":
            opt = args.pop(0)
            if opt == "--":
                break
            if opt in with_arg and args:
                args.pop(0)
        if head == "env":
            while args and _ASSIGNMENT_RE.match(args[0]):
                args.pop(0)
        for _ in range(positionals):
            if args:
                args.pop(0)
    return args


def _socket_is_default(flag: str, value: str, tmux_env: str | None) -> bool:
    """True if ``-L value`` / ``-S value`` still selects the user's own server.

    The user's server is ``default`` and, inside tmux, the socket in ``$TMUX``:
    ``-L <its basename>`` and ``-S <its path>`` both reach it.
    """
    own = (tmux_env or "").split(",", 1)[0]
    if flag == "L":
        return value == "default" or (bool(own) and value == os.path.basename(own))
    if "$TMUX" in value or "${TMUX" in value:
        return True
    if value == "default" or value.endswith("/default"):
        return True
    return bool(own) and os.path.normpath(value) == os.path.normpath(own)


def _tmux_kills_default_server(
    args: Sequence[str], tmux_env: str | None = None
) -> bool:
    """*args* starts after ``tmux``. True for kill-server on the default server.

    tmux gives ``-S`` precedence over ``-L`` whatever their order, and a
    repeated flag's last value wins, so both are recorded and judged after parsing.
    """
    sockets: dict[str, str] = {}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        for j, ch in enumerate(tok[1:], start=1):
            if ch in _TMUX_ARG_OPTS:
                if j == len(tok) - 1:
                    i += 1  # argument is the next word
                    value = args[i] if i < len(args) else ""
                else:
                    value = tok[j + 1 :]
                if ch in "LS":
                    sockets[ch] = value
                break
        i += 1
    flag = "S" if "S" in sockets else "L" if "L" in sockets else None
    named_socket = flag is not None and not _socket_is_default(
        flag, sockets[flag], tmux_env
    )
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


def _pattern_targets_tmux(pattern: str, tmux_env: str | None = None) -> bool:
    """True if a pkill/pgrep pattern can match the user's tmux server.

    Any pattern mentioning tmux counts (``.*tmux.*`` too), unless it names a
    socket other than the user's own (``tmux -L gf-fixture``).
    """
    # "tmux" anywhere (``.*tmux.*``, ``/usr/bin/tmux``), but not as the start of
    # another name (``tmuxinator``).
    hit = re.search(r"tmux(?![\w-])", pattern)
    if not hit:
        return False
    # Only flags after "tmux" belong to it (``pkill -SIGTERM tmux`` names no socket).
    after = pattern[hit.start() :]
    named = re.search(r"(?:^|\s)-[A-Za-z0-9]*([LS])\s*(\S+)", after)
    if not named:
        return True
    return _socket_is_default(named.group(1), named.group(2), tmux_env)


def _pkill_targets_tmux(args: Sequence[str], tmux_env: str | None = None) -> bool:
    """*args* starts after ``pkill``/``killall``/``pgrep``."""
    return any(
        not a.startswith("-") and _pattern_targets_tmux(a, tmux_env) for a in args
    )


def _detect_argv(argv: Sequence[str], tmux_env: str | None = None) -> bool:
    args = _strip_wrappers(argv)
    if not args:
        return False
    head = Path(args[0]).name
    if head == "tmux":
        return _tmux_kills_default_server(args[1:], tmux_env)
    if head in ("pkill", "killall"):
        return _pkill_targets_tmux(args[1:], tmux_env)
    return False


def _pgrep_feeds_kill(commands: Sequence[Sequence[str]], tmux_env: str | None) -> bool:
    """``pgrep <tmux pattern> | xargs kill``: a pgrep for tmux next to a kill."""
    heads = [(_strip_wrappers(c) or [""]) for c in commands]
    pgrep = any(
        Path(h[0]).name == "pgrep" and _pkill_targets_tmux(h[1:], tmux_env)
        for h in heads
    )
    return pgrep and any(Path(h[0]).name == "kill" for h in heads)


# Fallback segments end at a shell separator; ``\\;`` is tmux's own command
# separator, not a shell one, so it may sit between ``tmux`` and ``kill-server``.
# They also end at ``$(`` and backticks, so an outer call's -L/-S can't vouch
# for a kill nested inside it.
_FALLBACK_SEGMENT_RE = re.compile(r"(?:\\;|(?!\$\()[^;&|\n`])+")
_FALLBACK_TMUX_RE = re.compile(r"\btmux\b")
_FALLBACK_KILL_SERVER_RE = re.compile(r"\bkill-ser(?:v(?:e(?:r)?)?)?\b")
_FALLBACK_PKILL_RE = re.compile(
    r"\b(?P<cmd>pkill|killall|pgrep)\b(?P<rest>[^;&|\n)`]*)"
)
_HEREDOC_OP_RE = re.compile(r"<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
# A header line that runs a shell (``bash <<EOF``, ``cat <<EOF | sh``) executes
# the body. ``ssh`` does not match: the shell name must start a word. The path
# prefix stops at separators so the scan stays linear.
_SHELL_WORD_RE = re.compile(
    r"(?:^|[\s|;&(\"'])(?:[^\s|;&()<>\"']*/)?"
    r"(?:bash|sh|zsh|dash|ksh|fish)(?=[\s|;&)<>\"']|$)"
)
_DATA_CHARS_RE = re.compile(r"[\s;&|<>()`]")
# After these a ``#`` starts a comment. ``<``/``>`` are left out on purpose:
# missing a comment only makes the scan stricter.
_WORD_BREAK_CHARS = frozenset(" \t\n;&|(")


def _header_feeds_shell(header: str) -> bool:
    """True if a heredoc header line hands its body to a shell.

    A header ending in ``|`` pipes the body into whatever follows the
    terminator line (``cat <<EOF |`` ... ``EOF`` / ``sh``), so it counts too.
    """
    return bool(_SHELL_WORD_RE.search(header)) or header.rstrip().endswith("|")


def _take_heredoc_bodies(
    command: str,
    i: int,
    pending: Sequence[tuple[str, bool, bool]],
    feeds_shell: bool,
    out: list[str],
) -> int:
    """Consume the bodies of *pending* heredocs starting at *i*; return the new index.

    A body is dropped only when its header line does not feed a shell and
    either the delimiter is quoted (``<<'EOF'``: the body is literal) or the
    unquoted body has no ``$(`` or backtick. Otherwise the whole body is kept
    verbatim, so nested or multi-line substitutions are seen. An unterminated
    heredoc keeps its body (fail closed).
    """
    n = len(command)
    for delim, strip_tabs, quoted in pending:
        body: list[str] = []
        terminated = False
        while i < n:
            end = command.find("\n", i)
            if end < 0:
                end = n
            line = command[i:end]
            i = end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delim:
                terminated = True
                break
            body.append(line)
        text = "\n".join(body)
        substitutes = not quoted and ("$(" in text or "`" in text)
        if body and (not terminated or feeds_shell or substitutes):
            out.append(text + "\n")
        if not terminated:
            return n
    return min(i, n)


def _neutralize_data(command: str, quotes: bool = True) -> str | None:
    """Blank out the parts of *command* that are data, in one left-to-right scan.

    * Single-quoted text, and double-quoted text without command substitution,
      becomes one opaque word: spaces and shell operators turn into ``_``, so
      ``-m "pkill tmux"`` matches nothing. Double-quoted text that runs a
      command substitution keeps its content.
    * ``#`` at the start of a word, outside quotes, starts a comment that runs
      to the end of the line; it is dropped.
    * Heredoc bodies that cannot run anything are dropped (see
      :func:`_take_heredoc_bodies`). Only a ``<<`` outside quotes and comments
      starts a heredoc, so a commit message that mentions ``bash <<EOF`` is
      just text.

    Backslash escapes outside quotes are kept (``\\;`` stays tmux's separator).
    Returns None when a quote is unbalanced, since the pairing of the other
    quotes cannot be trusted then. With ``quotes=False`` quote characters are
    ordinary text and no comment is dropped, only heredoc bodies (fail closed).
    """
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []  # (delimiter, strip_tabs, quoted)
    line_start = 0  # index into *out* where the current logical line begins
    word_start = True
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\n":
            out.append(ch)
            i += 1
            if pending:
                feeds_shell = _header_feeds_shell("".join(out[line_start:]))
                i = _take_heredoc_bodies(command, i, pending, feeds_shell, out)
                pending = []
            line_start = len(out)
            word_start = True
            continue
        if ch == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
            word_start = False
            continue
        if ch == "'" and quotes:
            end = command.find("'", i + 1)
            if end < 0:
                return None
            out.append(_DATA_CHARS_RE.sub("_", command[i + 1 : end]))
            i = end + 1
            word_start = False
            continue
        if ch == '"' and quotes:
            j = i + 1
            while j < n and command[j] != '"':
                j += 2 if command[j] == "\\" else 1
            if j >= n:
                return None
            body = command[i + 1 : j]
            active = "$(" in body or "`" in body
            out.append(body if active else _DATA_CHARS_RE.sub("_", body))
            i = j + 1
            word_start = False
            continue
        if ch == "#" and word_start and quotes:
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        if command.startswith("<<<", i):
            out.append("<<<")
            i += 3
            word_start = False
            continue
        m = _HEREDOC_OP_RE.match(command, i) if ch == "<" else None
        if m:
            pending.append((m.group(3), m.group(1) == "-", bool(m.group(2))))
            out.append(m.group(0))
            i = m.end()
            word_start = False
            continue
        out.append(ch)
        i += 1
        word_start = ch in _WORD_BREAK_CHARS
    return "".join(out)


def _fallback_socket_is_default(mid: str, tmux_env: str | None) -> bool:
    """*mid* is the text between ``tmux`` and ``kill-server``.

    True unless it names another server. Like the tokenized path, ``-S`` beats
    ``-L`` whatever their order and a repeated flag's last value wins.
    """
    sockets: dict[str, str] = {}
    words = mid.split()
    i = 0
    while i < len(words):
        word = words[i].lstrip("\"'")
        i += 1
        if not word.startswith("-") or word in ("-", "--"):
            continue
        for j, ch in enumerate(word[1:], start=1):
            if ch in _TMUX_ARG_OPTS:
                if j == len(word) - 1:
                    value = words[i] if i < len(words) else ""
                    i += 1
                else:
                    value = word[j + 1 :]
                if ch in "LS":
                    sockets[ch] = value.strip("\"'")
                break
            if not ch.isalnum():
                break
    flag = "S" if "S" in sockets else "L" if "L" in sockets else None
    return flag is None or _socket_is_default(flag, sockets[flag], tmux_env)


def _detect_fallback(command: str, tmux_env: str | None = None) -> bool:
    """Regex scan for commands the tokenizer cannot model.

    Heredoc bodies, comments and quoted text without command substitution are
    data, so prose that mentions the dangerous command (journals, commit
    messages) passes. Every search resumes where the last one stopped, so the
    scan is linear in the command length.
    """
    text = _neutralize_data(command)
    if text is None:
        text = _neutralize_data(command, quotes=False) or command
    for seg in _FALLBACK_SEGMENT_RE.finditer(text):
        segment = seg.group(0)
        pos = 0
        while True:
            t = _FALLBACK_TMUX_RE.search(segment, pos)
            if t is None:
                break
            k = _FALLBACK_KILL_SERVER_RE.search(segment, t.end())
            if k is None:
                break
            if _fallback_socket_is_default(segment[t.end() : k.start()], tmux_env):
                return True
            pos = k.end()
    has_kill = re.search(r"(?:^|[\s|;&(`])kill(?:\s|$)", text) is not None
    for m in _FALLBACK_PKILL_RE.finditer(text):
        if m.group("cmd") == "pgrep" and not has_kill:
            continue
        # Quoted patterns were flattened (spaces became _): undo that here.
        rest = m.group("rest").replace("_", " ")
        if _pattern_targets_tmux(rest, tmux_env):
            return True
    return False


def detect(command: str, tmux_env: str | None = None) -> str | None:
    """Return a deny reason if *command* would kill the default tmux server.

    *tmux_env* is the session's ``$TMUX`` value, if any; ``-S`` pointing at
    that socket counts as the default server.
    """
    if "tmux" not in command:
        return None
    try:
        commands = shell_tokens.split_commands(command)
    except shell_tokens.Unsupported:
        return REASON if _detect_fallback(command, tmux_env) else None
    argvs = [[w.value for w in words] for words in commands]
    if any(_detect_argv(argv, tmux_env) for argv in argvs):
        return REASON
    if _pgrep_feeds_kill(argvs, tmux_env):
        return REASON
    return None


def check(payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    reason = detect(command, os.environ.get("TMUX"))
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

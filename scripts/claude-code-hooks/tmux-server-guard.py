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
open a hole; heredoc bodies and quoted text without command substitution
are treated as data. It guards against mistakes, not a determined bypass:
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
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shell_tokens  # noqa: E402
from installed_gptme import find_gptme_util, gptme_env  # noqa: E402

# tmux global options that take an argument: [-c shell-command] [-f file]
# [-L socket-name] [-S socket-path] [-T features].
_TMUX_ARG_OPTS = frozenset("cfLST")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_KILL_SERVER_PREFIX = "kill-ser"  # shortest unambiguous prefix of kill-server
_TMUX_PATTERN_RE = re.compile(r"^\^?(?:\S*/)?tmux(?![\w-])")
_SOCKET_FLAG_RE = re.compile(r"(?:^|\s)-[A-Za-z0-9]*[LS]")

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


# ``\;`` is tmux's own command separator, not a shell one, so it may sit
# between ``tmux`` and ``kill-server``. The gap stops at ``$(`` and backticks,
# so an outer call's -L/-S can't vouch for a kill nested inside it.
_FALLBACK_TMUX_RE = re.compile(
    r"\btmux\b(?P<mid>(?:\\;|(?!\$\()[^;&|\n`])*?)\bkill-ser(?:v(?:e(?:r)?)?)?\b"
)
_FALLBACK_PKILL_RE = re.compile(
    r"\b(?P<cmd>pkill|killall|pgrep)\b(?P<rest>[^;&|\n)`]*)"
)
# ``default`` must end the socket name: ``default-x`` is another server.
_FALLBACK_DEFAULT_SOCKET_RE = re.compile(
    r"(?:^|\s)-[A-Za-z0-9]*L\s*[\"']?default(?![\w.-])"
    r"|(?:^|\s)-[A-Za-z0-9]*S\s*[\"']?"
    r"(?:\S*/default(?![\w.-])|\$\{?TMUX\b|default(?![\w.-]))"
)
_HEREDOC_START_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
# A header line that runs a shell (``bash <<EOF``, ``cat <<EOF | sh``) executes
# the body. ``ssh`` does not match: the shell name must start a word.
_SHELL_WORD_RE = re.compile(
    r"(?:^|[\s|;&(])(?:\S*/)?(?:bash|sh|zsh|dash|ksh|fish)(?=\s|$|[|;&)])"
)
_DATA_CHARS_RE = re.compile(r"[\s;&|<>()`]")


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies that cannot run anything; keep the rest whole.

    A body is dropped only when its header line does not feed a shell and
    either the delimiter is quoted (``<<'EOF'``: the body is literal) or the
    unquoted body has no ``$(`` or backtick. Otherwise the whole body stays in
    the scan, so nested or multi-line substitutions are seen. An unterminated
    heredoc keeps its body (fail closed).
    """
    out: list[str] = []
    # (delimiter, strip_tabs, quoted, header feeds a shell)
    pending: list[tuple[str, bool, bool, bool]] = []
    body: list[str] = []
    for line in command.split("\n"):
        if pending:
            delim, strip_tabs, quoted, feeds_shell = pending[0]
            if (line.lstrip("\t") if strip_tabs else line) != delim:
                body.append(line)
                continue
            text = "\n".join(body)
            substitutes = not quoted and ("$(" in text or "`" in text)
            if feeds_shell or substitutes:
                out.extend(body)
            body = []
            pending.pop(0)
            continue
        out.append(line)
        feeds_shell = bool(_SHELL_WORD_RE.search(line))
        for m in _HEREDOC_START_RE.finditer(line):
            pending.append(
                (m.group(3), m.group(1) == "-", bool(m.group(2)), feeds_shell)
            )
    out.extend(body)  # unterminated heredoc
    return "\n".join(out)


def _flatten_quotes(command: str) -> str | None:
    """Turn quoted data into single opaque words, in one left-to-right scan.

    Single-quoted text, and double-quoted text without command substitution,
    is data: its spaces and shell operators become ``_``, so ``-m "pkill tmux"``
    reads as one word and matches nothing. Double-quoted text that runs a
    command substitution keeps its content. Backslash escapes outside quotes
    are kept (``\\;`` stays tmux's separator). Returns None when a quote is
    unbalanced, so the caller scans the raw text instead (fail closed).
    """
    out: list[str] = []
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
        elif ch == "'":
            end = command.find("'", i + 1)
            if end < 0:
                return None
            out.append(_DATA_CHARS_RE.sub("_", command[i + 1 : end]))
            i = end + 1
        elif ch == '"':
            j = i + 1
            while j < n and command[j] != '"':
                j += 2 if command[j] == "\\" else 1
            if j >= n:
                return None
            body = command[i + 1 : j]
            active = "$(" in body or "`" in body
            out.append(body if active else _DATA_CHARS_RE.sub("_", body))
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _detect_fallback(command: str, tmux_env: str | None = None) -> bool:
    """Regex scan for commands the tokenizer cannot model.

    Heredoc bodies and quoted text without command substitution are data, so
    prose that mentions the dangerous command (journals, commit messages) passes.
    """
    stripped = _strip_heredoc_bodies(command)
    text = _flatten_quotes(stripped)
    if text is None:
        text = stripped
    for m in _FALLBACK_TMUX_RE.finditer(text):
        mid = m.group("mid")
        if not _SOCKET_FLAG_RE.search(mid) or _FALLBACK_DEFAULT_SOCKET_RE.search(mid):
            return True
        own = (tmux_env or "").split(",", 1)[0]
        if own and (
            re.search(r"(?:^|\s)-[A-Za-z0-9]*S\s*" + re.escape(own) + r"(?:\s|$)", mid)
            or re.search(
                r"(?:^|\s)-[A-Za-z0-9]*L\s*"
                + re.escape(os.path.basename(own))
                + r"(?:\s|$)",
                mid,
            )
        ):
            return True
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


def _delegate_to_gptme_util(raw: str, cwd: object) -> str | None:
    """Delegate to ``gptme-util guard check --format claude --only tmux-server``.

    Returns the subprocess stdout when ``gptme-util`` exits 0, or ``None`` on
    any failure (missing binary, pre-0.41 gptme without ``guard``, or unknown
    rule exit 1) so the caller falls back to the local check instead of letting
    a non-zero exit (e.g. exit 2) be read as a hook block.
    """
    exe = find_gptme_util(cwd)
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "guard", "check", "--format", "claude", "--only", "tmux-server"],
            input=raw,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=gptme_env(),
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return 0  # never break the Bash tool on malformed hook input
    if not isinstance(payload, dict):
        return 0
    delegated = _delegate_to_gptme_util(raw, payload.get("cwd"))
    if delegated is not None:
        if delegated:
            sys.stdout.write(delegated)
        return 0
    result = check(payload)
    if result is not None:
        json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())

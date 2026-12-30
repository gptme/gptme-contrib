"""Count parent-side agent launch attempts that disable trajectory persistence.

Reads parent session tool calls (shell, watch, SSH, and common wrappers) to
measure identifiable agent launches with persistence-disabling flags such as
``codex exec --ephemeral`` and ``claude --no-session-persistence``.

Measuring only: nothing here blocks launches or feeds a reward/bandit.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, replace
from typing import Any

from gptme_sessions.transcript import NormalizedMessage

# Shell / command execution tool names across harnesses (lowercased).
_SHELL_TOOLS = frozenset(
    {
        "bash",
        "shell",
        "run_command",
        "exec_command",
        "shell_command",
        "terminal",
        "run_shell_command",
        "sh",
        "zsh",
        "cmd",
        "command",
    }
)

# gptme's native `watch` tool takes "<verb> <command> [--opt value]" as its
# content. Only these verbs run a command; list/cancel/wait/timer/tmux do not.
_WATCH_COMMAND_VERBS = frozenset({"run", "until", "stream"})
_WATCH_OPTS = frozenset({"every", "timeout", "pattern", "stable"})

# Verified persistence-disabling flags per target agent CLI.
# Only flags verified against the target CLI's own help/docs belong here.
_PERSISTENCE_DISABLED_FLAGS: dict[str, frozenset[str]] = {
    "codex": frozenset({"--ephemeral"}),
    "claude": frozenset({"--no-session-persistence"}),
    "gptme": frozenset(),
}

# Non-launch subcommands per target agent CLI (e.g. help, login, status, logs).
_NON_LAUNCH_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "codex": frozenset({"help", "login", "logout", "mcp", "completion", "features"}),
    "claude": frozenset(
        {
            "help",
            "doctor",
            "config",
            "mcp",
            "update",
            "install",
            "setup-token",
            "auth",
            "attach",
            "logs",
            "stop",
            "kill",
            "rm",
            "respawn",
        }
    ),
    "gptme": frozenset({"help", "search", "snapshot", "sessions", "tools", "models"}),
}

_HELP_OR_VERSION = frozenset({"-h", "--help", "-V", "--version", "-v"})
# gptme's -v is --verbose, a real launch; only the others use it for --version.
_HELP_OR_VERSION_BY_TARGET = {"gptme": _HELP_OR_VERSION - {"-v"}}

# npm package names whose basename differs from the CLI target.
_PACKAGE_ALIASES = {"claude-code": "claude"}

# Simple prefix wrappers that take no positional command-string argument.
_SIMPLE_WRAPPERS = frozenset({"time", "command", "exec", "nohup", "setsid"})

# SSH options that consume a separate argument token.
_SSH_ARG_OPTS = frozenset(
    {
        "-B",
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(
    r"<<(-)?[ \t]*(['\"]?)(\w+)\2[^\n]*\n(.*?)(?:^(?(1)\t*)\3(?=\n|\Z)|\Z)",
    re.DOTALL | re.MULTILINE,
)
_BAD_EXIT = re.compile(r"(?i)(?:(?:command |process )?exit(?:ed with)? code:? )[1-9]\d*\.?")
_BAD_JOB = re.compile(r"(?m)^\*\*Job #\d+\*\* - Finished \(exit code: [1-9]\d*\)")
# gptme's watch tool returns "Armed watch wN (kind): ..." when the probe is
# scheduled. That is not execution. Execution evidence is a later
# "Watch wN fired:" / "Watch wN (kind) fired:" system message.
_ARMED_WATCH = re.compile(r"(?i)^Armed watch (\S+)")
_FIRED_WATCH = re.compile(r"(?i)^Watch (\S+)(?:\s+\([^)]+\))? fired:")
_MAX_EVIDENCE = 50
_CONDITIONAL_KEYWORDS = ("then", "else", "elif", "do")
_MAX_UNWRAP_DEPTH = 6


@dataclass(frozen=True)
class _ParsedLaunch:
    target: str
    subcommand: str | None
    flags: tuple[str, ...]
    via: tuple[str, ...]
    # Sits behind &&, || or a then/else/do keyword: the parent call's result
    # cannot tell whether this launch ran.
    conditional: bool = False


def _command_text(m: NormalizedMessage) -> str:
    i = m.tool_input
    if isinstance(i, dict):
        for k in ("command", "cmd", "CommandLine", "code", "script", "input", "raw"):
            v = i.get(k)
            if isinstance(v, str):
                return v.replace("\\n", "\n").replace('\\"', '"') if k == "raw" else v
            if isinstance(v, list):
                return " ".join(map(str, v))
        return ""
    return i if isinstance(i, str) else ""


def _watch_command(m: NormalizedMessage) -> str:
    """The command a native gptme `watch run|until|stream` call executes, else "".

    `watch cancel/list/wait/timer/tmux` and quoted examples return "".
    """
    i = m.tool_input
    if isinstance(i, dict):
        raw = next((i[k] for k in ("content", "args", "command") if isinstance(i.get(k), str)), "")
    else:
        raw = i if isinstance(i, str) else ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return ""
    if not tokens or tokens[0] not in _WATCH_COMMAND_VERBS:
        return ""
    rest: list[str] = []
    k = 1
    while k < len(tokens):
        t = tokens[k]
        if t.startswith("--") and t[2:].split("=", 1)[0] in _WATCH_OPTS:
            k += 1 if "=" in t else 2
            continue
        rest.append(t)
        k += 1
    # Quoted operators stay quoted: gptme's watch runner rejects a bare `&&`, so
    # `run cd /tmp && codex ...` never launches anything and must not count.
    return rest[0] if len(rest) == 1 else shlex.join(rest)


def _reads_shell_stdin(tokens: list[str], depth: int = 0) -> bool:
    """Recognize a shell executable reading stdin, not a shell-named argument.

    Conservatively support direct shells, simple prefixes and SSH. Script files
    and ``-c`` commands consume stdin as data, not as the script itself.
    """
    if not tokens or depth > _MAX_UNWRAP_DEPTH:
        return False
    if _ENV_ASSIGN.match(tokens[0]) or _basename(tokens[0]) in _SIMPLE_WRAPPERS:
        return _reads_shell_stdin(tokens[1:], depth + 1)
    base = _basename(tokens[0])
    if base == "env":
        i = 1
        while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
            i += 2 if tokens[i] in ("-u", "--unset", "-C", "--chdir") else 1
        return _reads_shell_stdin(tokens[i:], depth + 1)
    if base == "ssh":
        i = 1
        while i < len(tokens) and tokens[i].startswith("-"):
            i += 2 if tokens[i] in _SSH_ARG_OPTS else 1
        # ssh joins its command arguments for the remote shell.
        remote = " ".join(tokens[i + 1 :])
        return _reads_shell_stdin(_tokenize(remote), depth + 1)
    if base not in ("bash", "sh", "zsh", "dash"):
        return False
    stdin_mode = False
    for i, token in enumerate(tokens[1:], 1):
        if token == "--":
            return stdin_mode or i == len(tokens) - 1
        if not token.startswith("-"):
            return stdin_mode
        if not token.startswith("--"):
            if "c" in token[1:]:
                return False
            stdin_mode = stdin_mode or "s" in token[1:]
        else:
            # Unknown long options may consume an operand: do not guess.
            return False
    return True


def _without_heredocs(s: str) -> str:
    """Drop heredoc bodies (examples, issue text) but keep those fed to a shell.

    ``ssh host 'bash -s' <<EOF`` and ``bash <<EOF`` run their body as commands.
    """

    def repl(m: re.Match[str]) -> str:
        line = s[s.rfind("\n", 0, m.start()) + 1 : m.start()]
        segments = _split_segments(line)
        body = m.group(4)
        if m.group(1):  # <<- strips tabs, never arbitrary leading spaces.
            body = re.sub(r"(?m)^\t+", "", body)
        if segments and _reads_shell_stdin(_tokenize(segments[-1][0])):
            return "\n" + body + "\n"
        if not m.group(2):
            # Unquoted delimiters expand substitutions even for cat/tee. Keep
            # those in the header's segment so its conditional status survives;
            # literal commands and quotes in the heredoc body remain data.
            substitutions = _double_quoted_substitutions(body, heredoc=True)
            return " " + " ".join(f'"$({inner})"' for inner in substitutions) + "\n"
        return "\n"

    return _HEREDOC.sub(repl, s)


def _reports_failure(body: str) -> bool:
    lines = body.strip().splitlines()
    return bool(
        lines
        and (
            any(_BAD_EXIT.fullmatch(line.strip()) for line in (lines[0], lines[-1]))
            or _BAD_JOB.search(body[:1500])
        )
    )


def _armed_watch_id(body: str) -> str | None:
    m = _ARMED_WATCH.match(body.strip())
    return m.group(1) if m else None


def _fired_watch_ids(messages: list[NormalizedMessage]) -> set[str]:
    ids: set[str] = set()
    for m in messages:
        if m.role not in ("system", "tool_result"):
            continue
        body = str(m.tool_result or m.content or "")
        fm = _FIRED_WATCH.match(body.strip())
        if fm:
            ids.add(fm.group(1))
    return ids


def _result_confirms_execution(body: str, is_error: bool) -> bool:
    """True when a paired result is evidence the launch actually ran.

    An Armed watch result only means the probe was scheduled. Missing,
    errored, or failure-exit results are attempts.
    """
    if is_error or _reports_failure(body) or _armed_watch_id(body) is not None:
        return False
    return True


def _function_body_end(cmd: str, start: int, opening: str) -> int:
    """Skip a function body, respecting quotes, comments and literal braces."""
    closing = "}" if opening == "{" else ")"
    level = 1
    single = double = escaped = False
    i = start
    while i < len(cmd):
        ch = cmd[i]
        if escaped:
            escaped = False
        elif ch == "\\" and not single:
            escaped = True
        elif ch == "'" and not double:
            single = not single
        elif ch == '"' and not single:
            double = not double
        elif not single and not double:
            if ch == "#" and (i == 0 or cmd[i - 1].isspace()):
                while i < len(cmd) and cmd[i] != "\n":
                    i += 1
                continue
            # Braces are shell reserved words only as complete words. A literal
            # ``echo foo}`` or ``${name}`` must not end the function body.
            boundary = opening == "(" or (
                (i == 0 or cmd[i - 1].isspace() or cmd[i - 1] in ";&|()")
                and (i + 1 == len(cmd) or cmd[i + 1].isspace() or cmd[i + 1] in ";&|()")
            )
            if boundary and ch == opening:
                level += 1
            elif boundary and ch == closing:
                level -= 1
                if level == 0:
                    return i + 1
        i += 1
    return len(cmd)


def _split_segments(cmd: str) -> list[tuple[str, bool]]:
    """Split a shell command on unquoted separators (; && || | & \\n ( ) `).

    Each segment carries whether the shell may have skipped it, which the call's
    exit status cannot reveal (``true || codex exec``). That holds for a segment
    after ``||``, and for one after ``&&`` unless the whole command is a plain
    ``a && b`` chain: there a successful exit means every operand ran
    (``cd repo && codex exec ...``). ``;``, newline, ``&`` and parentheses start
    a new list.
    """
    # (text, after_or, after_and, list_id, in_group)
    raw: list[tuple[str, bool, bool, int, bool]] = []
    or_lists: set[int] = set()
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    hard = False  # inherited from an enclosing || group, or an earlier || here
    soft = False  # the previous operator was &&
    base = False  # `hard` value a new list inside the current ( ) starts from
    list_id = 0
    stack: list[tuple[bool, bool]] = []
    compound: list[str] = []
    i = 0
    n = len(cmd)

    def flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            words = _tokenize(seg)
            # Compound bodies can span many list segments. A successful shell
            # exit does not establish that any particular branch/iteration ran.
            while words and words[0] in ("then", "else", "do", "{", "}"):
                words = words[1:]
            first = words[0] if words else ""
            if compound and first == compound[-1]:
                compound.pop()
            elif first in ("if", "for", "while", "until", "select"):
                compound.append("fi" if first == "if" else "done")
            raw.append((seg, hard or bool(compound), soft, list_id, bool(stack)))
        buf.clear()

    while i < n:
        # A definition stores its body; no command within it runs here. Leave
        # function invocation tracing to the same opaque-script blind spot as
        # external wrapper scripts.
        if not in_single and not in_double and not escaped and all(c.isspace() for c in buf):
            definition = re.match(
                r"(?:(?:function\s+)?[A-Za-z_]\w*\s*\(\s*\)|function\s+[A-Za-z_]\w*)\s*([({])",
                cmd[i:],
            )
            if definition:
                i = _function_body_end(cmd, i + definition.end(), definition.group(1))
                continue
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch == "#" and (not buf or buf[-1].isspace()):
                # A shell comment runs to end of line; separators inside it
                # (`cd repo  # usage: cd repo && codex exec --ephemeral x`)
                # must not start new segments.
                while i < n and cmd[i] != "\n":
                    i += 1
                continue
            if ch in (";", "\n"):
                flush()
                hard, soft = base, False
                list_id += 1
                i += 1
                continue
            if ch == "`":
                flush()
                i += 1
                continue
            if ch == "(":
                flush()
                stack.append((base, hard))
                base = hard
                soft = False
                list_id += 1
                i += 1
                continue
            if ch == ")":
                flush()
                if stack:
                    base, hard = stack.pop()
                soft = False
                list_id += 1
                i += 1
                continue
            if ch in ("&", "|"):
                # Keep redirections like 2>&1 or >&2 intact.
                if ch == "&" and buf and buf[-1] in (">", "<"):
                    buf.append(ch)
                    i += 1
                    continue
                flush()
                if i + 1 < n and cmd[i + 1] == ch:
                    if ch == "|":
                        hard, soft = True, False
                        or_lists.add(list_id)
                    else:
                        soft = True
                    i += 2
                else:
                    if ch == "&":  # background: next command is a new list
                        hard, soft = base, False
                        list_id += 1
                    i += 1
                continue
        buf.append(ch)
        i += 1
    flush()

    last_list = raw[-1][3] if raw else 0
    return [
        (
            text,
            after_or or (after_and and (lid in or_lists or lid != last_list or in_group)),
        )
        for text, after_or, after_and, lid, in_group in raw
    ]


def _tokenize(segment: str) -> list[str]:
    try:
        # _split_segments already removes comments at shell word boundaries.
        # shlex's comments=True would also discard literal hashes in arguments.
        return shlex.split(segment, comments=False)
    except ValueError:
        # Unbalanced quotes: fall back to whitespace split so we don't crash.
        return segment.split()


def _basename(token: str) -> str:
    return os.path.basename(token)


def _double_quoted_substitutions(cmd: str, *, heredoc: bool = False) -> list[str]:
    """Substitutions executed inside double quotes or an unquoted heredoc body."""
    out: list[str] = []
    in_single = escaped = False
    in_double = heredoc
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if escaped:
            escaped = False
        elif ch == "\\" and not in_single:
            escaped = True
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single and not heredoc:
            in_double = not in_double
        elif in_double and ch == "`":
            j = i + 1
            while j < len(cmd):
                if cmd[j] == "\\":
                    j += 2
                    continue
                if cmd[j] == "`":
                    out.append(cmd[i + 1 : j])
                    i = j
                    break
                j += 1
        elif in_double and cmd.startswith("$(", i):
            depth, j = 1, i + 2
            while j < len(cmd) and depth:
                depth += {"(": 1, ")": -1}.get(cmd[j], 0)
                j += 1
            if depth == 0:
                out.append(cmd[i + 2 : j - 1])
                i = j - 1
        i += 1
    return out


def _extract_from_command(cmd: str, via: tuple[str, ...], depth: int = 0) -> list[_ParsedLaunch]:
    if depth > _MAX_UNWRAP_DEPTH or not cmd.strip():
        return []
    found: list[_ParsedLaunch] = []
    cmd = _without_heredocs(cmd)
    for segment, conditional in _split_segments(cmd):
        tokens = _tokenize(segment)
        if not tokens:
            continue
        conditional = conditional or tokens[0] in _CONDITIONAL_KEYWORDS
        launches = []
        for inner in _double_quoted_substitutions(segment):
            launches.extend(_extract_from_command(inner, via, depth + 1))
        launches.extend(_extract_from_tokens(tokens, via, depth))
        for launch in launches:
            found.append(replace(launch, conditional=True) if conditional else launch)
    return found


def _extract_from_tokens(
    tokens: list[str], via: tuple[str, ...], depth: int
) -> list[_ParsedLaunch]:
    if depth > _MAX_UNWRAP_DEPTH or not tokens:
        return []

    i = 0
    cur_via = list(via)
    while i < len(tokens):
        tok = tokens[i]
        # Skip leading shell keywords or env assignments.
        if tok in ("if", "then", "else", "elif", "do", "!", "{", "}") or _ENV_ASSIGN.match(tok):
            i += 1
            continue

        base = _basename(tok)

        if base in _SIMPLE_WRAPPERS:
            i += 1
            continue

        if base == "env":
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
                if tokens[i] in ("-u", "--unset", "-C", "--chdir") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "sudo":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-u", "-g", "-C", "-h", "-p") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "nice":
            i += 1
            if i < len(tokens) and tokens[i] in ("-n", "--adjustment"):
                i += 2
            elif i < len(tokens) and re.fullmatch(r"-\d+", tokens[i]):
                i += 1
            continue

        if base == "ionice":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-c", "-n", "-p") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "timeout":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-k", "-s", "--kill-after", "--signal") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            if i < len(tokens):
                i += 1  # duration argument
            continue

        if base == "stdbuf":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-i", "-o", "-e") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "xvfb-run":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-n", "-f", "-e", "-s", "-w") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "uv" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            i += 2
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in (
                    "--package",
                    "--directory",
                    "--project",
                    "--python",
                    "--with",
                    "-p",
                    "-w",
                ) and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "npx":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-p", "--package") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        # Wrappers that carry a nested command string or argv.
        if base == "watch":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-n", "--interval", "-d", "--differences") and i + 1 < len(tokens):
                    if tokens[i] in ("-n", "--interval"):
                        i += 2
                    else:
                        i += 1
                else:
                    i += 1
            rem = tokens[i:]
            if rem and rem[0] in _WATCH_COMMAND_VERBS:
                rem = rem[1:]
            elif rem and rem[0] in ("cancel", "list", "wait", "timer", "tmux"):
                return []
            next_via = (*cur_via, "watch")
            if len(rem) == 1:
                return _extract_from_command(rem[0], next_via, depth + 1)
            return _extract_from_tokens(rem, next_via, depth + 1)

        if base == "ssh":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in _SSH_ARG_OPTS and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            if i < len(tokens):
                i += 1  # destination [user@]host
            rem = tokens[i:]
            if not rem:
                return []
            next_via = (*cur_via, "ssh")
            if len(rem) == 1:
                return _extract_from_command(rem[0], next_via, depth + 1)
            return _extract_from_command(" ".join(rem), next_via, depth + 1)

        if base in ("bash", "sh", "zsh", "dash"):
            j = i + 1
            cmd_arg: str | None = None
            while j < len(tokens):
                t = tokens[j]
                if t == "--":
                    break
                if t.startswith("-") and "c" in t[1:] and not t.startswith("--"):
                    if j + 1 < len(tokens):
                        cmd_arg = tokens[j + 1]
                    break
                if t.startswith("-"):
                    j += 1
                    continue
                break
            if cmd_arg is not None:
                return _extract_from_command(cmd_arg, (*cur_via, f"{base}-c"), depth + 1)
            return []

        if base == "systemd-run":
            i += 1
            while i < len(tokens):
                if tokens[i] == "--":
                    i += 1
                    break
                if tokens[i].startswith("-"):
                    if tokens[i] in (
                        "-p",
                        "-u",
                        "--unit",
                        "--property",
                        "--working-directory",
                    ) and i + 1 < len(tokens):
                        i += 2
                    else:
                        i += 1
                    continue
                break
            return _extract_from_tokens(tokens[i:], (*cur_via, "systemd-run"), depth + 1)

        if base == "tmux" and i + 1 < len(tokens) and tokens[i + 1] in ("new-session", "new"):
            j = i + 2
            while j < len(tokens) and tokens[j].startswith("-"):
                if tokens[j] in ("-s", "-n", "-c", "-t", "-x", "-y", "-e") and j + 1 < len(tokens):
                    j += 2
                else:
                    j += 1
            rem = tokens[j:]
            if not rem:
                return []
            next_via = (*cur_via, "tmux")
            if len(rem) == 1:
                return _extract_from_command(rem[0], next_via, depth + 1)
            return _extract_from_tokens(rem, next_via, depth + 1)

        # python3 -m gptme ...
        if re.fullmatch(r"python3?(?:\.\d+)?", base):
            j = i + 1
            while j < len(tokens) and tokens[j].startswith("-") and tokens[j] != "-m":
                j += 1
            if j + 1 < len(tokens) and tokens[j] == "-m" and tokens[j + 1] == "gptme":
                return _classify_target("gptme", tokens[j + 2 :], (*cur_via, "python-m"))
            return []

        # Direct target agent CLI (also an npx package spec such as
        # @anthropic-ai/claude-code@latest).
        pkg = re.sub(r"(?<=.)@[^/@]+$", "", base)
        target = _PACKAGE_ALIASES.get(pkg, pkg)
        if target in _PERSISTENCE_DISABLED_FLAGS:
            return _classify_target(target, tokens[i + 1 :], tuple(cur_via))

        # Any other executable (grep, rg, echo, gh, git, pytest, etc.): not an agent launch.
        return []

    return []


def _classify_target(target: str, args: list[str], via: tuple[str, ...]) -> list[_ParsedLaunch]:
    # Help or version invocations are never agent launches.
    help_tokens = _HELP_OR_VERSION_BY_TARGET.get(target, _HELP_OR_VERSION)
    for tok in args:
        if tok == "--":
            break
        if tok in help_tokens:
            return []

    # Find first positional subcommand (if any) before '--'.
    subcommand: str | None = None
    # `claude -p help`: after -p/--print the positional is the prompt.
    prompt_mode = False
    for tok in args:
        if tok == "--":
            break
        if target == "claude" and tok in ("-p", "--print"):
            prompt_mode = True
        if not tok.startswith("-"):
            subcommand = None if prompt_mode else tok
            break

    if subcommand in _NON_LAUNCH_SUBCOMMANDS.get(target, ()):
        return []

    # Match verified persistence-disabling flags as exact option tokens before '--'.
    flag_set = _PERSISTENCE_DISABLED_FLAGS[target]
    matched_flags: list[str] = []
    for tok in args:
        if tok == "--":
            break
        if tok in flag_set and tok not in matched_flags:
            matched_flags.append(tok)

    # Keep only known launch subcommands (e.g. "exec") in redacted evidence,
    # never arbitrary positional prompts.
    safe_subcommand = subcommand if (target == "codex" and subcommand == "exec") else None
    safe_via = via if via else ("direct",)
    return [
        _ParsedLaunch(
            target=target,
            subcommand=safe_subcommand,
            flags=tuple(sorted(matched_flags)),
            via=safe_via,
        )
    ]


def ephemeral_launches(messages: list[NormalizedMessage], harness: str) -> dict[str, Any]:
    """Count observable and persistence-disabled agent launches from parent tool calls.

    Separates attempts from confirmed execution (paired non-error ``tool_result``
    that is not an Armed-watch receipt; a later ``Watch … fired`` event counts),
    distinguishes the launching ``harness`` from the launched ``target``,
    deduplicates repeated observations of a single launch, and returns redacted
    audit evidence without raw argv or private prompts.
    """
    fired_ids = _fired_watch_ids(messages)
    # Map tool_call_id -> confirmed execution bool from paired tool_result.
    results: dict[str, bool] = {}
    armed_by_call: dict[str, str] = {}
    for m in messages:
        if m.role == "tool_result" and m.tool_call_id:
            body = str(m.tool_result or m.content or "")
            armed_id = _armed_watch_id(body)
            if armed_id:
                armed_by_call[m.tool_call_id] = armed_id
            results[m.tool_call_id] = _result_confirms_execution(body, m.is_error)

    seen_call_ids: set[str] = set()
    call_index = 0
    observable_launches = 0
    confirmed_launches = 0
    ephemeral_count = 0
    ephemeral_confirmed = 0
    targets: dict[str, int] = {}
    observable_targets: dict[str, int] = {}
    evidence: list[dict[str, Any]] = []

    for m in messages:
        if m.role != "assistant" or not m.tool_name:
            continue
        call_index += 1
        tool = m.tool_name.lower()
        if tool != "watch" and tool not in _SHELL_TOOLS:
            continue
        if m.tool_call_id:
            if m.tool_call_id in seen_call_ids:
                continue
            seen_call_ids.add(m.tool_call_id)

        cmd = _watch_command(m) if tool == "watch" else _command_text(m)
        if not cmd:
            continue
        launches = _extract_from_command(cmd, via=())
        if not launches:
            continue

        call_confirmed = results.get(m.tool_call_id or "", False)
        if not call_confirmed and m.tool_call_id:
            watch_id = armed_by_call.get(m.tool_call_id)
            if watch_id and watch_id in fired_ids:
                call_confirmed = True
        for launch in launches:
            # A conditional launch is observable but never confirmed: the call's
            # result says the shell succeeded, not that this branch ran.
            confirmed = call_confirmed and not launch.conditional
            observable_launches += 1
            observable_targets[launch.target] = observable_targets.get(launch.target, 0) + 1
            if confirmed:
                confirmed_launches += 1
            if launch.flags:
                ephemeral_count += 1
                targets[launch.target] = targets.get(launch.target, 0) + 1
                if confirmed:
                    ephemeral_confirmed += 1
                if len(evidence) < _MAX_EVIDENCE:
                    evidence.append(
                        {
                            "target": launch.target,
                            "subcommand": launch.subcommand,
                            "flags": list(launch.flags),
                            "via": list(launch.via),
                            "tool": m.tool_name,
                            "confirmed": confirmed,
                            "conditional": launch.conditional,
                            "call_index": call_index,
                        }
                    )

    return {
        "count": ephemeral_count,
        "confirmed": ephemeral_confirmed,
        "observable_launches": observable_launches,
        "confirmed_launches": confirmed_launches,
        "launching_harness": harness,
        "targets": targets,
        "observable_targets": observable_targets,
        "evidence": evidence,
    }

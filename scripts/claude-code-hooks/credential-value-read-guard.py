#!/usr/bin/env python3
"""Refuse Bash calls that print credential values into the conversation.

This content-aware mistake guard preserves loading, names/counts output and
captured reads. It checks ordinary credential-file readers, matching glob and
shallow recursive searches, xtrace and environment dumps. Unsupported shell
syntax is not itself a refusal. It never executes inspected command text.

Recursive discovery covers credential files in the root and one child level;
it does not walk an entire workspace or maintain a per-host index. This is not
a sandbox. Dynamic programs, unknown readers and deeper unnamed files remain
outside this bounded check. Reasons never echo command text or file contents.
"""

from __future__ import annotations

import fnmatch
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_READ_OVERRIDE_RE = re.compile(r"^AGENT_ALLOW_CREDENTIAL_READ=1$")
_XTRACE_OVERRIDE_RE = re.compile(r"^AGENT_ALLOW_XTRACE=1$")
_CRED_FILE_RE = re.compile(
    r"(?<![*\w])(?:\.env(?![\w.])"
    r"|\.env(?=\.)(?!(?:\.[\w-]+)*\.(?:example|sample|template|dist)(?![\w.-]))"
    r"|config\.local\.toml\b)"
)
_READERS = {
    "cat", "tac", "head", "tail", "less", "more", "most", "sed", "awk", "gawk",
    "mawk", "nawk", "grep", "egrep", "fgrep", "rg", "ag", "ack", "bat", "batcat",
    "nl", "cut", "sort", "uniq", "paste", "strings", "xxd", "od", "hexdump",
    "base64", "fold", "fmt", "column", "diff", "cmp", "comm", "join", "pr", "rev",
    "jq", "yq", "dd", "tee",
}  # fmt: skip
READ_REASON = (
    "Blocked: this prints credential values from .env / config.local.toml into "
    "the conversation. Print names or counts, source the file to load it, or "
    "prefix AGENT_ALLOW_CREDENTIAL_READ=1 for a deliberate scoped read."
)
_XTRACE_REASON = (
    "Blocked: xtrace prints expanded values, including credentials. Use targeted "
    "nonsecret diagnostics, or prefix AGENT_ALLOW_XTRACE=1 on a secret-free command."
)
_ENV_DUMP_REASON = (
    "Blocked: this prints the process environment into the conversation. List "
    "names with compgen -e, or print a named nonsecret variable."
)


def _is_cred_path(path: str) -> bool:
    return bool(_CRED_FILE_RE.search("/" + os.path.basename(path)))


# Both looks at a command ask for the same folders, and /tmp can hold thousands, so
# the answers are kept until the next command.
def _negation(pattern: str) -> str:
    """fnmatch only knows ``[!x]``; shells, rg and grep also take ``[^x]``."""
    return pattern.replace("[^", "[!")


def _fnmatch(name: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(name, _negation(pattern))


@functools.cache
def _globbed(pattern: str) -> tuple[str, ...]:
    return tuple(glob.glob(_negation(pattern)))


@functools.cache
def _recursive_candidates(directory: str) -> tuple[str, ...]:
    """Credential files in a folder and in the folders directly below it."""
    folders = [directory]
    try:
        with os.scandir(directory) as entries:
            folders += [entry.path for entry in entries if entry.is_dir()]
    except OSError:
        return ()
    found: list[str] = []
    for folder in folders:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        found += [
            os.path.join(folder, name)
            for name in names
            if name.startswith(".env") or name == "config.local.toml"
        ]
    return tuple(p for p in found if os.path.isfile(p) and _is_cred_path(p))


_SHELL_XTRACE_RE = re.compile(
    r"(?<![\w.\-])(?:ba|z|da|k)?sh(?:\s+--?[\w-]+)*?"
    r"\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)

_SET_XTRACE_RE = re.compile(
    r"(?<![\w.\-])set\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)

_XTRACEFD_RE = re.compile(r"\bBASH_XTRACEFD\b")

_NAMES_ONLY_SED_RE = re.compile(r"s([/|#])=\.\*\1[^&\\;\n/|#]*\1g?")

# Output that a later pipeline stage never sees.
_TO_TERMINAL_RE = re.compile(
    r"(?<!\d)1?>\s*&\s*2\b|(?<!\d)1?>{1,2}\s*/dev/(?:stderr|tty|fd/2)\b"
)

_GREP_COMMANDS = {"grep", "egrep", "fgrep", "rg"}

_NAME_PATTERN_RE = re.compile(r"^\^[A-Za-z0-9_\[\]+*?\-]*=?$")

_CAPTURE_PREFIX_RE = re.compile(
    r"\s*(?:(?:if|elif|while|until|then|else|do|time|!|\{|export|local|readonly"
    r"|declare|typeset)(?=[\s(])\s*|\(\s*|-\w+\s+)*"
)

_ASSIGNMENT_RE = re.compile(r"\s*[A-Za-z_]\w*(?:\[[^\]\s]*\])?\+?=")

# Marks where a heredoc was, so that its body is judged with its own command.
_HEREDOC_MARK_RE = re.compile("\0(\\d+)\0")

_HEREDOC_OPERATOR_RE = re.compile(
    r"<<(-?)[ \t]*((?:\\.|'[^'\n]*'|\"[^\"\n]*\"|[^\s;&|<>()'\"\\`])+)"
)

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}

_SHELL_CONSUMER_RE = re.compile(
    r"(?<![\w.\-])(?:(?:ba|z|da|k)?sh|ssh|sudo|su|xargs|source|exec|eval)\b"
)

_PROSE_ARG_RE = re.compile(
    r"(?:--body|--title|--notes|--message|-m|-F|--body-file)\s+"
    r"(?:\"(?:[^\"\\]|\\.)*\"|'[^']*')"
)


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
            "additionalContext": reason,
        }
    }


_QUOTED_RE = re.compile(r"(-c\s+)?(\"(?:[^\"\\]|\\.)*\"|'[^']*')")


def _strip_quoted_data(command: str) -> str:
    return _QUOTED_RE.sub(lambda m: m.group(0) if m.group(1) else " ", command)


def _heredoc_operators(command: str) -> list[tuple[re.Match[str], int]]:
    """Find active ``<<WORD`` operators and the newline after which bodies start.

    Tracks quotes, comments and nesting, because a heredoc is active inside
    ``"$(cat <<EOF`` but not inside a plain string. Only the operators of the
    first line that has any are returned; the caller continues after the bodies.
    """
    found: list[re.Match[str]] = []
    context = ["$("]
    i = 0
    while i < len(command):
        char = command[i]
        top = context[-1]
        if char == "\\":
            i += 2
            continue
        if command.startswith("$(", i):
            context.append("$(")
            i += 2
            continue
        if top == '"':
            if char == '"':
                context.pop()
        elif char == "'":
            end = command.find("'", i + 1)
            i = len(command) if end < 0 else end
        elif char == '"':
            context.append('"')
        elif char == "(":
            context.append("(")
        elif char == ")" and len(context) > 1:
            context.pop()
        elif char == "#" and (i == 0 or command[i - 1] in " \t\n;&|("):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        elif char == "\n" and found:
            return [(match, i) for match in found]
        elif command.startswith("<<<", i):
            i += 3
            continue
        elif char == "<" and (match := _HEREDOC_OPERATOR_RE.match(command, i)):
            found.append(match)
            i = match.end()
            continue
        i += 1
    return []


def _feeds_shell(line: str, position: int) -> bool:
    """True when the pipeline around ``position`` runs its input as commands."""
    offset = 0
    for stages in _split_pipelines(line):
        start = line.find("|".join(stages), offset)
        offset = start + len("|".join(stages))
        if not start <= position <= offset:
            continue
        if _SHELL_CONSUMER_RE.search(line[start:position]):
            return True
        later = line[position:offset].split("|")[1:]
        return any((_command_tokens(stage) or [""])[0] in _SHELLS for stage in later)
    return False


def _extract_heredocs(
    command: str, bodies: list[str] | None = None
) -> tuple[str, list[str]]:
    """Take heredoc data out of a command, keeping everything else in place.

    The rest of the opening line stays, since it can hold further commands. A
    body fed to a shell stays too: it is commands. An unquoted body is returned
    separately, with a mark at its operator, because its substitutions run. An
    unterminated heredoc is left alone and therefore inspected as commands.
    """
    out: list[str] = []
    bodies = [] if bodies is None else bodies
    rest = command
    while operators := _heredoc_operators(rest):
        newline = operators[0][1]
        line_start = rest.rfind("\n", 0, operators[0][0].start()) + 1
        position, cursor = newline + 1, 0
        head: list[str] = []
        shell_input: list[str] = []
        terminated = True
        for match, _newline in operators:
            word = match.group(2)
            delimiter = re.sub(r"\\(.)|['\"]", r"\1", word)
            lines: list[str] = []
            while True:
                if position > len(rest):
                    terminated = False
                    break
                end = rest.find("\n", position)
                end = len(rest) if end < 0 else end
                text = rest[position:end]
                position = end + 1
                if (text.lstrip("\t") if match.group(1) else text) == delimiter:
                    break
                lines.append(text)
            if not terminated:
                break
            body = "\n".join(lines)
            head.append(rest[cursor : match.start()])
            cursor = match.end()
            if _feeds_shell(rest[line_start:newline], match.start() - line_start):
                shell_input.append(_extract_heredocs(body, bodies)[0])
            elif word == delimiter:
                head.append(f"\0{len(bodies)}\0")
                bodies.append(body)
            head.append(" ")
        if not terminated:
            out.append(rest[: newline + 1])
            rest = rest[newline + 1 :]
            continue
        head.append(rest[cursor:newline])
        out.append("".join(head) + "\n" + "".join(t + "\n" for t in shell_input))
        rest = rest[position:]
    return "".join(out) + rest, bodies


def _strip_prose(command: str) -> str:
    segments = []
    for stages in _split_pipelines(command):
        cleaned = []
        for stage in stages:
            tokens = _command_tokens(stage)
            operation = tokens[1:] if tokens else []
            if tokens and tokens[0] == "git":
                while operation and operation[0].startswith("-"):
                    option = operation.pop(0)
                    if option in {"-C", "-c", "--git-dir", "--work-tree"} and operation:
                        operation.pop(0)
                prose = bool(operation and operation[0] == "commit")
            else:
                prose = bool(
                    tokens
                    and tokens[0] == "gh"
                    and len(operation) > 1
                    and operation[0] in {"pr", "issue", "release"}
                    and operation[1] in {"create", "comment", "edit", "review"}
                )
            cleaned.append(
                _PROSE_ARG_RE.sub(
                    lambda match: match.group(0)
                    if _substitution_bodies(match.group(0))
                    else " ",
                    stage,
                )
                if prose
                else stage
            )
        segments.append("|".join(cleaned))
    return ";".join(segments)


def _split_pipelines(command: str) -> list[list[str]]:
    """Split on ; && || newline and |, ignoring quoted separators and comments."""
    segments: list[list[str]] = []
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i : i + 2])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
        elif ch == "\\":
            buf.append(command[i : i + 2])
            i += 2
            continue
        elif ch == "#" and (i == 0 or command[i - 1] in " \t\n;&|("):
            # An apostrophe in a comment must not hide the lines after it.
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
            continue
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif command.startswith("$(", i):
            # A pipe inside $(...) belongs to that command, not the outer one.
            close = _substitution_end(command, i + 2)
            if close is None:
                buf.append(ch)
                i += 1
                continue
            buf.append(command[i : close + 1])
            i = close + 1
            continue
        elif ch == "`":
            end = i + 1
            while end < len(command):
                if command[end] == "\\":
                    end += 2
                    continue
                if command[end] == "`":
                    break
                end += 1
            if end >= len(command):
                buf.append(ch)
                i += 1
                continue
            buf.append(command[i : end + 1])
            i = end + 1
            continue
        elif (
            command.startswith(("&&", "||"), i)
            or ch in ";\n"
            or (
                ch == "&"
                and command[i - 1 : i] not in {">", "<"}
                and command[i + 1 : i + 2] != ">"
            )
        ):
            stages.append("".join(buf))
            segments.append(stages)
            stages, buf = [], []
            i += 2 if command.startswith(("&&", "||"), i) else 1
            continue
        elif ch == "|":
            stages.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    stages.append("".join(buf))
    segments.append(stages)
    return segments


def _uses_xtrace(command: str) -> bool:
    return bool(
        _SHELL_XTRACE_RE.search(command)
        or _SET_XTRACE_RE.search(command)
        or _XTRACEFD_RE.search(command)
    )


def _is_name_pattern(pattern: str) -> bool:
    alternatives = re.split(r"\\\||\|", pattern)
    for alt in alternatives:
        normalized = alt.replace("[^=]", "").replace("\\s", "")
        if "[^" in normalized or not _NAME_PATTERN_RE.match(normalized):
            return False
    return True


class _Grep:
    def __init__(self) -> None:
        self.letters = ""
        self.patterns: list[str] = []
        self.files: list[str] = []
        self.long_opts: list[str] = []
        self.pattern_file = False
        self.ambiguous = False
        self.globs: list[tuple[str, bool]] = []  # rg overrides, ignoring case?
        self.types: list[str] = []
        self.types_not: list[str] = []

    @property
    def pattern(self) -> str | None:
        return self.patterns[0] if self.patterns else None


_GREP_VALUE_OPTS = set("ABCmefdD")
_RG_VALUE_OPTS = set("ABCmefdgtTMrEj")

_GREP_LONG_VALUE_OPTS = {
    "--include",
    "--exclude",
    "--exclude-dir",
    "--regexp",
    "--file",
    "--glob",
    "--type",
    "--max-count",
    "--context",
    "--after-context",
    "--before-context",
    # Required arguments from GNU grep and ripgrep; optional --color stays out.
    "--label",
    "--group-separator",
    "--exclude-from",
    "--binary-files",
    "--devices",
    "--directories",
    "--encoding",
    "--engine",
    "--threads",
    "--max-depth",
    "--max-filesize",
    "--max-columns",
    "--max-bytes",
    "--regex-size-limit",
    "--dfa-size-limit",
    "--iglob",
    "--glob-not",
    "--ignore-file",
    "--pre",
    "--pre-glob",
    "--replace",
    "--type-not",
    "--type-add",
    "--type-clear",
    "--sort",
    "--sortr",
    "--path-separator",
    "--field-match-separator",
    "--field-context-separator",
    "--context-separator",
}

_GREP_LONG_FLAGS = {
    "--ignore-case": "i",
    "--invert-match": "v",
    "--dereference-recursive": "R",
    "--recursive": "r",
    "--fixed-strings": "F",
    "--line-regexp": "x",
    "--word-regexp": "w",
    "--only-matching": "o",
}


# Every long option of GNU grep: getopt takes any unique beginning of one.
_GNU_GREP_LONG = (
    "--after-context --basic-regexp --before-context --binary --binary-files "
    "--byte-offset --color --colour --context --count --dereference-recursive "
    "--devices --directories --exclude --exclude-dir --exclude-from "
    "--extended-regexp --file --files-with-matches --files-without-match "
    "--fixed-strings --group-separator --help --ignore-case --include "
    "--initial-tab --invert-match --label --line-buffered --line-number "
    "--line-regexp --max-count --no-filename --no-group-separator "
    "--no-ignore-case --no-messages --null --null-data --only-matching "
    "--perl-regexp --quiet --recursive --regexp --silent --text "
    "--unix-byte-offsets --version --with-filename --word-regexp"
).split()


def _resolve_long_option(name: str) -> str | None:
    """The full name for a beginning of one; "" when it is not unique."""
    if name in _GNU_GREP_LONG:
        return name
    found = [full for full in _GNU_GREP_LONG if full.startswith(name)]
    if len(found) == 1:
        return found[0]
    return "" if found else None


def _parse_grep(argv: list[str]) -> _Grep:
    """Parse a grep/rg argv into flags, patterns and file args."""
    g = _Grep()
    is_rg = argv[0] == "rg"
    value_opts = _RG_VALUE_OPTS if is_rg else _GREP_VALUE_OPTS
    explicit_pattern = False
    options = True
    args = iter(argv[1:])
    for tok in args:
        if options and tok == "--":
            options = False
            continue
        if options and tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if not is_rg:
                full = _resolve_long_option(name)
                if full == "":
                    # Unknown what it is: search below "." for anything.
                    g.letters += "r"
                    g.pattern_file = True
                    g.ambiguous = True
                elif full:
                    name = full
            if name in _GREP_LONG_VALUE_OPTS and not eq:
                value = next(args, "")
            g.long_opts.append(f"{name}={value}" if eq or value else name)
            g.letters += _GREP_LONG_FLAGS.get(name, "")
            if name == "--directories" and value == "recurse":
                g.letters += "r"
            if name == "--regexp":
                g.patterns.append(value)
                explicit_pattern = True
            elif name == "--file":
                g.pattern_file = True
            elif name in {"--glob", "--iglob"}:
                g.globs.append((value, name == "--iglob"))
            elif name == "--type":
                g.types.append(value)
            elif name == "--type-not":
                g.types_not.append(value)
            elif name == "--unrestricted":
                g.letters += "u"
            elif name == "--smart-case":
                g.letters += "S"
            continue
        if options and tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            for idx, letter in enumerate(cluster):
                if letter not in value_opts:
                    g.letters += letter
                    if letter == "y" and not is_rg:
                        g.letters += "i"  # GNU grep: obsolete -i
                    continue
                g.letters += letter
                value = cluster[idx + 1 :] or next(args, "")
                if letter == "e":
                    g.patterns.append(value)
                    explicit_pattern = True
                elif letter == "f":
                    g.pattern_file = True
                elif is_rg and letter == "g":
                    g.globs.append((value, False))
                elif is_rg and letter == "t":
                    g.types.append(value)
                elif is_rg and letter == "T":
                    g.types_not.append(value)
                elif letter == "d" and value == "recurse":
                    g.letters += "r"
                break
            continue
        if not explicit_pattern and not g.patterns and not g.pattern_file:
            g.patterns.append(tok)
        else:
            g.files.append(tok)
    if g.ambiguous:
        g.files.append(".")
    return g


# Programs that run the command after their options, with the options that take
# a separate value.
_WRAPPERS = {
    "builtin": set(),
    "command": set(),
    "env": {"-u", "--unset", "-C", "--chdir"},
    "exec": {"-a"},
    "ionice": {"-c", "--class", "-n", "--classdata"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "setsid": set(),
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "sudo": {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt"}
    | {"-C", "--close-from", "-D", "--chdir", "-T", "--command-timeout"},
    "time": {"-f", "--format", "-o", "--output"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
}


def _unwrapped(tokens: list[str]) -> list[str] | None:
    """The command a wrapper runs, or None when ``tokens`` is not a wrapper call."""
    name = os.path.basename(tokens[0])
    if name not in _WRAPPERS:
        return None
    args = tokens[1:]
    while args and args[0].startswith("-"):
        option = args.pop(0)
        if option == "--":
            break
        if name == "command" and option in {"-v", "-V"}:
            return None  # describes the command instead of running it
        if option in _WRAPPERS[name] and args:
            args.pop(0)
    if name == "timeout":
        args = args[1:]
    while args and re.match(r"^\w+=", args[0]):
        args.pop(0)
    return args or None


# Quoted text is matched first and kept, so that a ">" in it is not a redirect.
_REDIRECT_RE = re.compile(
    r"""(?P<keep>'[^']*'|"(?:\\.|[^"\\])*"|\\.)"""
    r"|(?:(?<![\w.-])\d{1,4}|&)?[<>]&\s*(?:\d+-?|-)(?![\w./])"
    r"|(?:(?<![\w.-])\d{1,4}|&)?(?<!<)>{1,2}\s*"
    r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s;|&<>()'"\\])+"""
    r"|(?<!<)(?:(?<![\w.-])\d{1,4})?<(?![<(&>])",
    re.DOTALL,
)


def _strip_redirects(stage: str) -> str:
    """Drop redirects, which are not arguments; keep the file of ``< file``."""
    return _REDIRECT_RE.sub(lambda m: m.group("keep") or " ", stage)


def _command_tokens(stage: str) -> list[str] | None:
    tokens = _parsed_tokens(stage)
    return None if tokens is None else list(tokens)


@functools.lru_cache(maxsize=4096)
def _parsed_tokens(stage: str) -> tuple[str, ...] | None:
    try:
        lexer = shlex.shlex(
            _strip_redirects(stage), posix=True, punctuation_chars="()<>{}"
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None
    while tokens:
        if re.match(r"^\w+=", tokens[0]) or tokens[0] in {
            "(",
            "{",
            "!",
            "then",
            "do",
            "else",
            "elif",
            "if",
            "while",
            "until",
        }:
            tokens = tokens[1:]
            continue
        inner = _unwrapped(tokens)
        if inner is None:
            break
        tokens = inner
    # Input redirection names an input operand; output redirection does not.
    operands = []
    skip_output = False
    for token in tokens:
        if skip_output:
            skip_output = False
            continue
        if token in {">", ">>", ">|"}:
            skip_output = True
            continue
        if token in {"<", "(", ")", "{", "}"}:
            continue
        operands.append(token)
    tokens = operands
    if tokens:
        tokens[0] = os.path.basename(tokens[0])
    return tuple(tokens)


# Option values that name a file the reader opens. `of=` is dd's output.
_LINKED_VALUE_OPTS = {"if", "--from-file", "--to-file"}


# diff options whose separate value is a label, regex, name or number, not a file.
# ``--unified`` and ``--context`` are absent: their value is optional and attached.
_DIFF_VALUE_OPTS = {
    "--label",
    "-L",
    "--ignore-matching-lines",
    "-I",
    "--show-function-line",
    "-F",
    "--exclude",
    "-x",
    "--ifdef",
    "-D",
    "--width",
    "-W",
    "-U",
    "-C",
}


def _path_operands(tokens: list[str]) -> list[str]:
    """Paths a non-grep reader opens, including ``if=`` and ``--from-file``."""
    found: list[str] = []
    pending = False
    args = iter(tokens[1:])
    for token in args:
        if pending:
            found.append(token)
            pending = False
            continue
        if token == "--":
            found.extend(args)
            break
        if tokens[0] == "diff" and token in _DIFF_VALUE_OPTS:
            next(args, None)
            continue
        name, eq, value = token.partition("=")
        if eq and name in _LINKED_VALUE_OPTS:
            found.append(value)
            continue
        if token in _LINKED_VALUE_OPTS:
            pending = True
            continue
        if not token.startswith("-"):
            found.append(token)
    return found


_LINKED_GLOB_MAX = 200


def _linked_cred_files(stage: str, cwd: str) -> list[str]:
    """Credential files reached by a symlink, including one link of a chain.

    The name ``settings`` is not a credential file. ``settings -> .env`` is
    still a read of ``.env``. A link to anything else is not.
    """
    tokens = _command_tokens(stage)
    if not tokens:
        return []
    operands = (
        _parse_grep(tokens).files
        if tokens[0] in _GREP_COMMANDS
        else _path_operands(tokens)
    )
    found: list[str] = []
    paths: list[str] = []
    for operand in operands:
        path = _abspath(os.path.expanduser(os.path.expandvars(operand)), cwd)
        # The shell expands a glob before the reader opens what it matches.
        paths += (
            _globbed(path)[:_LINKED_GLOB_MAX]
            if _GLOB_CHARS_RE.search(operand)
            else [path]
        )
    for path in paths:
        try:
            if not os.path.islink(path):
                continue
            real = os.path.realpath(path)
            chain = _link_chain(path)
        except OSError:
            continue
        # Any link of the chain may carry the credential name: ``.env`` can
        # itself point at a file with an ordinary name.
        if os.path.isfile(real) and any(map(_is_cred_path, [*chain, real])):
            found.append(real)
    return found


def _link_chain(path: str) -> list[str]:
    """The symlinks met on the way from ``path`` to its target, at most 16."""
    chain: list[str] = []
    while len(chain) < 16 and os.path.islink(path):
        chain.append(path)
        path = os.path.join(os.path.dirname(path), os.readlink(path))
    return chain


def _stage_reads_cred_file(stage: str) -> bool:
    """A grep pattern that mentions `.env` is not a read of `.env`."""
    tokens = _command_tokens(stage)
    if not tokens:
        return False
    if tokens[0] not in _GREP_COMMANDS:
        return any(_CRED_FILE_RE.search(token) for token in tokens[1:])
    return any(_CRED_FILE_RE.search(f) for f in _parse_grep(tokens).files)


def _stage_dumps_env(stage: str) -> bool:
    """True when the stage prints the whole environment (no program, no names)."""
    tokens = _command_tokens(stage)
    if not tokens:
        return False
    cmd, args = tokens[0], tokens[1:]
    if cmd == "env":
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in {"-i", "-", "--ignore-environment"}:
                return False  # scrubbed: prints only explicit assignments
            if arg in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
                i += 2
                continue
            if arg.startswith("-") or re.match(r"^\w+=", arg):
                i += 1
                continue
            return False  # `env [VAR=x] PROGRAM` runs a program
        return True
    if cmd == "printenv":
        return all(a.startswith("-") for a in args)
    if cmd == "export":  # `export` / `export -p`
        return all(a == "-p" for a in args)
    if cmd in {"declare", "typeset"}:  # `declare -x` / `-p` / `-px`, no names
        return bool(args) and all(
            a.startswith("-") and set(a[1:]) <= set("xpr") for a in args
        )
    return cmd == "set" and not args


def _word_end(text: str, i: int) -> int:
    """End of the shell word at ``i``; an unclosed part runs to the end."""
    quote = None
    while i < len(text):
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            quote = None if char == quote else quote
        elif text.startswith("$(", i) or (char == "(" and quote is None):
            end = _substitution_end(text, i + (2 if char == "$" else 1))
            if end is None:
                return len(text)
            i = end
        elif char == "`":
            end = text.find("`", i + 1)
            if end < 0:
                return len(text)
            i = end
        elif quote:
            quote = None if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char.isspace() or char in ";&|<>)":
            break
        i += 1
    return min(i, len(text))


def _without_captures(segment: str) -> str:
    """Drop leading assignments: ``X=$(cat .env)`` stores the read, unprinted.

    What follows them stays: in ``X=$(pwd) cat .env`` the read is printed.
    """
    prefix = _CAPTURE_PREFIX_RE.match(segment)
    position = prefix.end() if prefix else 0
    start = position
    while match := _ASSIGNMENT_RE.match(segment, position):
        position = _word_end(segment, match.end())
    return segment if position == start else segment[position:]


def _dumps_environment(command: str) -> bool:
    for stages in _split_pipelines(command):
        for i, stage in enumerate(stages):
            if _stage_dumps_env(stage) and not _names_only_after(stages, i):
                return True
    return False


def _grep_is_names_only(stage: str, multiline: bool = False) -> bool:
    """True when a grep/rg stage prints only names, counts, paths or nothing.

    With ``multiline`` values a name pattern can also match part of a value.
    """
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _GREP_COMMANDS:
        return False
    parsed = _parse_grep(tokens)
    if tokens[0] == "rg" and {"--files", "--type-list"} & set(parsed.long_opts):
        return True
    if set(parsed.letters) & (
        set("lcq") | ({"L"} if tokens[0] != "rg" else set())
    ) or any(
        option
        in {
            "--files-with-matches",
            "--files-without-match",
            "--count",
            "--quiet",
            "--silent",
        }
        for option in parsed.long_opts
    ):
        return True
    return (
        not multiline
        and "o" in parsed.letters
        and not parsed.pattern_file
        and bool(parsed.patterns)
        and all(_is_name_pattern(pattern) for pattern in parsed.patterns)
    )


_GLOB_CHARS_RE = re.compile(r"[*?\[]")

_POSIX_CLASSES = {
    "[:alpha:]": "a-zA-Z",
    "[:upper:]": "A-Z",
    "[:lower:]": "a-z",
    "[:digit:]": "0-9",
    "[:alnum:]": "a-zA-Z0-9",
    "[:space:]": r"\s",
    "[:punct:]": r"!-/:-@\[-`{-~",
}


def _abspath(arg: str, cwd: str) -> str:
    return os.path.normpath(os.path.join(cwd, os.path.expanduser(arg)))


def _grep_filters(g: _Grep) -> tuple[list[str], list[str], list[str]]:
    includes: list[str] = []
    excludes: list[str] = []
    exclude_dirs: list[str] = []
    for opt in g.long_opts:
        name, _eq, value = opt.partition("=")
        bucket = {
            "--include": includes,
            "--exclude": excludes,
            "--exclude-dir": exclude_dirs,
        }.get(name)
        if bucket is not None and value:
            bucket.append(value)
    return includes, excludes, exclude_dirs


_GNU_ESCAPES = {"<": r"\b(?=\w)", ">": r"\b(?<=\w)", "`": r"\A", "'": r"\Z"}


def _translate_escapes(pattern: str) -> str | None:
    r"""Python spelling of the backslash escapes of a grep pattern.

    None when one is left that Python would read differently (``\d`` is a plain
    ``d`` for GNU grep, and a backslash inside brackets is a plain character).
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "[":
            end = i + 1
            if pattern[end : end + 1] == "^":
                end += 1
            if pattern[end : end + 1] == "]":
                end += 1
            while end < len(pattern) and pattern[end] != "]":
                if pattern[end] == "[" and pattern[end + 1 : end + 2] in ":.=":
                    inner = pattern.find(pattern[end + 1] + "]", end + 2)
                    end = inner + 1 if inner != -1 else end
                end += 1
            bracket = pattern[i : end + 1]
            if "\\" in bracket:
                return None
            out.append(bracket)
            i = end + 1
            continue
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = pattern[i + 1 : i + 2]
        if nxt in _GNU_ESCAPES:
            out.append(_GNU_ESCAPES[nxt])
        elif nxt and (nxt in "wWsSbB123456789" or not nxt.isalnum()):
            out.append(ch + nxt)
        else:
            return None
        i += 2
    return "".join(out)


def _python_regexes(pattern: str, letters: str) -> list[re.Pattern[str]] | None:
    """Best-effort grep pattern → Python regex (both BRE and ERE readings)."""
    flags = re.IGNORECASE if "i" in letters else 0
    if "F" in letters:
        sources = [re.escape(pattern)]
    else:
        translated = _translate_escapes(pattern)
        if translated is None:
            return None
        ere = translated
        for posix, py in _POSIX_CLASSES.items():
            ere = ere.replace(posix, py)
        bre = re.sub(r"\\([|(){}+?])", r"\1", ere)
        sources = [ere, bre]
    compiled = []
    for src in sources:
        if "w" in letters:
            src = rf"\b(?:{src})\b"
        if "x" in letters:
            src = rf"^(?:{src})$"
        try:
            compiled.append(re.compile(src, flags))
        except re.error:
            continue
    return compiled or None


def _value_lines(lines: list[str], continuations_only: bool = False) -> list[str]:
    """Lines grep could print value text from: NAME=value lines plus every
    continuation line of a quoted multiline value (no ``=``, may start with ``#``).

    Escapes are dropped before counting double quotes, so an escaped quote does
    not close the value early.
    """
    out: list[str] = []
    open_quote: str | None = None
    for ln in lines:
        if open_quote is not None:
            out.append(ln)
            text = re.sub(r"\\.", "", ln) if open_quote == '"' else ln
            if text.count(open_quote) % 2 == 1:
                open_quote = None
            continue
        if "=" not in ln or ln.lstrip().startswith("#"):
            continue
        if not continuations_only:
            out.append(ln)
        value = ln.partition("=")[2].lstrip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            text = re.sub(r"\\.", "", value) if quote == '"' else value
            if text.count(quote) % 2 == 1:
                open_quote = quote
    return out


def _has_multiline_value(path: str) -> bool:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(_value_lines(text.splitlines(), continuations_only=True))


def _reads_multiline_value(args: list[str], cwd: str) -> bool:
    """True when a credential file among ``args`` has a value that spans lines."""
    for arg in args:
        path = _abspath(os.path.expandvars(arg), cwd)
        found = _globbed(path) if _GLOB_CHARS_RE.search(arg) else (path,)
        if os.path.isdir(path):
            found = _recursive_candidates(path)
        for candidate in found:
            if _is_cred_path(candidate) and _has_multiline_value(candidate):
                return True
    return False


def _prints_neighbours(g: _Grep) -> bool:
    """True for context, whole-file and multiline modes."""
    return bool(set(g.letters) & set("ABCzU0123456789")) or any(
        option.partition("=")[0]
        in {
            "--context",
            "--after-context",
            "--before-context",
            "--null-data",
            "--multiline",
            "--passthru",
            "--passthrough",
        }
        for option in g.long_opts
    )


def _pattern_hits_values(g: _Grep, path: str) -> bool:
    """True when grep would print a NAME=value line of a credential file."""
    if g.pattern_file or "v" in g.letters or not g.patterns:
        return True
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False  # grep cannot read it either
    value_lines = _value_lines(lines)
    if value_lines and _prints_neighbours(g):
        value_lines = lines  # a match on any line can print a value beside it
    for pattern in g.patterns:
        smart_case = "S" in g.letters and pattern == pattern.lower()
        regexes = _python_regexes(pattern, g.letters + ("i" if smart_case else ""))
        if regexes is None:
            return True
        if any(rx.search(ln) for rx in regexes for ln in value_lines):
            return True
    return False


def _segments_match(pattern: list[str], parts: list[str]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        if len(pattern) == 1:
            return bool(parts)
        return any(_segments_match(pattern[1:], parts[i:]) for i in range(len(parts)))
    return (
        bool(parts)
        and _fnmatch(parts[0], pattern[0])
        and _segments_match(pattern[1:], parts[1:])
    )


def _expand_braces(pattern: str) -> list[str]:
    match = re.search(r"\{([^{}]*)\}", pattern)
    if not match:
        return [pattern]
    before, after = pattern[: match.start()], pattern[match.end() :]
    return [
        expanded
        for option in match.group(1).split(",")
        for expanded in _expand_braces(before + option + after)
    ]


def _rg_glob_verdict(g: _Grep, path: str, cwd: str) -> bool | None:
    """Whether rg's -g overrides select (True) or exclude (False) a path."""
    is_dir = os.path.isdir(path)
    relative = os.path.relpath(path, cwd)
    for raw, ignore_case in reversed(g.globs):
        excluded = raw.startswith("!")
        name = relative.lower() if ignore_case else relative
        for pattern in _expand_braces(raw.lower() if ignore_case else raw):
            pattern = pattern.removeprefix("!")
            if pattern.endswith("/") and not is_dir:
                continue
            pattern = pattern.rstrip("/")
            parts = pattern.lstrip("/").split("/")
            if "/" not in pattern:
                parts = ["**", *parts]
            if _segments_match(parts, name.split("/")):
                return not excluded
    if not is_dir and any(not raw.startswith("!") for raw, _ignore_case in g.globs):
        return False
    return None


def _git_subprocess_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


@functools.cache
def _global_excludes_file(home: str, xdg: str) -> str:
    """``core.excludesFile`` from the global git config, which is what rg reads.

    Without one, git and rg both read ``git/ignore`` in the user's config folder.

    ``home`` and ``xdg`` are the cache key. A repository-local config must not
    be able to change the answer cached for another home.
    """
    config = xdg or (os.path.join(home, ".config") if home else "")
    default = os.path.join(config, "git", "ignore") if config else ""
    env = _git_subprocess_env()
    env["HOME"] = home
    if xdg:
        env["XDG_CONFIG_HOME"] = xdg
    else:
        env.pop("XDG_CONFIG_HOME", None)
    try:
        proc = subprocess.run(
            ["git", "config", "--global", "--get", "core.excludesFile"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return default
    if proc.returncode != 0:
        return default
    return os.path.expanduser(proc.stdout.strip())


def _git_ignored(path: str) -> bool:
    """Whether ripgrep skips ``path`` as gitignored.

    ``git check-ignore`` also applies a repository-local ``core.excludesFile``.
    Ripgrep does not, and that file is writable from the workspace, so the
    global value is passed explicitly and the local one cannot hide a file. The
    same goes for ``core.ignoreCase``: ripgrep matches ignore rules by case.
    Other repository-local settings still apply; ``core.worktree`` is one that
    ripgrep ignores and this function does not pin.
    """
    excludes = _global_excludes_file(
        os.environ.get("HOME", ""),
        os.environ.get("XDG_CONFIG_HOME", ""),
    )
    try:
        return (
            subprocess.run(
                [
                    "git",
                    "-c",
                    f"core.excludesFile={excludes}",
                    "-c",
                    "core.ignoreCase=false",
                    "check-ignore",
                    "-q",
                    "--no-index",
                    "--",
                    path,
                ],
                cwd=os.path.dirname(path),
                env=_git_subprocess_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _rg_searches(g: _Grep, candidate: str, directory: str, cwd: str) -> bool:
    """Whether a recursive rg opens a file, by its rules for each path level.

    An override glob decides first. Without one, hidden paths need --hidden,
    ignored paths need --no-ignore, and a file must pass the type filters.
    """
    unrestricted = g.letters.count("u")
    hidden = unrestricted >= 2 or "." in g.letters or "--hidden" in g.long_opts
    no_ignore = unrestricted >= 1 or bool(
        {"--no-ignore", "--no-ignore-vcs"} & set(g.long_opts)
    )
    path = directory
    for part in os.path.relpath(candidate, directory).split(os.sep):
        path = os.path.join(path, part)
        verdict = _rg_glob_verdict(g, path, cwd)
        if verdict is False:
            return False
        if verdict:
            continue
        if part.startswith(".") and not hidden:
            return False
        if not no_ignore and _git_ignored(path):
            return False
        custom_types = any(o.startswith("--type-add") for o in g.long_opts)
        if path == candidate and not custom_types:
            types = {"toml", "all"} if part.endswith(".toml") else set()
            if g.types and not types & set(g.types) or types & set(g.types_not):
                return False
    return True


# The hook has 5 s, and after that no guard runs at all.
_MAX_GLOBBED_FOLDERS = 500


def _glob_folders(path: str) -> list[str]:
    """Folders a glob names, without a stat for each file it also matches."""
    parent, pattern = os.path.split(path)
    parents = glob.glob(parent) if _GLOB_CHARS_RE.search(parent) else [parent]
    found: list[str] = []
    for folder in parents:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if (
                        _fnmatch(entry.name, pattern)
                        and (pattern.startswith(".") or not entry.name.startswith("."))
                        and entry.is_dir()
                    ):
                        found.append(entry.path)
                        if len(found) >= _MAX_GLOBBED_FOLDERS:
                            return found
        except OSError:
            continue
    return found


def _reached_cred_files(
    stage: str, cwd: str, *, glob_folders: bool = False
) -> list[str]:
    """Credential files that a glob or recursive grep prints without naming them.

    ``glob_folders`` also enters the folders that a glob expands to.
    """
    tokens = _command_tokens(stage)
    if not tokens:
        return []
    # Past a command substitution the real argv is unknowable: `$(find . -prune`
    # would otherwise parse as `-r` over `.`.
    for idx, tok in enumerate(tokens):
        if "$(" in tok or "`" in tok:
            tokens = tokens[:idx]
            break
    if not tokens:
        return []
    is_grep = tokens[0] in _GREP_COMMANDS
    g = _parse_grep(tokens) if is_grep else None
    if g is not None:
        args = g.files
    else:
        args = [t for t in tokens[1:] if not t.startswith("-")]
    reached: list[str] = []
    for arg in args:
        path = _abspath(arg, cwd)
        if _GLOB_CHARS_RE.search(arg):
            reached += [p for p in _globbed(path) if _is_cred_path(p)]
    if g is not None:
        is_rg = tokens[0] == "rg"
        recursive = (
            is_rg
            or bool(set(g.letters) & set("rR"))
            or any(o.split("=")[0] == "--recursive" for o in g.long_opts)
        )
        if recursive:
            includes, excludes, exclude_dirs = _grep_filters(g)
            folders: list[str] = []
            for arg in g.files or ["."]:
                path = _abspath(arg, cwd)
                # Also for a name with glob characters: quoted, it is that folder.
                if os.path.isdir(path):
                    folders.append(path)
                if glob_folders and _GLOB_CHARS_RE.search(arg):
                    folders += _glob_folders(path)
            for directory in folders:
                for cand in _recursive_candidates(directory):
                    if is_rg:
                        # The content first: _rg_searches may have to ask git.
                        if _pattern_hits_values(g, cand) and _rg_searches(
                            g, cand, directory, cwd
                        ):
                            reached.append(cand)
                        continue
                    name = os.path.basename(cand)
                    rel_dirs = os.path.relpath(os.path.dirname(cand), directory).split(
                        os.sep
                    )
                    if includes and not any(_fnmatch(name, p) for p in includes):
                        continue
                    if any(_fnmatch(name, p) for p in excludes):
                        continue
                    if any(_fnmatch(d, p) for d in rel_dirs for p in exclude_dirs):
                        continue
                    reached.append(cand)
    if g is None:
        return reached
    return [p for p in reached if _pattern_hits_values(g, p)]


def _find_prints_credential_values(stage: str) -> bool:
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] != "find":
        return False
    names = [
        tokens[i + 1]
        for i, token in enumerate(tokens[:-1])
        if token in {"-name", "-iname", "-path", "-ipath"}
        and _CRED_FILE_RE.search(tokens[i + 1])
    ]
    if not names:
        return False
    for i, token in enumerate(tokens[:-1]):
        if token not in {"-exec", "-execdir"}:
            continue
        action = tokens[i + 1 :]
        if not action or os.path.basename(action[0]) not in _READERS:
            continue
        action = [names[0] if arg == "{}" else arg for arg in action]
        text = shlex.join(action)
        if not _grep_is_names_only(text):
            return True
    return False


def _prints_credential_values(command: str, cwd: str | None = None) -> bool:
    cwd = cwd or os.getcwd()
    possible_cwds = {cwd}
    for stages in _split_pipelines(command):
        # `cd dir && grep -rn KEY .` resolves against dir, not the payload cwd.
        cd_tokens = _command_tokens(stages[0]) if len(stages) == 1 else None
        if cd_tokens and cd_tokens[0] in {"cd", "pushd"}:
            args = [t for t in cd_tokens[1:] if t == "-" or not t.startswith("-")]
            target = args[0] if args else "~"
            if target != "-":  # `cd -` goes somewhere unknowable; keep cwd
                targets = {
                    _abspath(os.path.expandvars(target), possible)
                    for possible in possible_cwds
                }
                possible_cwds.update(path for path in targets if os.path.isdir(path))
            continue
        if _pipeline_prints_values(stages, possible_cwds):
            return True
    return False


def _pipeline_prints_values(
    stages: list[str], cwds: Iterable[str], reads: list[str] | None = None
) -> bool:
    """Judge one pipeline. ``reads`` are its stages with variables filled in.

    They only tell which files are read. Whether the output is names only is
    always judged on the text as written, because a filled-in value can look
    like an option that the shell never passes as one.
    """
    second_look = reads is not None
    for i, (stage, read) in enumerate(zip(stages, reads or stages)):
        if _find_prints_credential_values(read) and not _names_only_after(stages, i):
            return True
        tokens = _command_tokens(read)
        if not tokens or tokens[0] not in _READERS:
            continue
        reached = [
            path
            for cwd in cwds
            for path in _reached_cred_files(read, cwd, glob_folders=second_look)
        ]
        for cwd in cwds:
            for path in _linked_cred_files(read, cwd):
                if tokens[0] in _GREP_COMMANDS and not _pattern_hits_values(
                    _parse_grep(tokens), path
                ):
                    continue
                reached.append(path)
        if not reached and not _stage_reads_cred_file(read):
            continue
        multiline = any(map(_has_multiline_value, reached)) or any(
            _reads_multiline_value(tokens[1:], cwd) for cwd in cwds
        )
        if not (
            _reduces_to_names(stage, multiline)
            or _names_only_after(stages, i, multiline)
        ):
            return True
    return False


def _reduces_to_names(stage: str, multiline: bool = False) -> bool:
    """True when a stage prints only names or counts of its input or files.

    ``cut`` and ``sed`` pass a line without ``=`` through, so they do not reduce
    a file whose quoted values span lines.
    """
    if _grep_is_names_only(stage, multiline):
        return True
    tokens = _command_tokens(stage)
    if not tokens:
        return False
    args = tokens[1:]
    if tokens[0] == "wc":
        return True
    if multiline:
        return False
    if tokens[0] not in {"sed", "cut"}:
        return False
    # Options that take a value, and the long spellings of those of cut.
    valued = {"-e"} if tokens[0] == "sed" else {"-d", "-f"}
    plain = {"-E", "-r"} if tokens[0] == "sed" else {"-s"}
    values: list[str] = []
    operands: list[str] = []
    rest = iter(args)
    for arg in rest:
        if tokens[0] == "cut":
            arg = re.sub(r"^--delimiter(?:=|$)", "-d", arg)
            arg = re.sub(r"^--fields(?:=|$)", "-f", arg)
        if arg[:2] in valued:
            values.append(arg[:2] + (arg[2:] or next(rest, "")))
        elif arg.startswith("-") and arg != "-":
            if arg not in plain:
                return False
        else:
            operands.append(arg)
    if tokens[0] == "cut":
        return sorted(values) == ["-d=", "-f1"]
    scripts = [value[2:] for value in values] or operands[:1]
    return len(scripts) == 1 and bool(_NAMES_ONLY_SED_RE.fullmatch(scripts[0]))


# These do not pass NAME=value lines on as they are, so what a later stage takes for
# the name can be part of the value.
_REWRITERS = {
    "cut", "awk", "gawk", "mawk", "nawk", "tr", "rev", "paste", "fold", "base64",
    "xxd", "od", "hexdump", "jq", "yq",
}  # fmt: skip


def _rewrites_lines(tokens: list[str]) -> bool:
    if tokens[0] in _GREP_COMMANDS:
        return "o" in _parse_grep(tokens).letters
    if tokens[0] == "sed":
        return any("=" in arg for arg in tokens[1:])
    return tokens[0] in _REWRITERS


def _names_only_after(stages: list[str], index: int, multiline: bool = False) -> bool:
    """True when what ``stages[index]`` prints is seen only as names or counts."""
    for position, stage in enumerate(stages[index:]):
        if position and _reduces_to_names(stage, multiline):
            return True
        tokens = _command_tokens(stage) or [""]
        if _TO_TERMINAL_RE.search(stage) or (
            tokens[0] == "tee"
            and {"/dev/stderr", "/dev/tty", "/dev/fd/2"} & set(tokens[1:])
        ):
            return False
        multiline = multiline or _rewrites_lines(tokens)
    return False


def _leading_override(stage: str, pattern: re.Pattern[str]) -> bool:
    try:
        tokens = shlex.split(stage)
    except ValueError:
        return False
    for token in tokens:
        if pattern.fullmatch(token):
            return True
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            break
    return False


def _substitution_end(text: str, start: int, level: int = 0) -> int | None:
    if level >= 32:
        return None
    depth, quote, i = 1, None, start
    while i < len(text):
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            if char == quote:
                quote = None
        elif text.startswith("$(", i):
            end = _substitution_end(text, i + 2, level + 1)
            if end is None:
                return None
            i = end + 1
            continue
        elif quote == '"':
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _substitution_bodies(text: str, heredoc: bool = False) -> list[str]:
    """Extract literal command substitutions, preserving quoted data as data.

    Quotes are ordinary characters in a heredoc body.
    """
    bodies: list[str] = []
    quote, i = None, 0
    while i < len(text):
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            if char == quote:
                quote = None
        elif text.startswith("$(", i):
            end = _substitution_end(text, i + 2)
            if end is not None:
                bodies.append(text[i + 2 : end])
                i = end + 1
                continue
        elif char == "`":
            end = i + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                elif text[end] == "`":
                    break
                else:
                    end += 1
            if end < len(text):
                bodies.append(text[i + 1 : end])
                i = end + 1
                continue
        elif char == quote:
            quote = None
        elif quote is None and char in "'\"" and not heredoc:
            quote = char
        i += 1
    return bodies


def _drop_captures(command: str) -> str:
    return ";".join(
        _without_captures("|".join(stages)) for stages in _split_pipelines(command)
    )


def _extracts_values(command: str, level: int = 0) -> bool:
    """True when ``command`` emits credential text that is no longer NAME=value.

    ``cut -d= -f1`` only strips a name when its input still has the ``=``.
    A value-extracting stage inside ``$(...)`` leaves bare values, and a later
    name cut then passes them through.
    """
    if level >= 8:
        return False
    for stages in _split_pipelines(command):
        for stage in stages:
            tokens = _command_tokens(stage) or []
            if tokens and _rewrites_lines(tokens) and not _reduces_to_names(stage):
                return True
            for body in _substitution_bodies(stage):
                if _extracts_values(body, level + 1):
                    return True
    return False


def _substitution_extracts_values(stage: str, heredocs: tuple[str, ...] = ()) -> bool:
    bodies = [
        *_substitution_bodies(stage),
        *(body for text in heredocs for body in _substitution_bodies(text, True)),
    ]
    return any(_extracts_values(body) for body in bodies)


def _is_presence_test(stage: str) -> bool:
    # A quoted unary presence test consumes its argument without printing it.
    # Keep this narrow: unquoted/malformed tests can print argument diagnostics,
    # and explicit output destinations inside a substitution still need checking.
    presence_arg = r'-[nz]\s+"[^"\\]*"'
    keyword = r"(?:(?:if|elif|while|until|then|do|else|!)\s+)*"
    plain = keyword + r"(?:(?:builtin|command)\s+)*"
    return not re.search(r">|/dev/", stage) and any(
        re.fullmatch(pattern, stage.strip(), re.DOTALL)
        for pattern in (
            rf"{plain}test\s+{presence_arg}",
            rf"{plain}\[\s+{presence_arg}\s+\]",
            rf"{keyword}\[\[\s+{presence_arg}\s+\]\]",
        )
    )


def _printed_substitution_values(
    stage: str, cwd: str, level: int = 0, heredocs: tuple[str, ...] = ()
) -> bool:
    if level >= 32:
        return False
    stage = _without_captures(stage)
    if _is_presence_test(stage):
        return False
    # Substitutions run before the outer command, regardless of its name.
    # Assignment captures have already been removed above.
    return any(
        _prints_credential_values(_drop_captures(body), cwd)
        or any(
            _printed_substitution_values(inner, cwd, level + 1)
            for stages in _split_pipelines(_drop_captures(body))
            for inner in stages
        )
        for body in [
            *_substitution_bodies(stage),
            *(b for text in heredocs for b in _substitution_bodies(text, True)),
        ]
    )


# A longer list is cut to the words that can lead to a credential file: the value
# is copied into every stage that uses it.
_VALUE_MAX_CHARS = 2000
_EXPANDED_MAX_CHARS = 50_000
_ASSIGN_RE = re.compile(r"^(\w+)=(.*)$", re.DOTALL)
_FOR_RE = re.compile(r"^\s*for\s+(\w+)\s+in\s+(.*)$", re.DOTALL)
# Values that can be put back into a command without changing how it splits.
_PLAIN_VALUE_RE = re.compile(r"^[\w./~*?\[\]:@%+=, -]+$")
_EXPANSION_RE = re.compile(
    r"""'[^']*'|\\.|"\$\{?(?P<whole>\w+)\}?"|\$\{?(?P<name>\w+)\}?""", re.DOTALL
)


def _expand(stage: str, variables: Mapping[str, str]) -> str:
    """Put known variable values into a stage, except inside single quotes."""
    if not variables or "$" not in stage:
        return stage
    if stage.count("$") * max(map(len, variables.values())) > _EXPANDED_MAX_CHARS:
        return stage

    def value(match: re.Match[str]) -> str:
        name = match.group("whole") or match.group("name")
        return variables.get(name, match.group(0)) if name else match.group(0)

    return _EXPANSION_RE.sub(value, stage)


def _track_variables(stage: str, variables: dict[str, str]) -> None:
    """Record ``F=.env``, ``export F=.env`` and ``for f in .env*``.

    A value that is not plain text (``$(...)``, another variable) makes the name
    unknown again, so an older value is never used in its place.
    """
    if loop := _FOR_RE.match(stage):
        found = [(loop.group(1), loop.group(2).replace('"', "").replace("'", ""))]
    else:
        try:
            tokens = shlex.split(stage)
        except ValueError:
            return
        if tokens and tokens[0] in {"export", "local", "declare", "readonly"}:
            tokens = [t for t in tokens[1:] if not t.startswith("-")]
        matches = [_ASSIGN_RE.match(t) for t in tokens]
        # With a command behind it (`F=x cat y`) it is that command's environment.
        found = [(m.group(1), m.group(2)) for m in matches if m]
        if len(found) != len(tokens):
            # `F=$(mktemp -d)` splits into several words, but still sets F.
            if matches and matches[0] and "$(" in matches[0].group(2):
                variables.pop(matches[0].group(1), None)
            return
    for name, text in found:
        if not _PLAIN_VALUE_RE.match(text):
            variables.pop(name, None)
            continue
        if len(text) > _VALUE_MAX_CHARS:
            text = " ".join(
                word
                for word in text.split()
                if _CRED_FILE_RE.search(word) or _GLOB_CHARS_RE.search(word)
            )[:_VALUE_MAX_CHARS]
        variables[name] = text


def _shell_script(stage: str) -> str | None:
    """The quoted command of ``bash -c '...'``."""
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _SHELLS:
        return None
    runs_text = False
    args = iter(tokens[1:])
    for arg in args:
        if arg in {"--rcfile", "--init-file"}:
            next(args, None)
        elif arg[:1] in {"-", "+"} and len(arg) > 1:
            if arg.startswith("--"):
                continue
            runs_text = runs_text or "c" in arg
            if arg[-1] in "oO":
                next(args, None)
        else:
            return arg if runs_text else None
    return None


_MAX_SHELL_LEVELS = 4


def _shell_refusal(
    stages: list[str], index: int, script: str, cwds: Iterable[str], level: int
) -> str | None:
    """Judge the text a shell runs as if it stood in the pipeline itself."""
    if _names_only_after(stages, index, multiline=True):
        return None
    if level >= _MAX_SHELL_LEVELS:
        return None
    if _names_only_after(stages, index):
        # Allowed unless a value spans lines, which the script's files decide.
        script = ";".join(
            "|".join(inner)
            if (_command_tokens(inner[0]) or ["cd"])[0]
            in {"cd", "pushd", "export", "for"}
            else "|".join([*inner, "cut -d= -f1"])
            for inner in _split_pipelines(script)
        )
    for cwd in cwds:
        if reason := evaluate(script, cwd, _level=level + 1):
            return reason
    return None


_MAX_SUBSTITUTION_LEVELS = 16


def _substitution_refusal(
    stage: str, heredocs: tuple[str, ...], cwds: Iterable[str], level: int
) -> str | None:
    """Judge each substitution body as a command of its own.

    The body's output becomes the outer command's arguments, so a shell, an
    environment dump or a variable-held path inside it counts as much as one
    written at the top level.
    """
    if level >= _MAX_SUBSTITUTION_LEVELS or _is_presence_test(stage):
        return None
    for body in [
        *_substitution_bodies(stage),
        *(b for text in heredocs for b in _substitution_bodies(text, True)),
    ]:
        for cwd in cwds:
            if reason := evaluate(body, cwd, _level=level + 1):
                return reason
    return None


def evaluate(command: str, cwd: str | None = None, *, _level: int = 0) -> str | None:
    """Return a refusal reason, without executing the inspected command."""
    if not _level:
        _globbed.cache_clear()
        _recursive_candidates.cache_clear()
        _global_excludes_file.cache_clear()
    try:
        current_cwd = cwd or os.getcwd()
    except OSError:
        current_cwd = "/"
    command, bodies = _extract_heredocs(command.replace("\0", ""))
    command = _strip_prose(command)
    possible_cwds = {current_cwd}
    variables: dict[str, str] = {}
    second_looks: list[tuple[list[str], list[str], tuple[str, ...]]] = []
    for marked_stages in _split_pipelines(command):
        stages = [_HEREDOC_MARK_RE.sub("", stage) for stage in marked_stages]
        segment = "|".join(stages)
        if not segment.strip():
            continue
        if any(
            not _level  # the outer look has seen the text of `bash -c` too
            and _uses_xtrace(_strip_quoted_data(stage))
            and not _leading_override(stage, _XTRACE_OVERRIDE_RE)
            for stage in stages
        ):
            return _XTRACE_REASON
        if len(stages) == 1:
            _track_variables(stages[0], variables)
        marked_stages = [
            "true" if _leading_override(stage, _READ_OVERRIDE_RE) else marked
            for stage, marked in zip(stages, marked_stages)
        ]
        # Judge what runs besides captures such as X=$(cat .env | tail -1).
        marked = _without_captures("|".join(marked_stages))
        marked_stages = [
            stage for pipeline in _split_pipelines(marked) for stage in pipeline
        ]
        stages = [_HEREDOC_MARK_RE.sub("", stage) for stage in marked_stages]
        segment = "|".join(stages)
        heredocs = [
            tuple(bodies[int(n)] for n in _HEREDOC_MARK_RE.findall(stage))
            for stage in marked_stages
        ]
        if any(
            any(
                _printed_substitution_values(stage, possible, heredocs=heredocs[i])
                for possible in possible_cwds
            )
            and not _names_only_after(
                stages, i, _substitution_extracts_values(stage, heredocs[i])
            )
            for i, stage in enumerate(stages)
        ):
            return READ_REASON
        for i, stage in enumerate(stages):
            if (
                reason := _substitution_refusal(
                    stage, heredocs[i], possible_cwds, _level
                )
            ) and (
                # Only stdout reaches the outer pipe: a body that copies to
                # stderr (`>&2`, `&>`) shows its text whatever follows.
                re.search(r">&|&>", stage)
                or not _names_only_after(
                    stages, i, _substitution_extracts_values(stage, heredocs[i])
                )
            ):
                return reason
        if any(
            _prints_credential_values(segment, possible) for possible in possible_cwds
        ):
            return READ_REASON
        if _dumps_environment(segment):
            return _ENV_DUMP_REASON
        for i, stage in enumerate(stages):
            if script := _shell_script(stage):
                if reason := _shell_refusal(stages, i, script, possible_cwds, _level):
                    return reason
        second_looks.append(
            (stages, [_expand(s, variables) for s in stages], tuple(possible_cwds))
        )
        tokens = _command_tokens(stages[0]) if len(stages) == 1 else None
        if tokens and tokens[0] in {"cd", "pushd"}:
            args = [t for t in tokens[1:] if t == "-" or not t.startswith("-")]
            target = args[0] if args else "~"
            if target != "-":
                targets = {
                    _abspath(os.path.expandvars(target), possible)
                    for possible in possible_cwds
                }
                possible_cwds.update(path for path in targets if os.path.isdir(path))
    # A second look, with variables filled in and globs followed to folders. It
    # can only add a refusal, and it comes after every first look: when it runs
    # out of time, those have been made.
    for stages, reads, cwds in second_looks:
        if _pipeline_prints_values(stages, cwds, reads):
            return READ_REASON
        for i, (stage, read) in enumerate(zip(stages, reads)):
            if read == stage:
                continue
            if any(
                _printed_substitution_values(read, cwd) for cwd in cwds
            ) and not _names_only_after(stages, i, _substitution_extracts_values(read)):
                return READ_REASON
            if script := _shell_script(read):
                if reason := _shell_refusal(stages, i, script, cwds, _level):
                    return reason
    return None


def check(payload: Any) -> dict[str, Any] | None:
    """Evaluate one Claude Code PreToolUse payload."""
    if not isinstance(payload, Mapping) or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    cwd = payload.get("cwd")
    reason = evaluate(command, cwd if isinstance(cwd, str) else None)
    return None if reason is None else _deny(reason)


def main() -> int:
    try:
        result = check(json.load(sys.stdin))
        if result is not None:
            json.dump(result, sys.stdout)
    except Exception:
        # A malformed envelope must not make the Bash tool unusable.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
import glob
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_READ_OVERRIDE_RE = re.compile(r"^(?:AGENT|BOB)_ALLOW_CREDENTIAL_READ=1$")
_XTRACE_OVERRIDE_RE = re.compile(r"^(?:AGENT|BOB)_ALLOW_XTRACE=1$")
_CRED_FILE_RE = re.compile(
    r"(?<![*\w])(?:\.env(?![\w.])"
    r"|\.env(?=\.)(?!(?:\.[\w-]+)*\.(?:example|sample|template|dist)\b)"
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


def _recursive_candidates(directory: str) -> list[str]:
    found = glob.glob(os.path.join(glob.escape(directory), ".env*"))
    found += glob.glob(os.path.join(glob.escape(directory), "config.local.toml"))
    found += glob.glob(os.path.join(glob.escape(directory), "*", ".env*"))
    found += glob.glob(os.path.join(glob.escape(directory), "*", "config.local.toml"))
    return list(
        dict.fromkeys(p for p in found if os.path.isfile(p) and _is_cred_path(p))
    )


_SHELL_XTRACE_RE = re.compile(
    r"(?<![\w.\-])(?:ba|z|da|k)?sh(?:\s+--?[\w-]+)*?"
    r"\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)

_SET_XTRACE_RE = re.compile(
    r"(?<![\w.\-])set\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)

_XTRACEFD_RE = re.compile(r"\bBASH_XTRACEFD\b")

_NAMES_ONLY_STAGE_RE = re.compile(
    r"^\s*(?:cut\s+-d\s*['\"]?=['\"]?\s+-f\s*1(?![\d,\-])|wc\b"
    r"|sed\s+(?:-E\s+)?['\"]s([/|#])=\.\*\1)"
)

_GREP_COMMANDS = {"grep", "egrep", "fgrep", "rg"}

_NAME_PATTERN_RE = re.compile(r"^\^[A-Za-z0-9_\[\]+*?\-]*=?$")

_CAPTURE_RE = re.compile(r"\b\w+=\$\(")

_HEREDOC_RE = re.compile(
    r"^([^\n]*?)<<-?\s*(['\"]?)(\w+)\2[^\n]*\n.*?^\s*\3\s*$",
    re.DOTALL | re.MULTILINE,
)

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


def _strip_heredoc(match: re.Match[str]) -> str:
    if _SHELL_CONSUMER_RE.search(match.group(1)):
        return match.group(0)
    return match.group(1) + " "


def _strip_prose(command: str) -> str:
    command = _HEREDOC_RE.sub(_strip_heredoc, command)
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
    """Split on ; && || newline and |, ignoring separators inside quotes."""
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
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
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

    @property
    def pattern(self) -> str | None:
        return self.patterns[0] if self.patterns else None


_GREP_VALUE_OPTS = set("ABCmefdDgtM")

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


def _parse_grep(tokens: list[str]) -> _Grep:
    """Parse a grep/rg argv tail into flags, patterns and file args."""
    g = _Grep()
    explicit_pattern = False
    options = True
    args = iter(tokens)
    for tok in args:
        if options and tok == "--":
            options = False
            continue
        if options and tok.startswith("--"):
            name, eq, value = tok.partition("=")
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
            continue
        if options and tok.startswith("-") and len(tok) > 1:
            cluster = tok[1:]
            for idx, letter in enumerate(cluster):
                if letter not in _GREP_VALUE_OPTS:
                    g.letters += letter
                    continue
                g.letters += letter
                value = cluster[idx + 1 :] or next(args, "")
                if letter == "e":
                    g.patterns.append(value)
                    explicit_pattern = True
                elif letter == "f":
                    g.pattern_file = True
                elif letter == "d" and value == "recurse":
                    g.letters += "r"
                break
            continue
        if not explicit_pattern and not g.patterns and not g.pattern_file:
            g.patterns.append(tok)
        else:
            g.files.append(tok)
    return g


def _grep_parts(tokens: list[str]) -> tuple[str, str | None, list[str]]:
    """Return (flag letters, pattern, file args) for a grep/rg argv tail."""
    g = _parse_grep(tokens)
    return g.letters, g.pattern, g.files


def _command_tokens(stage: str) -> list[str] | None:
    try:
        lexer = shlex.shlex(stage, posix=True, punctuation_chars="()<>{}")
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
            "if",
            "while",
            "until",
        }:
            tokens = tokens[1:]
            continue
        wrapper = os.path.basename(tokens[0])
        if wrapper not in {"time", "timeout"}:
            break
        args = tokens[1:]
        while args and args[0].startswith("-"):
            option = args.pop(0)
            if option == "--":
                break
            if (
                option
                in {
                    "-s",
                    "--signal",
                    "-k",
                    "--kill-after",
                    "-f",
                    "--format",
                    "-o",
                    "--output",
                }
                and args
            ):
                args.pop(0)
        tokens = args[1:] if wrapper == "timeout" and args else args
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
    return tokens


def _stage_reads_cred_file(stage: str) -> bool:
    """A grep pattern that mentions `.env` is not a read of `.env`."""
    if not _CRED_FILE_RE.search(stage):
        return False
    tokens = _command_tokens(stage)
    if not tokens:
        return False
    if tokens[0] not in _GREP_COMMANDS:
        return any(_CRED_FILE_RE.search(token) for token in tokens[1:])
    _letters, _pattern, files = _grep_parts(tokens[1:])
    return any(_CRED_FILE_RE.search(f) for f in files)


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


def _dumps_environment(command: str) -> bool:
    for stages in _split_pipelines(command):
        if _CAPTURE_RE.search("|".join(stages)):
            continue
        for i, stage in enumerate(stages):
            if _stage_dumps_env(stage) and not _names_only_after(stages[i + 1 :]):
                return True
    return False


def _grep_is_names_only(stage: str) -> bool:
    """True when a grep/rg stage prints only names, counts, paths or nothing."""
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _GREP_COMMANDS:
        return False
    parsed = _parse_grep(tokens[1:])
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
        "o" in parsed.letters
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


def _python_regexes(pattern: str, letters: str) -> list[re.Pattern[str]] | None:
    """Best-effort grep pattern → Python regex (both BRE and ERE readings)."""
    flags = re.IGNORECASE if "i" in letters else 0
    if "F" in letters:
        sources = [re.escape(pattern)]
    else:
        ere = pattern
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


def _value_lines(lines: list[str]) -> list[str]:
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
        out.append(ln)
        value = ln.partition("=")[2].lstrip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            text = re.sub(r"\\.", "", value) if quote == '"' else value
            if text.count(quote) % 2 == 1:
                open_quote = quote
    return out


def _pattern_hits_values(g: _Grep, path: str) -> bool:
    """True when grep would print a NAME=value line of a credential file."""
    if g.pattern_file or "v" in g.letters or not g.patterns:
        return True
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False  # grep cannot read it either
    value_lines = _value_lines(lines)
    for pattern in g.patterns:
        regexes = _python_regexes(pattern, g.letters)
        if regexes is None:
            return True
        if any(rx.search(ln) for rx in regexes for ln in value_lines):
            return True
    return False


def _stage_reaches_cred_file(stage: str, cwd: str) -> bool:
    """A glob or recursive grep reaches a credential file it never names."""
    tokens = _command_tokens(stage)
    if not tokens:
        return False
    # Past a command substitution the real argv is unknowable: `$(find . -prune`
    # would otherwise parse as `-r` over `.`.
    for idx, tok in enumerate(tokens):
        if "$(" in tok or "`" in tok:
            tokens = tokens[:idx]
            break
    if not tokens:
        return False
    is_grep = tokens[0] in _GREP_COMMANDS
    g = _parse_grep(tokens[1:]) if is_grep else None
    if g is not None:
        args = g.files
    else:
        args = [t for t in tokens[1:] if not t.startswith("-")]
    reached: list[str] = []
    for arg in args:
        path = _abspath(arg, cwd)
        if _GLOB_CHARS_RE.search(arg):
            reached += [p for p in glob.glob(path) if _is_cred_path(p)]
    if g is not None:
        recursive = (
            (tokens[0] != "rg" and bool(set(g.letters) & set("rR")))
            or any(o.split("=")[0] == "--recursive" for o in g.long_opts)
            or (
                tokens[0] == "rg"
                # rg skips hidden and gitignored files unless told both.
                and (
                    g.letters.count("u") >= 2
                    or (
                        ("." in g.letters or "--hidden" in g.long_opts)
                        and (
                            "u" in g.letters
                            or bool(
                                {"--no-ignore", "--no-ignore-vcs"} & set(g.long_opts)
                            )
                        )
                    )
                )
            )
        )
        if recursive:
            includes, excludes, exclude_dirs = _grep_filters(g)
            for arg in g.files or ["."]:
                directory = _abspath(arg, cwd)
                if not os.path.isdir(directory):
                    continue
                for cand in _recursive_candidates(directory):
                    name = os.path.basename(cand)
                    rel_dirs = os.path.relpath(os.path.dirname(cand), directory).split(
                        os.sep
                    )
                    if includes and not any(fnmatch.fnmatch(name, p) for p in includes):
                        continue
                    if any(fnmatch.fnmatch(name, p) for p in excludes):
                        continue
                    if any(
                        fnmatch.fnmatch(d, p) for d in rel_dirs for p in exclude_dirs
                    ):
                        continue
                    reached.append(cand)
    if not reached:
        return False
    if g is None:
        return True
    return any(_pattern_hits_values(g, p) for p in reached)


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
        segment = "|".join(stages)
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
        if _CAPTURE_RE.search(segment):
            continue
        literal = bool(_CRED_FILE_RE.search(segment))
        for i, stage in enumerate(stages):
            tokens = _command_tokens(stage)
            if _find_prints_credential_values(stage) and not _names_only_after(
                stages[i + 1 :]
            ):
                return True
            if not tokens or tokens[0] not in _READERS:
                continue
            if not (
                (literal and _stage_reads_cred_file(stage))
                or any(
                    _stage_reaches_cred_file(stage, possible)
                    for possible in possible_cwds
                )
            ):
                continue
            if _grep_is_names_only(stage):
                continue
            if _names_only_after(stages[i + 1 :]):
                continue
            return True
    return False


def _names_only_after(later_stages: list[str]) -> bool:
    return any(
        _NAMES_ONLY_STAGE_RE.search(later) or _grep_is_names_only(later)
        for later in later_stages
    )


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


def _substitution_bodies(text: str) -> list[str]:
    """Extract literal command substitutions, preserving quoted data as data."""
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
        elif quote is None and char in "'\"":
            quote = char
        i += 1
    return bodies


def _printed_substitution_values(stage: str, cwd: str, level: int = 0) -> bool:
    if level >= 32:
        return False
    if re.match(r"^\s*\w+=\$\(", stage):
        return False
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _READERS | {"echo", "printf", "git", "gh"}:
        return False
    return any(
        _prints_credential_values(body, cwd)
        or _printed_substitution_values(body, cwd, level + 1)
        for body in _substitution_bodies(stage)
    )


def evaluate(command: str, cwd: str | None = None) -> str | None:
    """Return a refusal reason, without executing the inspected command."""
    try:
        current_cwd = cwd or os.getcwd()
    except OSError:
        current_cwd = "/"
    for match in _HEREDOC_RE.finditer(command):
        if (
            not match.group(2)
            and not _leading_override(match.group(1), _READ_OVERRIDE_RE)
            and _printed_substitution_values(match.group(0), current_cwd)
        ):
            return READ_REASON
    command = _strip_prose(command)
    possible_cwds = {current_cwd}
    for stages in _split_pipelines(command):
        segment = "|".join(stages)
        if not segment.strip():
            continue
        if _uses_xtrace(_strip_quoted_data(segment)) and not _leading_override(
            stages[0], _XTRACE_OVERRIDE_RE
        ):
            return _XTRACE_REASON
        if _leading_override(stages[0], _READ_OVERRIDE_RE):
            continue
        if any(
            any(
                _printed_substitution_values(stage, possible)
                for possible in possible_cwds
            )
            and not _names_only_after(stages[i + 1 :])
            for i, stage in enumerate(stages)
        ):
            return READ_REASON
        if any(
            _prints_credential_values(segment, possible) for possible in possible_cwds
        ):
            return READ_REASON
        if _dumps_environment(segment):
            return _ENV_DUMP_REASON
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

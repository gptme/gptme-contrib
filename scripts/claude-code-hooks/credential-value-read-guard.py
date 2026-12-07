#!/usr/bin/env python3
"""Deny Bash tool calls that print credential values into the model context.

Tool output goes straight into the conversation and to its provider, so a
printed key is exposed even if nothing else reads it.
The advisory lesson ``never-print-credential-values-into-context`` did not
stop a recurrence: an agent session ran a task probe under
``bash -x``, and xtrace echoed an API token from ``.env``
past a ``grep -vi token`` output filter.

Denied shapes:

- xtrace: ``bash -x`` / ``sh -eux`` / ``set -x`` / ``set -o xtrace`` /
  ``BASH_XTRACEFD``. The command line cannot show whether the traced script
  loads secrets, so xtrace is denied outright. Override: ``AGENT_ALLOW_XTRACE=1``.
- Value-printing reads of ``.env`` / ``config.local.toml`` with
  grep/cat/head/tail/sed/awk/less/more/rg/bat, unless the pipeline reduces
  output to names or counts (``grep -oE '^[A-Z_]+='``,
  ``grep -l/-c/-q``, ``wc``) or the read is captured into a variable.
  ``source .env`` / ``. .env`` are never matched.
  Override: ``AGENT_ALLOW_CREDENTIAL_READ=1``.
- Recognized raw unit/drop-in reads containing ``Environment=`` (including
  commented/continued assignments), ``systemctl cat`` and default/environment
  ``systemctl show`` output. Explicit nonsecret properties/directives without
  grep context, names/counts reductions and the read override remain allowed.
  This is bounded explicit-path/glob inspection, not recursive unit discovery.
- The same reads when a glob argument (``dotfiles/.config/gptme/*.toml``) or
  ``grep -r`` over a directory reaches a credential file without naming it.
  A session printed a key through ``grep -n NAME -r ... dir/*.toml``.
  Reached files only count when the grep pattern matches one of their
  ``NAME=value`` lines, so ordinary ``grep -rn foo .`` searches stay allowed.
  Recursion checks shallow candidates plus an hourly names-only path index,
  never a full walk in the hook. Missing, malformed or >3h-old indexes leave
  shallow coverage only. New deep files wait for refresh; pruned directories
  and directory symlinks remain coverage exclusions. See this directory's README.
- Local ``sh -c '...'`` scripts get the same bounded path/reach checks as
  direct reads, including configured secret globs, up to four nested shells.
- Remote reads: the command an ``ssh HOST '...'`` or ``pct exec N -- ...``
  runs gets the literal-name checks (no local reach checks),
  plus CMaNGOS ``mangosd.conf`` / ``realmd.conf`` / ``.mangos-db-pw`` reads
  that can print a ``*DatabaseInfo`` line. A session printed
  a game-server DB password with ``ssh ... 'grep -i Logs .../mangosd.conf'``.
- ``strace ... -v`` (prints every child's environment) unless started from
  ``env -i``.
- Inline Python (``python -c``, heredoc, ``uv run``) that calls
  ``collect_secret_literals()`` without reducing it to a count. The function
  returns the raw live secret values; a gptme PM session printed 23 of them
  while debugging the vendored redactor (2026-11-07, trajectory-secret-exposure).
  ``len(...)`` / ``bool(...)`` / ``any(...)`` wrappers remain allowed.

Fails open on any payload it cannot read.
"""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shlex
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

# AGENT_* names are canonical; BOB_* are accepted as aliases.
# Overrides must be explicit leading assignments, never quoted prose/arguments.
_OVERRIDE_PREFIX = r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;'\"|&]+\s+)*"
_XTRACE_OVERRIDE_RE = re.compile(
    _OVERRIDE_PREFIX + r"(?:AGENT|BOB)_ALLOW_XTRACE=1(?=\s|$)"
)
_READ_OVERRIDE_RE = re.compile(
    _OVERRIDE_PREFIX + r"(?:AGENT|BOB)_ALLOW_CREDENTIAL_READ=1(?=\s|$)"
)

# A shell invoked with an option cluster containing x. The lookbehind keeps
# `./run.sh -x` (script argument) out while allowing `/bin/bash -x`.
_SHELL_XTRACE_RE = re.compile(
    r"(?<![\w.\-])(?:ba|z|da|k)?sh(?:\s+--?[\w-]+)*?"
    r"\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)
_SET_XTRACE_RE = re.compile(
    r"(?<![\w.\-])set\s+(?:-[A-Za-z]*x[A-Za-z]*\b|-o\s+xtrace\b)"
)
_XTRACEFD_RE = re.compile(r"\bBASH_XTRACEFD\b")

# `*.env` / `--include=*.env` are globs, not credential files.
_CRED_FILE_RE = re.compile(
    r"(?<![*\w])(?:\.env(?![\w.])"
    r"|\.env(?=\.)(?!(?:\.[\w-]+)*\.(?:example|sample|template|test)\b)"
    r"|config\.local\.toml\b)"
)
_READER_COMMANDS = {
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "cat",
    "head",
    "tail",
    "sed",
    "awk",
    "less",
    "more",
    "bat",
}
# cut/sed line redactions pass multiline credential continuations through.
# Only count-only or explicitly name-selecting stages are safe reductions.
_NAMES_ONLY_STAGE_RE = re.compile(r"^\s*wc\b")
_GREP_COMMANDS = {"grep", "egrep", "fgrep", "rg"}
# `grep -o` prints only assignment names when its pattern is anchored at line
# start, built from name characters and ends in `=` (`^[A-Z_]+=`, `^KEY=`).
# Anything that can reach past `=` (`.`, other escapes, other negated
# classes) is treated as value-printing.
_NAME_PATTERN_RE = re.compile(r"^\^[A-Za-z0-9_\[\]+*?\-]*=?$")

# Heredoc bodies are prose (file contents) unless the heredoc feeds a shell,
# in which case the body is executed and must be checked.
_HEREDOC_RE = re.compile(
    r"^([^\n]*?)<<-?\s*(['\"]?)(\w+)\2[^\n]*\n.*?^\s*\3\s*$",
    re.DOTALL | re.MULTILINE,
)
_SHELL_CONSUMER_RE = re.compile(
    r"(?<![\w.\-])(?:(?:ba|z|da|k)?sh|ssh|sudo|su|xargs|source|exec|eval)\b"
)
# Short -m/-F flags are also grep options, not reliably prose arguments.
_PROSE_ARG_RE = re.compile(
    r"(?:--body|--title|--notes|--message|--body-file)\s+"
    r"(?:\"(?:[^\"\\]|\\.)*\"|'[^']*')"
)

_STRACE_VERBOSE_RE = re.compile(r"\bstrace\b(?:\s+\S+)*?\s+-[A-Za-z]*v[A-Za-z]*\b")
_ENV_SCRUB_RE = re.compile(r"\benv\s+-i\b")

_XTRACE_REASON = (
    "⛔ xtrace (bash -x / set -x) prints every expanded variable, including "
    "credentials loaded from .env, into this transcript ("
    "a session leaked an API token this way past a grep -v filter). "
    "Debug with targeted echo of non-secret values instead. If xtrace is "
    "genuinely needed on a secret-free command, prefix AGENT_ALLOW_XTRACE=1."
)
_READ_REASON = (
    "⛔ This prints credential values from .env / config.local.toml into the "
    "transcript "
    "Print names only: grep -oE '^[A-Z_]+=' FILE; check "
    'presence/length with [ -n "${VAR:-}" ] && echo set. If the output '
    "provably contains no values, prefix AGENT_ALLOW_CREDENTIAL_READ=1."
)
_ENV_DUMP_REASON = (
    "⛔ This dumps the process environment (env / printenv / export -p / "
    "declare -x / set) and a filter stage still prints values, so live keys "
    "reach the transcript (2026-10-26: `env | rg -i OPENROUTER` in a gptme PM "
    "session printed OPENROUTER_API_KEY). List names with `compgen -e` or "
    "`env | grep -oE '^[A-Z_]+='`; check one value's presence with "
    '[ -n "${VAR:-}" ] && echo set. Known non-secret launcher variables: name '
    "them, e.g. `printenv CASCADE_SELECTED_ID CASCADE_COORDINATION_KEY`. If the "
    "output provably contains no values, prefix AGENT_ALLOW_CREDENTIAL_READ=1."
)
_SECRET_LITERALS_RE = re.compile(
    r"(\b(?:len|bool|any|all)\(\s*)?(?:[\w.]+\.)?\bcollect_secret_literals\s*\("
)
_PYTHON_RUN_RE = re.compile(r"\bpython[0-9.]*\b|\buv\s+run\b|\bipython\b")
_SECRET_LITERALS_REASON = (
    "⛔ collect_secret_literals() returns the raw live secret values (every "
    ".env / config token); printing or returning it puts them in this "
    "transcript (2026-11-07: a gptme PM session printed 23 while debugging the "
    "vendored redactor). Reduce it first: len(collect_secret_literals()), or "
    "test redaction against a synthetic value via MY_TEST_API_KEY. If the "
    "output provably contains no values, prefix AGENT_ALLOW_CREDENTIAL_READ=1."
)
_STRACE_REASON = (
    "⛔ strace -v prints every child's full environment, including credentials. "
    'Start from a scrubbed environment: env -i PATH="$PATH" HOME="$HOME" strace ...'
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


# Quoted strings are data (grep patterns, echo text) unless they are a `-c` script.
_QUOTED_RE = re.compile(r"(-c\s+)?(\"(?:[^\"\\]|\\.)*\"|'[^']*')")


def _strip_quoted_data(command: str) -> str:
    return _QUOTED_RE.sub(lambda m: m.group(0) if m.group(1) else " ", command)


def _strip_heredoc(match: re.Match[str]) -> str:
    if _SHELL_CONSUMER_RE.search(match.group(1)):
        return match.group(0)
    return match.group(1) + " "


def _strip_prose(command: str) -> str:
    return _PROSE_ARG_RE.sub(" ", _HEREDOC_RE.sub(_strip_heredoc, command))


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
        elif ch == "\\" and i + 1 < len(command):
            # An unquoted escape makes the next character literal (or removes
            # a backslash-newline pair); it must not open quotes or split stages.
            if command[i + 1] != "\n":
                buf.append(command[i : i + 2])
            i += 2
            continue
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif command.startswith(("&&", "||"), i) or ch in ";\n":
            stages.append("".join(buf))
            segments.append(stages)
            stages, buf = [], []
            i += 2 if ch in "&|" else 1
            continue
        elif (
            ch == "&"
            and not command.startswith("&>", i)
            and (i == 0 or command[i - 1] not in "<>")
        ):
            stages.append("".join(buf))
            segments.append(stages)
            stages, buf = [], []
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
        # Without a literal assignment delimiter, even name characters may be
        # a secret's continuation line. Negated classes can consume values too.
        normalized = alt.replace("\\s", "")
        if (
            not normalized.endswith("=")
            or "[^" in normalized
            or not _NAME_PATTERN_RE.fullmatch(normalized)
        ):
            return False
    return True


@dataclass
class _Grep:
    letters: str = ""
    patterns: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    long_opts: list[str] = field(default_factory=list)
    pattern_file: bool = False

    @property
    def pattern(self) -> str | None:
        return self.patterns[0] if self.patterns else None


# Short options whose value is the next token (or the rest of the cluster).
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
}


def _parse_grep(tokens: list[str]) -> _Grep:
    """Parse a grep/rg argv tail into flags, patterns and file args."""
    g = _Grep()
    explicit_pattern = False
    args = iter(tokens)
    for tok in args:
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if name in _GREP_LONG_VALUE_OPTS and not eq:
                value = next(args, "")
            g.long_opts.append(f"{name}={value}" if eq or value else name)
            if name == "--regexp":
                g.patterns.append(value)
                explicit_pattern = True
            elif name == "--file":
                g.pattern_file = True
            continue
        if tok.startswith("-") and len(tok) > 1:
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
        tokens = shlex.split(stage.lstrip().lstrip("({"))
    except ValueError:
        return None
    while tokens and (
        re.match(r"^\w+=", tokens[0])
        or tokens[0]
        in {
            "(",
            "{",
            "if",
            "then",
            "elif",
            "else",
            "do",
            "while",
            "until",
            "!",
            "timeout",
        }
    ):
        tokens = tokens[2:] if tokens[0] == "timeout" else tokens[1:]
    return tokens


def _is_reader(stage: str) -> bool:
    tokens = _command_tokens(stage)
    return bool(tokens and tokens[0] in _READER_COMMANDS)


def _stage_reads_cred_file(stage: str) -> bool:
    """A grep pattern that mentions `.env` is not a read of `.env`."""
    if not _CRED_FILE_RE.search(stage):
        return False
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _GREP_COMMANDS:
        return True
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
        for i, stage in enumerate(stages):
            if _stage_dumps_env(stage) and not _names_only_after(stages[i + 1 :]):
                return True
    return False


def _grep_is_names_only(stage: str) -> bool:
    """True when a grep/rg stage prints only names, counts, paths or nothing."""
    tokens = _command_tokens(stage)
    if not tokens or tokens[0] not in _GREP_COMMANDS:
        return False
    g = _parse_grep(tokens[1:])
    if set(g.letters) & (set("lcq") if tokens[0] == "rg" else set("lcqL")):
        return True
    return (
        "o" in g.letters
        and not g.pattern_file
        and bool(g.patterns)
        and all(_is_name_pattern(pattern) for pattern in g.patterns)
    )


_GLOB_CHARS_RE = re.compile(r"[*?\[]")
# Known credential files that live deep in a tree a recursive grep may cover.
_KNOWN_CRED_FILES = ("~/.config/gptme/config.local.toml",)
_POSIX_CLASSES = {
    "[:alpha:]": "a-zA-Z",
    "[:upper:]": "A-Z",
    "[:lower:]": "a-z",
    "[:digit:]": "0-9",
    "[:alnum:]": "a-zA-Z0-9",
    "[:space:]": r"\s",
    "[:punct:]": r"!-/:-@\[-`{-~",
}


def _extra_secret_globs() -> list[str]:
    """Absolute globs from ``AGENT_SECRET_PATH_GLOBS`` (colon-separated).

    For secret files whose names the built-in patterns cannot recognize, e.g.
    ``~/.config/secrets/*.env``. ``*`` also matches ``/`` (fnmatch), so a
    glob errs toward covering more paths, never fewer.
    """
    raw = os.environ.get("AGENT_SECRET_PATH_GLOBS", "")
    return [
        os.path.normpath(os.path.expanduser(os.path.expandvars(g)))
        for g in raw.split(":")
        if g.strip()
    ]


def _matches_extra_secret_glob(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in _extra_secret_globs())


def _is_cred_path(path: str) -> bool:
    return bool(
        _CRED_FILE_RE.search("/" + os.path.basename(path))
    ) or _matches_extra_secret_glob(path)


def _abspath(arg: str, cwd: str) -> str:
    return os.path.normpath(
        os.path.join(cwd, os.path.expanduser(os.path.expandvars(arg)))
    )


_INDEX_MAX_AGE = 3 * 60 * 60
_INDEX_MAX_BYTES = 8 * 1024 * 1024
_INDEX_MAX_PATHS = 50_000
_INDEX_PRUNE = frozenset(
    {
        ".git",
        ".cache",
        ".npm",
        ".rustup",
        ".cargo",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "target",
    }
)


def _index_path() -> Path:
    raw = (
        os.environ.get("AGENT_CREDENTIAL_PATH_INDEX")
        or os.environ.get("BOB_CREDENTIAL_PATH_INDEX")  # legacy alias
        or "~/.cache/gptme/credential-path-index.json"
    )
    return Path(raw).expanduser()


def _indexed_paths() -> list[str]:
    """Load bounded names-only data. Never repair/refresh from a tool hook."""
    try:
        path = _index_path()
        if path.stat().st_size > _INDEX_MAX_BYTES:
            return []
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or data.get("version") != 1:
            return []
        generated = data.get("generated_at")
        if (
            not isinstance(generated, int | float)
            or not -300 <= time.time() - generated <= _INDEX_MAX_AGE
        ):
            return []
        paths = data.get("paths")
        if not isinstance(paths, list) or len(paths) > _INDEX_MAX_PATHS:
            return []
        return [
            p
            for p in paths
            if isinstance(p, str) and os.path.isabs(p) and _is_cred_path(p)
        ]
    except (OSError, ValueError, UnicodeError):
        return []


def refresh_index(
    roots: list[Path],
    *,
    output: Path | None = None,
    max_dirs: int = 50_000,
    max_seconds: float = 20,
    exclude_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Bounded names-only walk; never open candidate files or follow directory links.

    Partial scans are published with explicit metadata, not claimed complete.
    File symlinks are indexed by lexical name; directory links are not followed.
    """
    started = time.monotonic()
    found: set[str] = set()
    visited = errors = 0
    visited_paths: set[str] = set()
    truncated = False
    excluded = {str(p.resolve()) for p in exclude_roots}

    def onerror(_error: OSError) -> None:
        nonlocal errors
        errors += 1

    for root in roots:
        for directory, dirs, files in os.walk(
            root.resolve(), followlinks=False, onerror=onerror
        ):
            if (
                visited >= max_dirs
                or time.monotonic() - started >= max_seconds
                or len(found) >= _INDEX_MAX_PATHS
            ):
                truncated = True
                break
            if directory in visited_paths:
                dirs[:] = []
                continue
            visited_paths.add(directory)
            visited += 1
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in _INDEX_PRUNE
                and os.path.join(directory, d) not in excluded
                and not os.path.islink(os.path.join(directory, d))
            )
            for name in files:
                candidate = os.path.join(directory, name)
                if _is_cred_path(candidate):
                    found.add(candidate)
                    if len(found) >= _INDEX_MAX_PATHS:
                        truncated = True
                        break
        if truncated:
            break
    result: dict[str, Any] = {
        "version": 1,
        "generated_at": time.time(),
        "paths": sorted(found),
        "roots": [str(p.resolve()) for p in roots],
        "pruned_names": sorted(_INDEX_PRUNE),
        "excluded_roots": sorted(excluded),
        "directory_symlinks": "not-followed",
        "visited_dirs": visited,
        "scan_errors": errors,
        "truncated": truncated,
    }
    destination = output or _index_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=".credential-path-index-", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(result, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return result


def _recursive_candidates(directory: str) -> list[str]:
    found = glob.glob(os.path.join(glob.escape(directory), ".env*"))
    found += glob.glob(os.path.join(glob.escape(directory), "*", ".env*"))
    root = os.path.realpath(directory) + os.sep
    for known in _KNOWN_CRED_FILES:
        real = os.path.realpath(os.path.expanduser(known))
        if real.startswith(root):
            found.append(real)
    indexed_root = os.path.realpath(directory)
    for pattern in _extra_secret_globs():
        for candidate in glob.glob(pattern):
            real = os.path.realpath(candidate)
            if os.path.commonpath((indexed_root, real)) == indexed_root:
                found.append(candidate)  # unresolved: it is what the glob matches
    for candidate in _indexed_paths():
        # Components, not string prefixes: /tree/demo must not match /tree/dem.
        if os.path.commonpath((indexed_root, candidate)) == indexed_root:
            found.append(candidate)
    return list(
        dict.fromkeys(p for p in found if os.path.isfile(p) and _is_cred_path(p))
    )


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


def _pattern_hits_values(g: _Grep, path: str) -> bool:
    """True when grep would print a NAME=value line of a credential file."""
    if (
        g.pattern_file
        or "v" in g.letters
        or not g.patterns
        or set(g.letters) & set("ABC")
        or any(
            opt.partition("=")[0]
            in {"--context", "--before-context", "--after-context"}
            for opt in g.long_opts
        )
    ):
        return True
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return False  # grep cannot read it either
    value_lines = [ln for ln in lines if "=" in ln and not ln.lstrip().startswith("#")]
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
        elif _matches_extra_secret_glob(path):
            reached.append(path)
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


def _prints_credential_values(
    command: str, cwd: str | None = None, depth: int = 0
) -> bool:
    cwd = cwd or os.getcwd()
    for stages in _split_pipelines(command):
        segment = "|".join(stages)
        # `cd dir && grep -rn KEY .` resolves against dir, not the payload cwd.
        cd_tokens = _command_tokens(stages[0]) if len(stages) == 1 else None
        if cd_tokens and cd_tokens[0] in {"cd", "pushd"}:
            args = [t for t in cd_tokens[1:] if t == "-" or not t.startswith("-")]
            target = args[0] if args else "~"
            if target != "-":  # `cd -` goes somewhere unknowable; keep cwd
                cwd = _abspath(os.path.expandvars(target), cwd)
            continue
        literal = bool(_CRED_FILE_RE.search(segment))
        for i, stage in enumerate(stages):
            tokens = _command_tokens(stage)
            if (
                tokens
                and re.fullmatch(r"(?:ba|z|da|k)?sh", os.path.basename(tokens[0]))
                and depth < _REMOTE_DEPTH
            ):
                script = _unwrap_remote(tokens)
                if script is not None:
                    nested = "|".join([script, *stages[i + 1 :]])
                    if (
                        _prints_credential_values(nested, cwd, depth + 1)
                        or _dumps_environment(nested)
                        or _prints_systemd_environment(nested, cwd)
                    ):
                        return True
            if not _is_reader(stage):
                continue
            if not (
                (literal and _stage_reads_cred_file(stage))
                or _stage_reaches_cred_file(stage, cwd)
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


# CMaNGOS confs carry the DB password inside `*DatabaseInfo` lines. Session
# 83c6 (2026-12-02) printed it with `grep -i Logs .../mangosd.conf` over ssh.
_MANGOS_CRED_FILE_RE = re.compile(
    r"(?<![*\w.])(?:mangosd\.conf|realmd\.conf|\.mangos-db-pw)(?![\w.])"
)
_MANGOS_VALUE_LINES = tuple(
    f'{key}DatabaseInfo = "127.0.0.1;3306;mangos;value;db"'
    for key in ("Login", "World", "Character", "Logs")
)
# ssh options whose value is the next token.
_SSH_VALUE_OPTS = set("bcDEeFIiJLlmOopQRSWw")
_REMOTE_DEPTH = 4


def _mangos_stage_prints_values(stage: str) -> bool:
    """A read of a CMaNGOS conf that can print a `*DatabaseInfo` line."""
    tokens = _command_tokens(stage)
    if not tokens or not any(_MANGOS_CRED_FILE_RE.search(t) for t in tokens[1:]):
        return False
    if tokens[0] not in _GREP_COMMANDS:
        return True
    g = _parse_grep(tokens[1:])
    if not any(_MANGOS_CRED_FILE_RE.search(f) for f in g.files):
        return False  # the conf name is the pattern, not a file read
    if g.pattern_file or "v" in g.letters or not g.patterns:
        return True
    for pattern in g.patterns:
        regexes = _python_regexes(pattern, g.letters)
        if regexes is None or any(
            rx.search(line) for rx in regexes for line in _MANGOS_VALUE_LINES
        ):
            return True
    return False


def _prints_mangos_values(command: str) -> bool:
    for stages in _split_pipelines(command):
        for i, stage in enumerate(stages):
            if not _is_reader(stage):
                continue
            if not _mangos_stage_prints_values(stage):
                continue
            if _grep_is_names_only(stage) or _names_only_after(stages[i + 1 :]):
                continue
            return True
    return False


def _unwrap_remote(tokens: list[str]) -> str | None:
    """Return the command an `ssh`/`pct exec`/`sh -c` argv runs, if any."""
    if not tokens:
        return None
    word = os.path.basename(tokens[0])
    if word == "ssh":
        rest = iter(tokens[1:])
        for tok in rest:
            if tok.startswith("-") and len(tok) > 1:
                if tok[-1] in _SSH_VALUE_OPTS and len(tok) == 2:
                    next(rest, None)
                continue
            remote = list(rest)  # the host was `tok`
            return " ".join(remote) or None
        return None
    if word == "pct" and len(tokens) > 2 and tokens[1] == "exec":
        if "--" in tokens:
            remote = tokens[tokens.index("--") + 1 :]
            return shlex.join(remote) if remote else None
        return None
    if re.fullmatch(r"(?:ba|z|da|k)?sh", word):
        for i, option in enumerate(tokens[1:], 1):
            if option in {"-o", "+o", "-O", "+O"}:
                # These flags consume the next word, not a command string.
                continue
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", option):
                return tokens[i + 1] if i + 1 < len(tokens) else None
            if not option.startswith(("-", "+")) and (
                i == 1 or tokens[i - 1] not in {"-o", "+o", "-O", "+O"}
            ):
                break  # script filename, not shell options
    return None


def _remote_commands(command: str, depth: int = 0) -> list[str]:
    """Commands run through ssh / pct exec / sh -c, with local later stages."""
    if depth >= _REMOTE_DEPTH:
        return []
    found: list[str] = []
    for stages in _split_pipelines(command):
        for i, stage in enumerate(stages):
            remote = _unwrap_remote(_command_tokens(stage) or [])
            if not remote:
                continue
            # `ssh h 'grep K f' | cut -d= -f1` reduces locally.
            joined = "|".join([remote, *stages[i + 1 :]])
            found.append(joined)
            found += _remote_commands(remote, depth + 1)
    return found


def _remote_prints_credential_values(command: str) -> bool:
    """Literal-name checks only: a remote path says nothing about local files."""
    for remote in _remote_commands(command):
        if _prints_mangos_values(remote):
            return True
        for stages in _split_pipelines(remote):
            for i, stage in enumerate(stages):
                if not _is_reader(stage):
                    continue
                if not _stage_reads_cred_file(stage):
                    continue
                if _grep_is_names_only(stage) or _names_only_after(stages[i + 1 :]):
                    continue
                return True
    return False


_SYSTEMD_REASON = (
    "⛔ This systemd diagnostic can print inline Environment values, including "
    "credentials in active or commented directives. Inspect explicit nonsecret "
    "properties (systemctl show -p ActiveState -p Result) or grep an anchored "
    "nonsecret directive without context. Names/counts-only reduction is allowed. "
    "Use AGENT_ALLOW_CREDENTIAL_READ=1 only for an explicitly reviewed secret-free read."
)
_UNIT_SUFFIXES = {".service", ".socket", ".timer", ".target", ".conf"}


def _systemctl_prints_environment(tokens: list[str]) -> bool:
    if Path(tokens[0]).name != "systemctl":
        return False
    args = tokens[1:]
    if "cat" in args:
        return True
    if "show" not in args:
        return False
    properties: list[str] = []
    for i, arg in enumerate(args):
        if arg in {"-p", "--property"}:
            properties.extend(args[i + 1].split(",") if i + 1 < len(args) else [])
        elif arg.startswith("--property="):
            properties.extend(arg.partition("=")[2].split(","))
        elif arg.startswith("-p") and len(arg) > 2:
            properties.extend(arg[2:].split(","))
    return not properties or any(prop.startswith("Environment") for prop in properties)


def _unit_read_prints_environment(tokens: list[str], cwd: str) -> bool:
    """Inspect bounded explicit unit paths/globs, never query live unit values."""
    grep = _parse_grep(tokens[1:]) if tokens[0] in _GREP_COMMANDS else None
    args = grep.files if grep else tokens[1:]
    for arg in args:
        if arg.startswith("-"):
            continue
        path = _abspath(arg, cwd)
        candidates = glob.glob(path) if _GLOB_CHARS_RE.search(arg) else [path]
        for candidate in candidates:
            unit = Path(candidate)
            if unit.suffix not in _UNIT_SUFFIXES or not unit.is_file():
                continue
            try:
                # Refuse oversized diagnostics rather than read unbounded files.
                if unit.stat().st_size > 1_000_000:
                    return True
                text = unit.read_text(errors="replace")
            except OSError:
                continue  # the reader cannot read this path either
            sensitive_lines: list[str] = []
            continued = False
            for line in text.splitlines():
                sensitive = continued or bool(
                    re.match(r"^\s*[#;]?\s*Environment\s*=", line)
                )
                if sensitive:
                    sensitive_lines.append(line)
                continued = sensitive and line.rstrip().endswith("\\")
            if not sensitive_lines:
                continue
            if grep is None or grep.pattern_file or "v" in grep.letters:
                return True
            # Context can include a secret even when the selected line is safe.
            if set(grep.letters) & set("ABC") or any(
                option.startswith(("--context", "--before-context", "--after-context"))
                for option in grep.long_opts
            ):
                return True
            for pattern in grep.patterns:
                regexes = _python_regexes(pattern, grep.letters)
                if regexes is None or any(
                    rx.search(line) for rx in regexes for line in sensitive_lines
                ):
                    return True
    return False


def _prints_systemd_environment(command: str, cwd: str) -> bool:
    for stages in _split_pipelines(command):
        cd = _command_tokens(stages[0]) if len(stages) == 1 else None
        if cd and cd[0] in {"cd", "pushd"}:
            if len(cd) > 1 and cd[1] != "-":
                cwd = _abspath(os.path.expandvars(cd[1]), cwd)
            continue
        for i, stage in enumerate(stages):
            tokens = _command_tokens(stage)
            if not tokens or _grep_is_names_only(stage):
                continue
            if _names_only_after(stages[i + 1 :]):
                continue
            if _systemctl_prints_environment(tokens) or (
                _is_reader(stage) and _unit_read_prints_environment(tokens, cwd)
            ):
                return True
    return False


def check(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command", "")
    if not isinstance(command, str):
        return None
    # A prefix authorizes this pipeline, not unrelated later commands. For a
    # multi-command override, explicitly wrap the reviewed script in sh -c.
    single_pipeline = len(_split_pipelines(command)) == 1
    read_override = single_pipeline and bool(_READ_OVERRIDE_RE.search(command))
    xtrace_override = single_pipeline and bool(_XTRACE_OVERRIDE_RE.search(command))
    # Checked on the raw text: the call lives inside a heredoc or ``-c`` string.
    if (
        _PYTHON_RUN_RE.search(command)
        and any(m.group(1) is None for m in _SECRET_LITERALS_RE.finditer(command))
        and not read_override
    ):
        return _deny(_SECRET_LITERALS_REASON)
    command = _strip_prose(command)
    if _uses_xtrace(_strip_quoted_data(command)) and not xtrace_override:
        return _deny(_XTRACE_REASON)
    cwd = payload.get("cwd")
    if (
        _prints_credential_values(command, cwd if isinstance(cwd, str) else None)
        and not read_override
    ):
        return _deny(_READ_REASON)
    if not read_override and (
        _prints_mangos_values(command) or _remote_prints_credential_values(command)
    ):
        return _deny(_READ_REASON)
    if _dumps_environment(command) and not read_override:
        return _deny(_ENV_DUMP_REASON)
    if not read_override and _prints_systemd_environment(
        command, cwd if isinstance(cwd, str) else os.getcwd()
    ):
        return _deny(_SYSTEMD_REASON)
    if _STRACE_VERBOSE_RE.search(command) and not _ENV_SCRUB_RE.search(command):
        return _deny(_STRACE_REASON)
    return None


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--refresh-index":
        # Explicit CLI only. Hourly maintenance calls this outside PreToolUse.
        # Scan the caller's checkout (cwd) before broad home discovery can exhaust
        # the budget; pass explicit roots to choose another order.
        roots = [Path(p).expanduser() for p in sys.argv[2:]]
        if not roots:
            home = Path.home().resolve()
            cwd = Path.cwd().resolve()
            # A service may start at / (or /home). Do not spend the shared
            # budget scanning home ancestors before reaching the user's files.
            roots = [home / ".config", home]
            if cwd != home and cwd not in home.parents:
                roots.insert(0, cwd)
        refreshed = refresh_index(roots, exclude_roots=(Path.home() / "data",))
        print(
            json.dumps(
                {k: refreshed[k] for k in ("visited_dirs", "scan_errors", "truncated")}
                | {"indexed_paths": len(refreshed["paths"])}
            )
        )
        return 0
    try:
        payload = json.load(sys.stdin)
        result = check(payload) if isinstance(payload, dict) else None
        if result is not None:
            json.dump(result, sys.stdout)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

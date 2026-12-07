#!/usr/bin/env python3
"""Deny masked verification before commits, or masked claims before later work.

A shell pipeline exits with the status of its last stage, and the Claude Code
Bash tool runs without ``pipefail``. So in

    pytest tests/ -q | tail -1 && ruff check x.py && git-safe-commit ...

``&&`` sees ``tail``'s exit 0 and the commit lands even when pytest is red.
An agent session did exactly this and master stayed red until a
follow-up fix. An advisory lesson
describes the shape and did not prevent it: the lesson is keyword-matched, the
slip is structural.

The commit happens inside the same tool call, so a warning is too late: deny.
Allowed: ``set -o pipefail`` earlier in the command, an immediate successful
``PIPESTATUS[0]`` test gating the remaining ``&&`` chain for a two-stage pipeline,
or no commit/push verb after the piped verification. A piped coordination claim
followed by any later command is also denied: a masked DENIED must not authorize
an edit. Standalone piped claims are allowed. Fails open.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from typing import Any, Mapping

# Commands whose exit status is the point of running them.
_VERIFY_WORDS = {
    "pytest",
    "py.test",
    "ruff",
    "mypy",
    "pyright",
    "prek",
    "pre-commit",
    "shellcheck",
    "tsc",
    "eslint",
}
_MAKE_TARGET_RE = re.compile(r"^(?:test\S*|typecheck|lint\S*|check|master-health|ci)$")
_PKG_SUBCMDS = {"test", "lint", "typecheck", "check"}
_CARGO_SUBCMDS = {"test", "clippy", "check", "build"}

# Commands that must not run after an unchecked verification.
_GATED_WORDS = {"git-safe-commit", "git-safe-push-master"}
_GIT_GATED_SUBCMDS = {"commit", "push"}
_GH_PR_GATED = {"create", "merge"}
_GIT_VALUE_OPTS = frozenset({"-C", "-c"})

_KEYWORDS = {
    "if",
    "then",
    "else",
    "elif",
    "do",
    "while",
    "until",
    "!",
    "{",
    "(",
    "time",
}
_PASSTHROUGH = {"env", "nice", "command", "exec", "nohup", "stdbuf", "ionice"}
_UV_VALUE_OPTS = {
    "--package",
    "--with",
    "--python",
    "-p",
    "--project",
    "--directory",
    "--extra",
    "--group",
    "--env-file",
}
_TIMEOUT_VALUE_OPTS = {"-k", "-s", "--kill-after", "--signal"}
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PIPEFAIL_RE = re.compile(
    r"\bset\s+(?:-[A-Za-z]*o\s+|-o\s+)pipefail\b|\bset\s+-[A-Za-z]*\s+-o\s+pipefail\b"
)

_REASON = (
    "Blocked: `{verify}` is piped into `{consumer}` and a later step runs "
    "`{gated}` without a reliable success gate. A pipeline normally exits with "
    "its LAST stage's status; pipefail alone does not stop later ;/||/& commands. "
    "This can commit failed verification or bypass a denied work claim.\n"
    "Fix one of: split into two Bash calls and read the result first; or "
    '`cmd > "$CLAUDE_JOB_DIR/tmp/v.log" 2>&1 && <next-command>` then inspect the log; '
    "or prefix `set -o pipefail;` AND join subsequent work with `&&`.\n"
    "Use pipefail with success gating or check PIPESTATUS before committing."
)


_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def _skip_heredoc_body(command: str, i: int, delim: str) -> int:
    """From index ``i`` (just past the ``<<DELIM`` word), return the index after the terminator line."""
    nl = command.find("\n", i)
    if nl == -1:
        return len(command)
    i = nl + 1
    while i < len(command):
        nl = command.find("\n", i)
        line = command[i:] if nl == -1 else command[i:nl]
        i = len(command) if nl == -1 else nl + 1
        if line.strip() == delim:
            break
    return i


def _skip_construct(command: str, i: int) -> int:
    """Return the index just past the quote/escape/substitution starting at ``i``."""
    n = len(command)
    c = command[i]
    if c == "\\":
        return min(i + 2, n)
    if c == "'":
        j = command.find("'", i + 1)
        return n if j == -1 else j + 1
    if c == "`":
        j = i + 1
        while j < n and command[j] != "`":
            j += 2 if command[j] == "\\" else 1
        return min(j + 1, n)
    if c == '"':
        j = i + 1
        while j < n and command[j] != '"':
            if command[j] == "\\":
                j += 2
            elif command.startswith("$(", j) or command[j] == "`":
                j = _skip_construct(command, j)
            else:
                j += 1
        return min(j + 1, n)
    # $( ... ) with nesting, quotes and heredocs inside.
    depth, j = 1, i + 2
    while j < n:
        ch = command[j]
        if ch in "\\'\"`" or command.startswith("$(", j):
            j = _skip_construct(command, j)
            continue
        m = _HEREDOC_RE.match(command, j) if command.startswith("<<", j) else None
        if m:
            j = _skip_heredoc_body(command, m.end(), m.group(2))
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def split_pipelines(
    command: str, separators: list[str] | None = None
) -> list[list[str]]:
    """Split ``command`` into top-level pipelines, each a list of stage texts.

    Separators ``&&``, ``||``, ``;``, ``&`` and newlines end a pipeline; ``|``
    and ``|&`` separate stages. Quotes, backslashes, ``$(...)``, backticks and
    heredoc bodies are skipped so their contents never split anything.
    """
    pipelines: list[list[str]] = []
    stages: list[str] = []
    buf: list[str] = []
    heredocs: list[str] = []
    i, n = 0, len(command)

    def end_stage() -> None:
        stages.append("".join(buf).strip())
        buf.clear()

    def end_pipeline(separator: str = "") -> None:
        end_stage()
        if any(stages):
            pipelines.append(list(stages))
            if separators is not None:
                separators.append(separator)
        stages.clear()

    while i < n:
        c = command[i]
        if c == "#" and (not buf or buf[-1] in " \t") and not "".join(buf).strip():
            # Comment at the start of a stage: its quotes are not shell quotes.
            nl = command.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if c in "\\'\"`" or command.startswith("$(", i):
            j = _skip_construct(command, i)
            buf.append(command[i:j])
            i = j
            continue
        if command.startswith("<<", i) and not command.startswith("<<<", i):
            m = _HEREDOC_RE.match(command, i)
            if m:
                heredocs.append(m.group(2))
                buf.append(m.group(0))
                i = m.end()
                continue
        if c == "\n":
            end_pipeline("\n")
            i += 1
            # Skip pending heredoc bodies up to their terminator lines.
            while heredocs and i < n:
                nl = command.find("\n", i)
                line = command[i:] if nl == -1 else command[i:nl]
                i = n if nl == -1 else nl + 1
                if line.strip() == heredocs[0]:
                    heredocs.pop(0)
            continue
        if command.startswith("&&", i) or command.startswith("||", i):
            end_pipeline(command[i : i + 2])
            i += 2
            continue
        if command.startswith("|&", i):
            end_stage()
            i += 2
            continue
        if c == "|":
            end_stage()
            i += 1
            continue
        if c == ";":
            end_pipeline(";")
            i += 1
            continue
        if (
            c == "&"
            and not command.startswith("&>", i)
            and (i == 0 or command[i - 1] not in "<>")
        ):
            end_pipeline("&")
            i += 1
            continue
        buf.append(c)
        i += 1
    end_pipeline()
    return pipelines


def _words(stage: str) -> list[str]:
    try:
        return shlex.split(stage)
    except ValueError:
        return stage.split()


def command_words(stage: str) -> list[str]:
    """Return the stage's argv with keywords, assignments and wrappers stripped."""
    words = _words(stage)
    i = 0
    while i < len(words):
        w = words[i].lstrip("({")
        if not w or w in _KEYWORDS or _ASSIGN_RE.match(w):
            i += 1
            continue
        base = os.path.basename(w)
        if base in _PASSTHROUGH:
            i += 1
            while i < len(words) and (
                words[i].startswith("-") or _ASSIGN_RE.match(words[i])
            ):
                i += 1
            continue
        if base == "timeout":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _TIMEOUT_VALUE_OPTS else 1
            i += 1  # duration
            continue
        if base == "uv" and i + 1 < len(words) and words[i + 1] == "run":
            i += 2
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _UV_VALUE_OPTS else 1
            continue
        if (
            re.fullmatch(r"python3?(?:\.\d+)?", base)
            and i + 2 < len(words)
            and words[i + 1] == "-m"
        ):
            return [words[i + 2], *words[i + 3 :]]
        return [w, *words[i + 1 :]]
    return []


def _subcommand(
    args: list[str], value_opts: frozenset[str] = frozenset()
) -> str | None:
    i = 0
    while i < len(args):
        if args[i].startswith("-"):
            i += 2 if args[i] in value_opts else 1
            continue
        return args[i]
    return None


def verification_name(stage: str) -> str | None:
    argv = command_words(stage)
    if not argv:
        return None
    base, args = os.path.basename(argv[0]), argv[1:]
    if base in _VERIFY_WORDS:
        return base
    if base == "make":
        targets = [a for a in args if not a.startswith("-") and "=" not in a]
        for t in targets:
            if _MAKE_TARGET_RE.match(t):
                return f"make {t}"
        return None
    if base in {"npm", "pnpm", "yarn"}:
        sub = _subcommand(args)
        if sub == "run":
            rest = args[args.index("run") + 1 :]
            sub = rest[0] if rest else None
        if sub in _PKG_SUBCMDS:
            return f"{base} {sub}"
    if base == "cargo" and _subcommand(args) in _CARGO_SUBCMDS:
        return f"cargo {_subcommand(args)}"
    if base == "go" and _subcommand(args) in {"test", "vet"}:
        return f"go {_subcommand(args)}"
    return None


def claim_name(stage: str) -> str | None:
    """Identify claim entry points whose denial must gate later work."""
    argv = command_words(stage)
    if not argv:
        return None
    base, args = os.path.basename(argv[0]), argv[1:]
    if re.fullmatch(r"python3?(?:\.\d+)?", base) and args:
        base, args = os.path.basename(args[0]), args[1:]
    if base == "coordination" and _subcommand(args) == "work-claim":
        return "coordination work-claim"
    if base in {"claim-cascade-task.py", "claim-github-issue.py"}:
        return base
    if base == "seed-idea-backlog.py" and "--claim" in args:
        return f"{base} --claim"
    return None


def gated_name(stage: str) -> str | None:
    argv = command_words(stage)
    if not argv:
        return None
    base, args = os.path.basename(argv[0]), argv[1:]
    if base in _GATED_WORDS:
        return base
    if base == "git":
        sub = _subcommand(args, _GIT_VALUE_OPTS)
        if sub in _GIT_GATED_SUBCMDS:
            return f"git {sub}"
    if base == "gh":
        positional = [a for a in args if not a.startswith("-")]
        if (
            len(positional) >= 2
            and positional[0] == "pr"
            and positional[1] in _GH_PR_GATED
        ):
            return f"gh pr {positional[1]}"
    return None


def find_violation(command: str) -> tuple[str, str, str] | None:
    """Return (gate, consumer, later command) for the first masked gate."""
    if "|" not in command:
        return None
    separators: list[str] = []
    pipelines = split_pipelines(command, separators)
    pipefail = False
    for idx, stages in enumerate(pipelines):
        # Only a standalone option change affects the parent shell. Text in
        # echo/printf, a subshell, or a pipeline stage does not enable it here.
        if len(stages) == 1:
            if re.fullmatch(r"set\s+\+[A-Za-z]*o\s+pipefail", stages[0]):
                pipefail = False
            elif _PIPEFAIL_RE.fullmatch(stages[0]):
                # A conditional option change may be skipped. Do not infer
                # shell state across &&/|| or background execution.
                pipefail = pipefail or idx == 0 or separators[idx - 1] in {";", "\n"}
        if len(stages) < 2:
            continue
        # pipefail reports failure; it does not stop commands after ;/||/&.
        # Require a success-gated chain all the way to subsequent work.
        if pipefail and all(s == "&&" for s in separators[idx:-1]):
            continue
        # Recognize only an immediate executable test whose success gates the
        # entire remaining && chain. Quoted mentions/echoes and later tests do
        # not check this pipeline, and a semicolon does not gate later work.
        check_idx = idx + 1
        status_checked = False
        if (
            len(stages) == 2
            and check_idx < len(pipelines)
            and len(pipelines[check_idx]) == 1
            and separators[idx] in {";", "\n", "&&"}
        ):
            words = _words(pipelines[check_idx][0])
            status_checked = (
                len(words) == 5
                and words[0] in {"[", "[["}
                and words[-1] == ("]" if words[0] == "[" else "]]")
                and words[1] == "${PIPESTATUS[0]}"
                and words[2] in {"=", "==", "-eq"}
                and words[3] == "0"
                and check_idx + 1 < len(pipelines)
                and all(s == "&&" for s in separators[check_idx:-1])
            )
        if status_checked:
            continue
        for stage in stages[:-1]:
            claim = claim_name(stage)
            if claim is not None and idx + 1 < len(pipelines):
                consumer_argv = command_words(stages[-1]) or ["?"]
                later_argv = command_words(pipelines[idx + 1][0]) or ["?"]
                return (
                    claim,
                    os.path.basename(consumer_argv[0]),
                    os.path.basename(later_argv[0]),
                )
            verify = verification_name(stage)
            if verify is None:
                continue
            consumer_argv = command_words(stages[-1]) or ["?"]
            consumer = os.path.basename(consumer_argv[0])
            for later in pipelines[idx + 1 :]:
                for later_stage in later:
                    gated = gated_name(later_stage)
                    if gated is not None:
                        return verify, consumer, gated
    return None


def check(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command", "")
    if not isinstance(command, str):
        return None
    found = find_violation(command)
    if found is None:
        return None
    verify, consumer, gated = found
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _REASON.format(
                verify=verify, consumer=consumer, gated=gated
            ),
        }
    }


def main() -> int:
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

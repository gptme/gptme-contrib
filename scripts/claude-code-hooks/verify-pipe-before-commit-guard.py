#!/usr/bin/env python3
"""Deny pipelines that can mask verification or work-claim failures.

The hook checks one Bash tool call without executing it. See the adjacent
README for the supported shell syntax and Claude Code registration.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

# Sibling import for both direct invocation and importlib consumers.
_HOOK_DIR = str(Path(__file__).resolve().parent)
if _HOOK_DIR not in sys.path:
    sys.path.insert(0, _HOOK_DIR)

from shell_tokens import Command, Operator, Unsupported, tokenize  # noqa: E402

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
_MAKE_VALUE_OPTS = frozenset(
    {
        "-C",
        "--directory",
        "-f",
        "--file",
        "--makefile",
        "-I",
        "--include-dir",
        "-o",
        "--old-file",
        "--assume-old",
        "-W",
        "--what-if",
        "--new-file",
        "--assume-new",
    }
)
_PKG_SUBCMDS = {"test", "lint", "typecheck", "check"}
_PKG_VALUE_OPTS = {
    "npm": frozenset({"--prefix", "-w", "--workspace", "--userconfig", "--cache"}),
    "pnpm": frozenset({"-C", "--dir", "--filter", "--filter-prod"}),
    "yarn": frozenset({"--cwd", "--cache-folder", "--modules-folder"}),
}
_CARGO_SUBCMDS = {"test", "clippy", "check", "build"}

# Commands that must not run after an unchecked verification.
_GATED_WORDS = {"git-safe-commit", "git-safe-push-master"}
_GIT_GATED_SUBCMDS = {"commit", "push"}
_GH_PR_GATED = {"create", "merge"}
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree"})
_GH_VALUE_OPTS = frozenset({"-R", "--repo"})

_PASSTHROUGH = {"env", "nice", "command", "exec", "nohup", "stdbuf", "ionice"}
_WRAPPER_VALUE_OPTS = {
    "env": {"-u", "--unset", "-C", "--chdir", "--argv0"},
    "nice": {"-n", "--adjustment"},
    "ionice": {
        "-c",
        "--class",
        "-n",
        "--classdata",
        "-p",
        "--pid",
        "-P",
        "--pgid",
        "-u",
        "--uid",
    },
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "exec": {"-a"},
}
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

_PYTHON_RE = re.compile(r"python3?(?:\.\d+)?")
# These shell constructs can alter control flow or the current shell itself.
# Their effect is outside the simple-command model.
_CONTROL_WORDS = {
    "if", "then", "else", "elif", "fi", "do", "done", "for", "while", "until",
    "select", "case", "esac", "function", "coproc", "!", "{", "}", "[[", "]]",
    ".", "source", "eval", "trap", "alias", "enable",
}  # fmt: skip
_CLAIM_SCRIPTS = {"claim-cascade-task.py", "claim-github-issue.py"}
# Only real Bash set flags: accepting arbitrary letters could treat a failed
# set invocation as proof that pipefail is enabled.
_SET_FLAGS = "abefhkmnptuvxBCEHPT"
_PIPEFAIL_OPTION = re.compile(rf"[+-][{_SET_FLAGS}]*o")
_SET_OPTION = re.compile(rf"[+-][{_SET_FLAGS}]+")
_PIPE_MARKER = re.compile(r"(?<![|>])\|(?!\|)")
_LIST_MARKER = re.compile(r"[;\n]|&&|\|\||(?<![<>|])&(?!>)")
_UNQUOTE = str.maketrans("", "", "'\"\\")

MASKED_REASON = (
    "Blocked: a piped verification or work claim must succeed before the later "
    "action can run. Split the call and read the verification or claim result "
    "first, or enable foreground pipefail and join the dependent commands with &&."
)
UNSUPPORTED_REASON = (
    "Blocked: shell syntax outside the verification guard's supported boundary "
    "obscures a pipeline before a later action. Put the verification or work "
    "claim in a separate Bash call and check its result before proceeding."
)


class _Pipeline(NamedTuple):
    stages: tuple[Command, ...]
    before: Operator | None


def _pipelines(command: str) -> list[_Pipeline]:
    """Group tokenizer stages into foreground pipelines."""
    pipelines: list[_Pipeline] = []
    stages: list[Command] = []
    before: Operator | None = None
    pending_pipe = False
    for token in tokenize(command):
        if isinstance(token, tuple):
            stages.append(token)
            pending_pipe = False
        elif token == "\n" and (not stages or pending_pipe):
            # A line break after a pipe or conditional operator continues it.
            continue
        elif not stages or pending_pipe:
            raise Unsupported("unexpected shell operator")
        elif token == "|":
            pending_pipe = True
        else:
            pipelines.append(_Pipeline(tuple(stages), before))
            before = token
            stages = []
    if pending_pipe or (not stages and before in {"&&", "||"}):
        raise Unsupported("missing command after operator")
    if stages:
        pipelines.append(_Pipeline(tuple(stages), before))
    return pipelines


def _marker(words: set[str]) -> re.Pattern[str]:
    choices = "|".join(re.escape(word) for word in sorted(words))
    return re.compile(rf"(?<![\w.-])(?:{choices})(?![\w.-])")


_VERIFY_MARKER = _marker(_VERIFY_WORDS | {"make", "npm", "pnpm", "yarn", "cargo", "go"})
_CLAIM_MARKER = _marker(_CLAIM_SCRIPTS | {"work-claim", "seed-idea-backlog.py"})
_GATED_WORD_MARKER = _marker(_GATED_WORDS)
_GIT_MARKER = _marker({"git"})
_GIT_ACTION_MARKER = _marker(_GIT_GATED_SUBCMDS)
_GH_MARKER = _marker({"gh"})
_GH_ACTION_MARKER = _marker(_GH_PR_GATED)


def _could_be_relevant(command: str) -> bool:
    # This is a conservative marker screen after a tokenizer refusal. It makes
    # no claims about command boundaries or shell state.
    normalized = command.replace("\\\n", "").translate(_UNQUOTE).rstrip()
    # Flatten grouping only for this conservative marker screen, never for
    # pipefail proof. Keep all commands inside a group in the same screened
    # pipeline, so `{ git push; echo done; } | pytest` retains the push.
    normalized = re.sub(r"[;\n]\s*(?=[})])", "", normalized)
    depth = 0
    flattened: list[str] = []
    for part in re.split(r"(&&|\|\|)", normalized):
        if part in {"&&", "||"}:
            flattened.append(" | " if depth else part)
            continue
        for char in part:
            if char in "{(":
                depth += 1
                flattened.append(" ")
            elif char in "})":
                depth = max(0, depth - 1)
                flattened.append(" ")
            else:
                flattened.append("|" if depth and char in ";\n" else char)
    normalized = "".join(flattened)
    for claim in _CLAIM_MARKER.finditer(normalized):
        pipe = _PIPE_MARKER.search(normalized, claim.end())
        if pipe is not None:
            following = _LIST_MARKER.search(normalized, pipe.end())
            if following is not None and following.end() < len(normalized):
                return True
    return any(
        _publication_near_marker(normalized, marker)
        for pattern in (_VERIFY_MARKER, _CLAIM_MARKER)
        for marker in pattern.finditer(normalized)
    )


def _publication_near_marker(normalized: str, marker: re.Match[str]) -> bool:
    # Publication can also precede verification in a concurrent pipeline.
    # Trim unsupported redirects when classifying the stage before a pipe;
    # keep command classification so `grep git push` is still just data.
    for prior_pipe in _PIPE_MARKER.finditer(normalized, 0, marker.start()):
        if _LIST_MARKER.search(
            normalized[prior_pipe.end() : marker.start()].lstrip("&")
        ):
            continue
        prefix = _LIST_MARKER.split(normalized[: prior_pipe.start()])[-1]
        prefix = re.split(r"\d*[<>]", prefix, maxsplit=1)[0]
        try:
            if any(
                _is_gated(*_command_kind(stage))
                for pipeline in _pipelines(prefix)
                for stage in pipeline.stages
            ):
                return True
        except Unsupported:
            pass
    pipe = _PIPE_MARKER.search(normalized, marker.end())
    if pipe is None:
        return False
    # Include the rest of the pipeline, not only later list commands: a
    # publication stage runs concurrently even when pipefail is enabled.
    suffix = normalized[pipe.end() :].lstrip("&")
    try:
        # Even after conservative quote normalization, command classification
        # distinguishes `grep git push` from a publication command.
        if any(
            _is_gated(*_command_kind(stage))
            for pipeline in _pipelines(suffix)
            for stage in pipeline.stages
        ):
            return True
    except Unsupported:
        # Inspect command prefixes independently when one stage has a redirect.
        # A redirect on any stage must not hide a concurrent publication stage.
        for part in _LIST_MARKER.split(suffix):
            for stage_prefix in _PIPE_MARKER.split(part):
                stage_prefix = re.split(r"\d*[<>]", stage_prefix, maxsplit=1)[0]
                try:
                    if any(
                        _is_gated(*_command_kind(stage))
                        for pipeline in _pipelines(stage_prefix)
                        for stage in pipeline.stages
                    ):
                        return True
                except Unsupported:
                    continue
    following = _LIST_MARKER.search(normalized, pipe.end())
    if following is None:
        return False
    suffix = normalized[following.start() :]
    return bool(
        _GATED_WORD_MARKER.search(suffix)
        or (_GIT_MARKER.search(suffix) and _GIT_ACTION_MARKER.search(suffix))
        or (_GH_MARKER.search(suffix) and _GH_ACTION_MARKER.search(suffix))
    )


def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _stage_argv(stage: Command) -> list[str]:
    """Normalize known wrappers around verification, claim and publish commands."""
    words = [word.value for word in stage]
    i = 0
    while i < len(words):
        word = words[i]
        if _ASSIGN_RE.match(word):
            i += 1
            continue
        if word == "time":
            i += 1
            if words[i : i + 1] == ["-p"]:
                i += 1
            continue
        base = _basename(word)
        if base in _PASSTHROUGH or base == "builtin":
            value_opts = _WRAPPER_VALUE_OPTS.get(base, set())
            i += 1
            while i < len(words):
                if words[i] == "--":
                    i += 1
                    break
                if base == "command" and re.fullmatch(r"-[pVv]*[Vv][pVv]*", words[i]):
                    # -v/-V only look up names; they do not run the operand.
                    return []
                if words[i] in value_opts:
                    i += 2
                elif words[i].startswith("-") or _ASSIGN_RE.match(words[i]):
                    i += 1
                else:
                    break
            continue
        if base == "timeout":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _TIMEOUT_VALUE_OPTS else 1
            i += 1  # duration
            continue
        if base == "uv" and words[i + 1 : i + 2] == ["run"]:
            i += 2
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _UV_VALUE_OPTS else 1
            continue
        if _PYTHON_RE.fullmatch(base) and words[i + 1 : i + 2] == ["-m"]:
            return words[i + 2 :]
        return words[i:]
    return []


def _positionals(
    args: list[str], value_opts: frozenset[str] = frozenset()
) -> Iterator[str]:
    i = 0
    while i < len(args):
        if args[i] in value_opts:
            i += 2
        else:
            if not args[i].startswith("-"):
                yield args[i]
            i += 1


def _subcommand(
    args: list[str], value_opts: frozenset[str] = frozenset()
) -> str | None:
    return next(_positionals(args, value_opts), None)


def _is_verification(base: str, args: list[str]) -> bool:
    if base in _VERIFY_WORDS:
        return True
    if base == "make":
        return any(
            "=" not in arg and _MAKE_TARGET_RE.fullmatch(arg)
            for arg in _positionals(args, _MAKE_VALUE_OPTS)
        )
    if base in _PKG_VALUE_OPTS:
        positional = _positionals(args, _PKG_VALUE_OPTS[base])
        sub = next(positional, None)
        if sub == "run":
            sub = next(positional, None)
        return sub is not None and sub.split(":", 1)[0] in _PKG_SUBCMDS
    sub = _subcommand(args)
    if base == "cargo":
        return sub in _CARGO_SUBCMDS
    return base == "go" and sub in {"test", "vet"}


def _is_claim(base: str, args: list[str]) -> bool:
    if _PYTHON_RE.fullmatch(base) and args:
        base, args = _basename(args[0]), args[1:]
    return (
        (base == "coordination" and _subcommand(args) == "work-claim")
        or base in _CLAIM_SCRIPTS
        or (base == "seed-idea-backlog.py" and "--claim" in args)
    )


def _is_gated(base: str, args: list[str]) -> bool:
    if base in _GATED_WORDS:
        return True
    if base == "git":
        return _subcommand(args, _GIT_VALUE_OPTS) in _GIT_GATED_SUBCMDS
    if base == "gh":
        positional = _positionals(args, _GH_VALUE_OPTS)
        return next(positional, None) == "pr" and next(positional, None) in _GH_PR_GATED
    return False


def _command_kind(stage: Command) -> tuple[str, list[str]]:
    argv = _stage_argv(stage)
    return (_basename(argv[0]), argv[1:]) if argv else ("", [])


def _literal_pipefail(stage: Command) -> bool | None:
    """Return the option value established by a known direct set invocation."""
    if len(stage) < 3 or stage[0].value != "set" or stage[-1].value != "pipefail":
        return None
    if any(word.dynamic for word in stage):
        return None
    flags = [word.value for word in stage[1:-1]]
    if _PIPEFAIL_OPTION.fullmatch(flags[-1]) and all(
        _SET_OPTION.fullmatch(flag) for flag in flags[:-1]
    ):
        return flags[-1].startswith("-")
    return None


def _pipefail_before(
    pipelines: list[_Pipeline], invocations: list[list[tuple[str, list[str]]]]
) -> Iterator[bool]:
    # The sets carry the option states on paths with a successful/failed last
    # status. A skipped RHS of && or || retains the LHS status and option state.
    success: set[bool] = {False}
    failure: set[bool] = set()
    for pipeline, commands in zip(pipelines, invocations, strict=True):
        if pipeline.before == "&&":
            incoming, skipped_success, skipped_failure = success, set(), failure
        elif pipeline.before == "||":
            incoming, skipped_success, skipped_failure = failure, success, set()
        else:
            incoming, skipped_success, skipped_failure = success | failure, set(), set()
        yield incoming == {True}

        literal = (
            _literal_pipefail(pipeline.stages[0]) if len(pipeline.stages) == 1 else None
        )
        if literal is not None:
            success = skipped_success | ({literal} if incoming else set())
            failure = skipped_failure
        else:
            # Unknown or wrapped set/shopt invocations cannot establish proof
            # for the next pipeline. shopt -o can also change set options; a
            # pipeline stage may share the shell via lastpipe.
            if incoming and any(base in {"set", "shopt"} for base, _ in commands):
                incoming = {False}
            success = skipped_success | incoming
            failure = skipped_failure | incoming


def evaluate(command: str) -> str | None:
    """Return a generic deny reason or None for a Bash command string."""
    if "|" not in command:
        return None
    try:
        pipelines = _pipelines(command)
        invocations = [
            [_command_kind(stage) for stage in pipeline.stages]
            for pipeline in pipelines
        ]
        if any(base in _CONTROL_WORDS for stages in invocations for base, _ in stages):
            raise Unsupported("compound shell commands are not supported")
    except Unsupported:
        return UNSUPPORTED_REASON if _could_be_relevant(command) else None

    pipefail = list(_pipefail_before(pipelines, invocations))
    chain_end = last_gated = len(pipelines)
    for i in range(len(pipelines) - 1, -1, -1):
        next_pipeline = i + 1
        if next_pipeline == len(pipelines) or pipelines[next_pipeline].before != "&&":
            chain_end = i
        commands = invocations[i]
        # Pipeline stages run concurrently; pipefail cannot make a publication
        # stage wait for the verification or claim in that same pipeline.
        if (
            len(commands) > 1
            and any(_is_gated(base, args) for base, args in commands)
            and any(
                _is_verification(base, args) or _is_claim(base, args)
                for base, args in commands
            )
        ):
            return MASKED_REASON
        for base, args in commands[:-1]:
            if _is_claim(base, args) and next_pipeline < len(pipelines):
                if not pipefail[i] or chain_end < len(pipelines) - 1:
                    return MASKED_REASON
            if _is_verification(base, args) and last_gated < len(pipelines):
                if not pipefail[i] or chain_end < last_gated:
                    return MASKED_REASON
        if last_gated == len(pipelines) and any(
            _is_gated(base, args) for base, args in commands
        ):
            last_gated = i
    return None


def check(payload: Any) -> dict[str, Any] | None:
    """Return a Claude Code deny decision for a relevant Bash tool call."""
    if not isinstance(payload, Mapping) or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    reason = evaluate(command)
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
    except (ValueError, OSError, RecursionError):
        return 0
    result = check(payload)
    if result is not None:
        json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

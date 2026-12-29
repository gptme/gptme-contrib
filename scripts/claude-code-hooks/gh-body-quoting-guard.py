#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny gh commands whose text shell quoting mangles.

Uses ``gptme-util guard check --format claude --only gh-quoting`` when available.
Missing, failed or malformed delegates fall back to the retained legacy checker
below. Monitor payloads are normalized to Bash before either implementation.
The shared rule owns current policy; the description below pins the fallback.

A gh text argument (``--body``, ``--comment``, ``--title``, ``--notes``, their
``-b``/``-t``/``-n`` forms, and ``gh api -f/-F body|title|message=``) is built
by the shell. Text like ``'x '"$(cmd)"`` looks harmless to a regex that only
sees quote characters, but the shell still runs ``$(cmd)``. This hook tokenizes
the command (see ``shell_tokens.py``) and denies a gh command when:

* a gh argument word (including a text or path value) contains an active
  expansion (``$(...)``, backticks, ``$NAME``, ``${...}``), an unquoted glob,
  or a brace list, in any argument position;
* the command uses shell syntax the bounded tokenizer does not model
  (unbalanced quotes, grouping, background ``&``, unquoted heredocs,
  here-strings, ANSI-C/locale quotes, backslash-newline). Normally this
  requires a standalone ``gh`` marker; ANSI-C/locale quote markers are
  conservatively refused even without it, since they can encode the executable
  itself;
* gh runs behind a wrapper or assignment the guard does not interpret
  (``env``, ``command``, ``timeout``, ``xargs``, ``bash -c``, ``VAR=x gh``),
  or a heredoc that mentions gh is fed to a pipeline not known to consume
  it as data (``bash <<'EOF'``, ``ssh host <<'EOF'``, ``gh cs ssh``);
* a text flag or ``gh api`` text field is missing its value.

Single-quoted and escaped text stays allowed, including ``'it'\\''s'``, a
backtick or ``$5`` inside single quotes, and ``--body-file FILE``. Plain
redirections (``2>&1``, ``> /tmp/run.log``, ``2>/dev/null``) and quoted-delimiter
heredocs (``--body-file - <<'EOF'``) do not touch gh's arguments and are allowed:
a quoted heredoc body is literal data the shell never expands. Redirection
targets are consumed by the tokenizer, not checked as gh arguments: plain
``$NAME``, glob and tilde expansion there is allowed. Command/process
substitution and ``${...}`` remain unsupported even in a redirection target.
Deny reasons are generic and never echo the command, since it may carry
sensitive text.

This is a mistake guard, not a sandbox or an alias evaluator. It does not
interpret nested programs (``python -c``, ``make``) or dynamic command names
that never spell ``gh`` out. Unsupported syntax that merely mentions a gh word
in prose is denied too (documented false positive).

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/gh-body-quoting-guard.py"}]}]}}
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Sibling import that works for direct invocation and for importlib loading.
_HOOK_DIR = str(Path(__file__).resolve().parent)
if _HOOK_DIR not in sys.path:
    sys.path.insert(0, _HOOK_DIR)

from installed_gptme import find_gptme_util, gptme_env  # noqa: E402
from shell_tokens import Word, split_pipelines  # noqa: E402

# A standalone ``gh`` word, not part of a longer name (``ghost``, ``gh-cli``).
GH_MARKER = re.compile(r"(?<![\w.\-])gh(?![\w.\-])")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _could_mention_gh(command: str) -> bool:
    # Conservative relevance screen: fragments can spell the executable as
    # g"h", g''h or g\\h. This is not shell decoding; false positives are
    # intentional when the tokenizer cannot classify the actual command.
    # ANSI-C and locale quotes can encode even the executable's characters.
    # Do not attempt a second partial decoder after refusing the tokenizer;
    # conservatively refuse these forms regardless of a literal gh marker.
    if "$'" in command or '$"' in command:
        return True
    # Unsupported substitutions can also construct the executable itself.
    # A gh-style long text flag is sufficient relevance evidence in that case;
    # refuse rather than interpret nested programs to recover their output.
    # Short flags alone are not evidence: -n/-f/-t/-b/-F are common on unrelated
    # commands, including commands with redirections and substitutions.
    if re.search(r"--(?:body|comment|title|notes)\b", command):
        return True
    normalized = command.replace("\\\n", "").translate(str.maketrans("", "", "'\"\\"))
    return GH_MARKER.search(normalized) is not None


_TEXT_LONG = frozenset({"--body", "--comment", "--title", "--notes"})
_TEXT_SHORT = frozenset({"-b", "-t", "-n"})
_API_FIELD_LONG = frozenset({"--field", "--raw-field"})
_API_FIELD_SHORT = frozenset({"-f", "-F"})
_API_TEXT_KEYS = frozenset({"body", "title", "message"})
# Long options that take the next word as a value across gh subcommands. The
# value is data, so a literal like `--add-label '--body'` is not a text flag.
# Short spellings are left out: their meaning varies by subcommand.
_VALUE_LONG = frozenset(
    {
        "--template", "--json", "--jq", "--repo", "--body-file", "--description",
        "--label", "--add-label", "--remove-label", "--assignee", "--add-assignee",
        "--remove-assignee", "--reviewer", "--add-reviewer", "--remove-reviewer",
        "--milestone", "--project", "--add-project", "--remove-project", "--base",
        "--head", "--state", "--search", "--limit", "--author", "--app",
        "--mention", "--target", "--homepage", "--add-topic", "--remove-topic",
        "--visibility", "--default-branch", "--notes-file", "--notes-start-tag",
        "--discussion-category", "--reason", "--duplicate-of", "--subject",
        "--match-head-commit", "--author-email", "--branch", "--commit",
        "--workflow", "--event", "--status", "--user", "--hostname", "--method",
        "--header", "--input", "--preview", "--cache",
    }
)  # fmt: skip

# Programs and shell keywords that run their arguments as a command.
_TRANSPARENT = frozenset(
    {
        "env", "command", "builtin", "exec", "time", "nohup", "sudo", "doas",
        "timeout", "nice", "ionice", "stdbuf", "chrt", "taskset", "xargs",
        "eval", "watch", "sh", "bash", "zsh", "dash", "ksh",
        "if", "then", "elif", "else", "while", "until", "do", "for", "case",
        "select", "function", "coproc", "!", "{", "}", "[[",
    },
)  # fmt: skip

# Programs known to treat a heredoc body (or piped text) as data. Anything
# else may run it as a script: a shell, ``ssh host``, ``docker exec -i c sh``,
# ``su``, an interpreter reading stdin. An allowlist keeps those refused.
_DATA_SINKS = frozenset({"cat", "tee"})


def _gh_data_sink(words: tuple[Word, ...]) -> bool:
    """Recognize built-in text consumers, not aliases, extensions or remote shells."""
    args = [word.value for word in words[1:]]
    while args:
        if args[0] in ("-R", "--repo"):
            args = args[2:]
        elif args[0].startswith("--repo=") or args[0].startswith("-R"):
            args = args[1:]
        else:
            break
    return bool(args) and (
        args[0] == "api"
        or (
            len(args) >= 2
            and args[0] in {"pr", "issue", "release"}
            and args[1] in {"create", "edit", "comment", "review"}
        )
    )


UNSUPPORTED_REASON = (
    "Blocked: this gh command uses shell syntax the guard cannot verify "
    "(substitution, variable or glob expansion, grouping, redirection, or "
    "unbalanced quoting). Pass the text as a single-quoted literal, or write "
    "it to a file and use --body-file FILE."
)
MALFORMED_REASON = (
    "Blocked: a gh text flag (--body, --title, --notes, -b, -t, -n) or a gh api "
    "text field (body, title, message) is missing its value. Give it a value, "
    "or use --body-file FILE."
)
WRAPPER_REASON = (
    "Blocked: gh runs behind a wrapper, assignment or keyword the guard does not "
    "interpret. Run gh as its own command, with its text as a single-quoted "
    "literal or a --body-file FILE."
)


def _basename(word: Word) -> str:
    return word.value.rsplit("/", 1)[-1]


def _is_assignment(word: Word) -> bool:
    first = word.fragments[0] if word.fragments else None
    return (
        first is not None
        and first.kind == "unquoted"
        and bool(_ASSIGNMENT_RE.match(first.text))
    )


def _mentions_gh(word: Word) -> bool:
    return _basename(word) == "gh" or GH_MARKER.search(word.value) is not None


def _match_flag(
    arg: str, long_names: frozenset[str], short_names: frozenset[str]
) -> tuple[bool, str | None]:
    """Return (is this flag, inline value). ``None`` means the value is the next word."""
    if arg.startswith("--"):
        name, eq, value = arg.partition("=")
        if name in long_names:
            return True, (value if eq else None)
        return False, None
    if len(arg) > 2 and arg[:2] in short_names:
        rest = arg[2:]
        return True, (rest[1:] if rest.startswith("=") else rest)
    if arg in short_names:
        return True, None
    return False, None


def _gh_reason(words: tuple[Word, ...]) -> str | None:
    """Judge one gh invocation (``words[0]`` is the gh executable)."""
    if any(word.dynamic for word in words):
        return UNSUPPORTED_REASON
    args = [word.value for word in words[1:]]
    subcommand: str | None = None
    api = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if subcommand is None:
            if arg in ("-R", "--repo"):
                i += 2  # global repo selector takes a value
                continue
            if not arg.startswith("-"):
                subcommand = arg
                api = arg == "api"
                i += 1
                continue
        # These options consume data, which must not be reinterpreted as a
        # text flag (for example --template '--body'). Active expansion has
        # already been rejected across every word above.
        if arg in _VALUE_LONG:
            i += 2
            continue
        if arg in ("-q", "-R"):
            i += 2
            continue
        # Short flags and --comment have subcommand-specific meanings.
        # All dynamic words are already refused, so only check value arity
        # where this spelling is actually a text argument.
        if arg == "--comment" and subcommand == "pr" and "review" in args[:i]:
            i += 1
            continue
        if arg == "-n" and subcommand != "release":
            i += 1
            continue
        matched, inline = _match_flag(arg, _TEXT_LONG, _TEXT_SHORT)
        if matched:
            if inline is None:
                if i + 1 >= len(args):
                    return MALFORMED_REASON
                i += 1
        elif api:
            matched, spec = _match_flag(arg, _API_FIELD_LONG, _API_FIELD_SHORT)
            if matched:
                if spec is None:
                    if i + 1 >= len(args):
                        return MALFORMED_REASON
                    i += 1
                    spec = args[i]
                key, eq, _ = spec.partition("=")
                if key in _API_TEXT_KEYS and not eq:
                    return MALFORMED_REASON
        i += 1
    return None


def _only_data_sinks(stages: tuple[tuple[Word, ...], ...]) -> bool:
    """True if every stage of a pipeline is a program that treats input as data."""
    for words in stages:
        lead = 0
        while lead < len(words) and _is_assignment(words[lead]):
            lead += 1
        if lead >= len(words):
            return False
        head = words[lead]
        if any(word.dynamic for word in words[lead:]):
            return False
        if _basename(head) == "gh":
            if not _gh_data_sink(words[lead:]):
                return False
        elif _basename(head) not in _DATA_SINKS:
            return False
    return True


def _segment_reason(words: tuple[Word, ...]) -> str | None:
    """Judge one simple command (words separated by operators)."""
    lead = 0
    while lead < len(words) and _is_assignment(words[lead]):
        lead += 1
    if lead == len(words):
        return None
    head = words[lead]
    if _basename(head) == "gh":
        return WRAPPER_REASON if lead else _gh_reason(words[lead:])
    if not any(_mentions_gh(word) for word in words):
        return None
    if lead or head.dynamic or _basename(head) in _TRANSPARENT:
        return WRAPPER_REASON
    return None


def evaluate(command: str) -> str | None:
    """Return a generic deny reason for *command*, or None to allow it."""
    try:
        pipelines = split_pipelines(command, redirects=True, heredocs=True)
    except Exception:
        # Unsupported syntax, or a tokenizer fault. Fail closed only where a gh
        # executable could be involved; other commands are out of scope.
        return UNSUPPORTED_REASON if _could_mention_gh(command) else None
    for pipeline in pipelines:
        for words in pipeline.stages:
            reason = _segment_reason(words)
            if reason is not None:
                return reason
        # A quoted heredoc body is data for its command. Unless every stage
        # is known to treat it as data, it may run as a script, and a gh
        # command inside escapes the check above: treat it like
        # ``bash -c 'gh ...'``.
        bodies = [body for docs in pipeline.stage_heredocs for body in docs]
        if any(_could_mention_gh(body) for body in bodies) and not _only_data_sinks(
            pipeline.stages
        ):
            return WRAPPER_REASON
    return None


def _legacy_check(payload: Any) -> dict[str, Any] | None:
    """Evaluate one Claude Code PreToolUse payload; return a deny JSON or None."""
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


def check(payload: Any) -> dict[str, Any] | None:
    """Use only the shared quoting rule, falling back on unavailable delegates.

    The dispatcher calls main() in-process; delegation lives here so direct
    callers and the standalone entry point get the same policy. Empty stdout
    is the shared CLI's allow response. Unusable output is not an allow.
    """
    if not isinstance(payload, Mapping) or payload.get("tool_name") not in (
        "Bash",
        "Monitor",
    ):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping) or not isinstance(
        tool_input.get("command"), str
    ):
        return None
    normalized = {**payload, "tool_name": "Bash"}
    executable = find_gptme_util(payload.get("cwd"))
    if executable:
        try:
            proc = subprocess.run(
                [
                    executable,
                    "guard",
                    "check",
                    "--format",
                    "claude",
                    "--only",
                    "gh-quoting",
                ],
                input=json.dumps(normalized),
                text=True,
                capture_output=True,
                timeout=2,
                check=False,
                env=gptme_env(),
            )
            if proc.returncode == 0:
                if not proc.stdout.strip():
                    return None
                response = json.loads(proc.stdout)
                output = (
                    response.get("hookSpecificOutput")
                    if isinstance(response, dict)
                    else None
                )
                if (
                    isinstance(response, dict)
                    and isinstance(output, dict)
                    and output.get("hookEventName") == "PreToolUse"
                    and output.get("permissionDecision") in ("deny", "ask")
                    and isinstance(output.get("permissionDecisionReason"), str)
                ):
                    return response
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    return _legacy_check(normalized)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        result = check(payload)
        if result is not None:
            json.dump(result, sys.stdout)
    except Exception:
        # A broken hook envelope must never make the Bash tool unusable.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny pipelines that mask a failure before publishing.

A shell pipeline exits with the status of its last stage, and the Bash tool
runs without ``pipefail``. In ``pytest -q | tail -1 && git commit -m x`` the
``&&`` sees ``tail``'s exit 0, so the commit lands even when pytest is red. A
piped work claim (``coordination work-claim ... | cat && edit``) can likewise
hide a DENIED claim from the command that follows it.

gptme's shared ``verify-pipe`` engine judges the command when the installed
gptme has its ``Policy`` API; this file then supplies only the names gptme does
not know (``git-safe-commit``, work claims). Without it, or if it fails, the
retained checker described below decides.

The guard does not try to recognize every way to spell a verification command
(``python3 -u -m pytest``, ``npx``, wrappers, package runners). Instead it uses
a small fail-closed grammar over ``shell_tokens.split_pipelines``:

* **Producers.** A non-final pipeline stage is *benign* only when its
  executable is a bare name on a short allowlist of output producers and
  filters (``echo``, ``cat``, ``grep``, ``git status``/``diff``/``log``, ...).
  Every other non-final stage, including anything behind a wrapper, an
  assignment or a path, may be a verification whose failure is masked.
* **Publications.** A stage is *gated* when its words include
  ``git-safe-commit``/``git-safe-push-master``, a ``git`` (or dynamic) word with
  ``commit``/``push``, or ``gh`` with ``pr create``/``pr merge``. Words are
  matched anywhere in the stage, so wrappers need no table. Any dynamic
  argument with a ``git`` word is conservatively a possible subcommand too.
* **Pipefail.** Only a single-stage foreground ``set`` that literally enables
  ``pipefail`` (``set -o pipefail``, ``set -euo pipefail``) counts, and only for
  commands that can run only after it ran: later commands when it starts its
  ``&&``/``||`` list, or the rest of a pure ``&&`` chain otherwise. Any other
  ``set``/``shopt``/``source`` touching shell options removes the proof.

Denied unless pipefail is proven AND every separator from the pipeline to
its later protected action is ``&&``:

* a pipeline with a non-benign non-final stage, followed later in the command
  by a gated stage (``&&``, ``||``, ``;`` or newline alike);
* a pipeline with a work claim in a non-final stage, followed by any command.

Always denied: a gated stage in the same pipeline as a non-benign stage
(``pytest | git commit``), since pipefail cannot order concurrent stages.

When the command could involve a publication or claim, anything outside the
grammar is refused instead of interpreted: tokenizer refusals (background
``&``, grouping, subshells, substitutions, heredocs, continuations) when the
text contains a pipe; shell keywords (``if``, ``for``, ``{``, ``!``); and
any word whose basename is a shell name, ``eval`` or ``trap`` in a relevant
piped command (including data arguments). This deliberately conservative
refusal does not attempt to distinguish wrappers from data. Deny reasons are
generic and never echo the command.

This is a mistake guard, not a sandbox. It does not inspect scripts, make
targets or aliases that publish internally.

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/verify-pipe-before-commit-guard.py"}]}]}}
"""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

# Sibling import that works for direct invocation and for importlib loading.
_HOOK_DIR = str(Path(__file__).resolve().parent)
if _HOOK_DIR not in sys.path:
    sys.path.insert(0, _HOOK_DIR)

from installed_gptme import find_gptme_util, gptme_env  # noqa: E402
from shell_tokens import Pipeline, Word, split_pipelines  # noqa: E402

Stage = tuple[Word, ...]
SetEffect = Literal["on", "off"] | None

# Non-final stages whose failure does not need to gate a later publication.
_BENIGN_PRODUCERS = frozenset(
    {
        "echo", "printf", "cat", "head", "tail", "wc", "sort", "uniq", "cut",
        "tr", "grep", "egrep", "fgrep", "rg", "ls", "column", "nl", "tee",
        "true", "yes",
    },
)  # fmt: skip
_GIT_READ_ONLY = frozenset(
    {
        "status", "diff", "log", "show", "rev-parse", "branch", "ls-files",
        "describe", "shortlog", "blame",
    },
)  # fmt: skip

_GATED_SCRIPTS = frozenset({"git-safe-commit", "git-safe-push-master"})
_GIT_GATED = frozenset({"commit", "push"})
_GH_PR_GATED = frozenset({"create", "merge"})
_CLAIM_SCRIPTS = frozenset({"claim-cascade-task.py", "claim-github-issue.py"})

_KEYWORDS = frozenset(
    {
        "if", "then", "elif", "else", "fi", "while", "until", "do", "done",
        "for", "case", "esac", "select", "function", "coproc", "{", "}", "!", "time",
        "[[", "]]",
    },
)  # fmt: skip
_NESTED_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "eval"})
# These can invoke a builtin in the parent shell. Do not retain a proof across
# indirection, even when the wrapped command looks harmless.
_OPTION_STATE_COMMANDS = frozenset(
    {"shopt", "source", ".", "command", "builtin", "eval"}
)
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")

# Conservative text screen for commands that could publish or claim. Quote and
# escape characters are removed so fragmented spellings (g"it" pu''sh) match.
_RELEVANT_RE = re.compile(
    r"(?<![\w.\-])(?:commit|push|work-claim|git-safe-commit|git-safe-push-master"
    r"|claim-cascade-task\.py|claim-github-issue\.py|seed-idea-backlog\.py)(?![\w\-])"
    r"|(?<![\w.\-])gh(?![\w.\-]).*(?<![\w.\-])pr(?![\w.\-])"
    r"|(?<![\w.\-])git(?![\w.\-]).*\$",
    re.DOTALL,
)

MASKED_REASON = (
    "Blocked: a pipeline can hide a failed verification or work claim before a "
    "later commit, push or pr create/merge in this command (a pipeline exits "
    "with its last stage's status). Run the check in its own Bash call and read "
    "the result, redirect it to a file instead of piping it, or start the "
    "command with `set -o pipefail;` AND connect the check to every later "
    "publication or action with only `&&` (not `;`, newline or `||`)."
)
UNSUPPORTED_REASON = (
    "Blocked: this command combines a pipe with a commit, push, pr create/merge "
    "or work claim using shell syntax the guard cannot verify (background &, "
    "grouping, subshells, substitutions, heredocs, keywords such as if/for, or "
    "a nested shell). Split it into separate Bash calls."
)


def _normalized(command: str) -> str:
    return command.replace("\\\n", "").translate(str.maketrans("", "", "'\"\\"))


def _could_be_relevant(command: str) -> bool:
    return _RELEVANT_RE.search(_normalized(command)) is not None


def _has_pipe(command: str) -> bool:
    return re.search(r"(?<!\|)\|(?!\|)", command) is not None


def _basename(word: Word) -> str:
    return word.value.rsplit("/", 1)[-1]


def _is_assignment(word: Word) -> bool:
    first = word.fragments[0] if word.fragments else None
    return (
        first is not None
        and first.kind == "unquoted"
        and bool(_ASSIGNMENT_RE.match(first.text))
    )


def _head_index(stage: Stage) -> int:
    lead = 0
    while lead < len(stage) and _is_assignment(stage[lead]):
        lead += 1
    return lead


def _is_benign(stage: Stage) -> bool:
    """True only for a bare allowlisted producer with no wrapper or assignment."""
    head = stage[0]
    if head.dynamic or "/" in head.value or _is_assignment(head):
        return False
    # Quiet/search and ordering-check modes use exit status as their output.
    if head.value in {"grep", "egrep", "fgrep", "rg", "sort"}:
        short = "cC" if head.value == "sort" else "q"
        long = ("--check",) if head.value == "sort" else ("--quiet", "--silent")
        if any(
            word.dynamic
            or (
                word.value.startswith("--")
                and word.value != "--"
                and any(flag.startswith(word.value.split("=", 1)[0]) for flag in long)
            )
            or (
                word.value.startswith("-")
                and not word.value.startswith("--")
                and any(flag in word.value[1:] for flag in short)
            )
            for word in stage[1:]
        ):
            return False
    if head.value in _BENIGN_PRODUCERS:
        return True
    # Diff can be a verification rather than just an output producer.
    if head.value == "git" and any(
        word.dynamic
        or (
            word.value.startswith("--")
            and word.value != "--"
            and any(
                flag.startswith(word.value.split("=", 1)[0])
                for flag in (
                    "--check",
                    "--exit-code",
                    "--quiet",
                    "--no-index",
                    "--verify",
                    "--error-unmatch",
                )
            )
        )
        for word in stage[2:]
    ):
        return False
    # ``git <read-only subcommand>`` with no global options before it.
    return (
        head.value == "git"
        and len(stage) > 1
        and not stage[1].dynamic
        and stage[1].value in _GIT_READ_ONLY
    )


def _is_gated(stage: Stage) -> bool:
    values = {word.value for word in stage}
    bases = {_basename(word) for word in stage}
    if bases & _GATED_SCRIPTS:
        return True
    gitlike = "git" in bases or any(word.dynamic for word in stage)
    if gitlike and (
        values & _GIT_GATED or ("git" in bases and any(word.dynamic for word in stage))
    ):
        return True
    return "gh" in bases and "pr" in values and bool(values & _GH_PR_GATED)


def _is_claim(stage: Stage) -> bool:
    for i, word in enumerate(stage):
        base = _basename(word)
        if word.value == "work-claim" or base in _CLAIM_SCRIPTS:
            return True
        if base == "seed-idea-backlog.py" and any(
            w.value == "--claim" for w in stage[i + 1 :]
        ):
            return True
    return False


def _outside_grammar(stage: Stage) -> bool:
    """Refuse keywords and possible shell/trap invocations, including data words."""
    lead = _head_index(stage)
    if lead < len(stage) and stage[lead].value in _KEYWORDS:
        return True
    if any(_basename(word) in _NESTED_SHELLS | {"trap"} for word in stage):
        return True  # nested publication text and persistent traps are not modelled
    return False


def _set_effect(pipeline: Pipeline) -> SetEffect | Literal["unknown"]:
    """How a pipeline changes the parent shell's ``pipefail`` option."""
    if len(pipeline.stages) != 1:
        # lastpipe can run the final stage in the parent. Never grant a proof
        # from a pipeline, and invalidate it if that stage could change options.
        last = Pipeline((pipeline.stages[-1],), "", pipeline.has_redirections)
        return "unknown" if _set_effect(last) is not None else None
    stage = pipeline.stages[0]
    lead = _head_index(stage)
    if lead == len(stage):
        return None
    head = stage[lead]
    if head.dynamic or _basename(head) in _OPTION_STATE_COMMANDS:
        return "unknown"
    if head.value != "set":
        return None
    # Opening/duplicating a redirection can fail before the builtin runs.
    if pipeline.has_redirections or lead or any(word.dynamic for word in stage):
        return "unknown"
    effect: SetEffect = None
    args = [word.value for word in stage[1:]]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--", "-"):
            break
        if len(arg) > 1 and arg[0] in "-+" and arg[1:].isalpha():
            # Bash rejects an unknown flag before processing later options.
            if not set(arg[1:]) <= set("abefhkmnoptuvxBCEHPT"):
                return "unknown"
            if "o" in arg[1:]:
                if not arg.endswith("o") or i + 1 >= len(args):
                    return "unknown"
                i += 1
                if args[i] != "pipefail":
                    return "unknown"  # do not guess whether another option is valid
                effect = "on" if arg[0] == "-" else "off"
        else:
            if arg.startswith(("-", "+")):
                return "unknown"  # invalid option, not a positional parameter
            break  # the first non-option word starts the positional parameters
        i += 1
    return effect


def _pipefail_before(pipelines: Sequence[Pipeline]) -> list[bool]:
    """Whether ``pipefail`` is proven on when each pipeline runs."""
    proven_after_list = False  # state carried across ``;``/newline boundaries
    result: list[bool] = []
    i = 0
    while i < len(pipelines):
        # One and-or list: pipelines joined by && / ||.
        j = i
        while pipelines[j].separator in ("&&", "||") and j + 1 < len(pipelines):
            j += 1
        base = proven_after_list  # set before this list, or by its first member
        conditional = False  # a later set reached only through &&
        pure_and = True  # every operator before the current member is &&
        cleared = False  # pipefail may have been turned off in this list
        for k in range(i, j + 1):
            result.append((not cleared and base) or (conditional and pure_and))
            effect = _set_effect(pipelines[k])
            if effect in ("off", "unknown"):
                conditional = False
                cleared = True
                proven_after_list = False
            elif effect == "on":
                if k == i:
                    base = proven_after_list = True
                elif pure_and:
                    conditional = True
            if pipelines[k].separator != "&&":
                pure_and = False
        i = j + 1
    return result


def evaluate(command: str) -> str | None:
    """Return a generic deny reason for *command*, or None to allow it."""
    if not _could_be_relevant(command):
        return None
    try:
        pipelines = split_pipelines(command, redirects=True)
    except Exception:
        # Unsupported syntax or a tokenizer fault: without a pipe nothing can be
        # masked; with one, refuse rather than recover order from flat text.
        return UNSUPPORTED_REASON if _has_pipe(command) else None

    stages = [stage for pipeline in pipelines for stage in pipeline.stages]
    if _has_pipe(command) and any(_outside_grammar(stage) for stage in stages):
        return UNSUPPORTED_REASON

    pipefail = _pipefail_before(pipelines)
    for idx, pipeline in enumerate(pipelines):
        if len(pipeline.stages) < 2:
            continue
        gated = [_is_gated(stage) for stage in pipeline.stages]
        if sum(gated) > 1 or (
            any(gated)
            and any(
                not g and not _is_benign(stage)
                for g, stage in zip(gated, pipeline.stages, strict=True)
            )
        ):
            return MASKED_REASON
        producers = pipeline.stages[:-1]
        # Pipefail propagates failure, but only a pure && path makes the later
        # action depend on that status. Once a list boundary/|| is crossed,
        # conservatively treat all later stages as independent of this check.
        success_chain = pipefail[idx]
        later: list[Stage] = []
        for following in range(idx + 1, len(pipelines)):
            success_chain = success_chain and pipelines[following - 1].separator == "&&"
            if not success_chain:
                later.extend(pipelines[following].stages)
        if later and any(_is_claim(stage) for stage in producers):
            return MASKED_REASON
        if any(not _is_benign(stage) for stage in producers) and any(
            _is_gated(stage) for stage in later
        ):
            return MASKED_REASON
    return None


# The names above that gptme does not know, for syntax its engine cannot read.
_POLICY_NAMES_RE = re.compile(
    r"(?<![\w.\-])(?:work-claim|git-safe-commit|git-safe-push-master"
    r"|claim-cascade-task\.py|claim-github-issue\.py|seed-idea-backlog\.py)(?![\w\-])"
)
_SEGMENT_END_RE = re.compile(r"\|\||&&|[|;\n()]|(?<![<>])&(?!>)")
# Options that make the exit status the answer (long ones can be abbreviated).
_GREP_CHECK_RE = re.compile(r"-\w*q|--[qs]")
_CHECK_OPTIONS = {
    "sort": re.compile(r"-\w*[cC]|--c"),
    **dict.fromkeys(("grep", "egrep", "fgrep", "rg"), _GREP_CHECK_RE),
}
# Loops and functions can run a later line first.
_REORDERING_RE = re.compile(
    r"(?<![\w.\-/])(?:for|while|until|select|function|trap|alias)(?![\w.\-/=])"
    r"|\w[ \t]*\([ \t]*\)"
)
_CLAIM_NAMES_RE = re.compile(
    r"(?<![\w.\-])(?:work-claim|claim-cascade-task\.py|claim-github-issue\.py"
    r"|seed-idea-backlog\.py)(?![\w\-])"
)
_CLAIM_NOTE = (
    " If the piped command is a work claim, run the claim in its own Bash call: a "
    "denied claim must stop every later command."
)
_SHARED_FLAG = "--shared-engine"
_SHARED_TIMEOUT = 3  # seconds


def _publishes(segment: str) -> bool:
    """Whether *segment* may publish; like `_is_gated`, a variable may be git or gh."""
    words = [word.rsplit("/", 1)[-1] for word in segment.split()]
    names = set(words)
    dynamic = "$" in segment
    if names & _GIT_GATED and (dynamic or "git" in names):
        return True
    if "pr" in names and names & _GH_PR_GATED and (dynamic or "gh" in names):
        return True
    return any(
        word in {"git", "gh"} and following.startswith("$")
        for word, following in zip(words, words[1:])
    )


def _only_prints(segment: str) -> bool:
    """Whether *segment* is empty or a plain producer, not in a checking mode."""
    words = segment.split()
    if not words:
        return True
    checks = _CHECK_OPTIONS.get(words[0])
    return words[0] in _BENIGN_PRODUCERS and not (
        checks and any("$" in word or checks.match(word) for word in words)
    )


def _names_policy(command: str) -> bool:
    """Whether to refuse *command* if gptme's engine cannot read its syntax.

    The engine then knows checks only by name and would miss a project's own.
    Guessing which words run a check went wrong repeatedly, so this does not:
    anything but a plain producer, then a pipe, then a publication counts.
    """
    text = _normalized(command)
    if _POLICY_NAMES_RE.search(text):
        return True
    reordered = _REORDERING_RE.search(text) is not None
    # Keep `${GIT} push` in one piece, and read backticks as a substitution.
    text = text.translate({ord("{"): " ", ord("}"): " ", ord("`"): " $("})
    # Once more with `$(which git) push` in one piece.
    whole = text
    for _ in range(3):  # innermost first, for nested substitutions
        whole = re.sub(r"\$\([^()]*\)", "$", whole)
    return _pipes_into_publication(text, reordered) or (
        whole != text and _pipes_into_publication(whole, reordered)
    )


def _pipes_into_publication(text: str, reordered: bool) -> bool:
    """Whether a pipe after anything but a plain producer precedes a publication."""
    start = 0
    checked = piped = published = False
    for end in [*_SEGMENT_END_RE.finditer(text), None]:
        segment = text[start : end.start() if end else len(text)]
        published = published or ((piped or reordered) and _publishes(segment))
        checked = checked or not _only_prints(segment)
        if end is None:
            break
        piped = piped or (checked and end.group() == "|")
        start = end.end()
    return piped and published


def _shared_main() -> int:
    """Judge the command on stdin with gptme's engine; run by gptme's Python.

    Prints ``{"reason": str | null}``. Any failure is a nonzero exit, which the
    caller answers with the retained checker.
    """
    # Any: this runs against whichever gptme is installed, not the pinned one.
    verify_pipe: Any = importlib.import_module("gptme.guards.verify_pipe")
    policy = verify_pipe.Policy(
        publication=lambda stage: any(_basename(w) in _GATED_SCRIPTS for w in stage),
        claim=_is_claim,
        relevant=_names_policy,
    )
    command = sys.stdin.read()
    reason = verify_pipe.evaluate(command, policy=policy)
    if reason is not None and _CLAIM_NAMES_RE.search(_normalized(command)):
        reason += _CLAIM_NOTE
    json.dump({"reason": reason}, sys.stdout)
    return 0


def _shared_evaluate(command: str, cwd: object) -> tuple[bool, str | None]:
    """Return (judged by gptme's engine?, deny reason)."""
    exe = find_gptme_util(cwd)
    if exe is None:
        return False, None
    # venv, uv tool and pipx installs all keep Python beside the real script.
    python = Path(exe).resolve().parent / "python"
    try:
        proc = subprocess.run(
            [str(python), str(Path(__file__).resolve()), _SHARED_FLAG],
            input=command,
            capture_output=True,
            text=True,
            timeout=_SHARED_TIMEOUT,
            check=False,
            env=gptme_env(),
        )
        if proc.returncode != 0:
            return False, None
        result = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False, None
    if not isinstance(result, dict) or "reason" not in result:
        return False, None
    reason = result["reason"]
    if reason is not None and not (isinstance(reason, str) and reason):
        return False, None
    return True, reason


def check(payload: Any) -> dict[str, Any] | None:
    """Evaluate one Claude Code PreToolUse payload; return a deny JSON or None."""
    if not isinstance(payload, Mapping) or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    # Both engines need a pipe and a publication or claim; most commands stop here.
    if not (_has_pipe(command) and _could_be_relevant(command)):
        return None
    judged, reason = _shared_evaluate(command, payload.get("cwd"))
    if not judged:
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
        result = check(payload)
        if result is not None:
            json.dump(result, sys.stdout)
    except Exception:
        # A broken hook envelope must never make the Bash tool unusable.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(_shared_main() if _SHARED_FLAG in sys.argv[1:] else main())

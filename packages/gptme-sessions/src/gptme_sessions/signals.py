"""Extract productivity signals from agent trajectory files.

Supports six trajectory formats:
- **gptme**: conversation.jsonl with top-level role/content/timestamp fields
- **Claude Code**: session .jsonl with top-level type/message/timestamp fields
- **Codex CLI**: JSONL with typed entries (session_meta, turn_context, response_item, event_msg)
- **Copilot CLI**: JSONL with typed events (session.start, assistant.message, tool.*)
- **Grok Build**: streaming JSON with available_commands/tool_call/end records
- **Pi**: native v3 tree-JSONL with session header and parent-linked entries

Provides grounded reward signals for Thompson sampling and session analytics
by analyzing actual transcripts rather than self-reported journals.

Journals cannot be relied on for consistent structure. Trajectories are
ground truth: every tool call, every error, every file write is recorded.
"""

from __future__ import annotations

import glob as _glob
import json
import logging
import os
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from .deliverables import build_deliverable_detail, project_deliverable_details
from .gptme_tool_calls import (
    has_tool_format_call,
    markdown_format_calls,
    result_call_index,
    tool_format_calls,
)
from .agy import (
    extract_signals_agy,
    extract_usage_agy,
    is_agy_native,
    is_agy_records,
    restore_truncated_fields,
)
from .pi import (
    PiSessionFormatError,
    active_pi_records,
    is_pi_session_header,
    parse_finite_json_float,
    pi_content_text,
    pi_usage_sources,
    reject_nonfinite_json,
    validate_pi_records,
)
from .shell_parse import bash_heredoc_write_paths as _shell_parse_heredoc_write_paths
from .shell_parse import command_repo_dir

# Regex for git commit lines in shell output (works for both harnesses)
_COMMIT_RE = re.compile(
    r"\[(?:master|main|[a-zA-Z0-9_/-]+)(?: \(root-commit\))?\s+"
    r"([0-9a-f]{7,12})\]\s+(.+?)(?:\n|$)"
)

# Commands that create commits. Used to gate the formatting-independent commit
# fallback below: when a commit command's output was truncated (e.g. piped
# through `| tail -3`), the "[branch hash] msg" line is gone and _COMMIT_RE
# matches nothing, even though the commit landed.
_COMMIT_CMD_RE = re.compile(r"\bgit(?:\s+-C\s+\S+)?\s+commit\b|\bgit-safe-commit\b")
# `-m` alone or as the last of combined short flags (`-am`, `-qm`, `-aqm`).
# The lookbehind keeps `--amend`-style long options from matching.
_COMMIT_M_FLAG = r"(?<![\w-])-[A-Za-z]*m"
_COMMIT_SUBJECT_RE = re.compile(_COMMIT_M_FLAG + r"""\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)')""")
_COMMIT_HEREDOC_SUBJECT_RE = re.compile(
    _COMMIT_M_FLAG + r"""\s+"\$\(cat\s+<<-?\s*'?(\w+)'?\s*\n(.*?)\n\1\b""", re.S
)
_GIT_PUSH_CMD_RE = re.compile(r"\bgit(?:\s+-C\s+\S+)?\s+push\b")
_QUIET_PUSH_RE = re.compile(r"\bgit(?:\s+-C\s+\S+)?\s+push\b[^;&|\n]*(?:\s-q\b|--quiet\b)")

# Push ref-update line: "   e294aad05f..52fad08fbe  master -> master".
# Fetch lines look the same but target a remote-tracking ref (origin/master);
# those are excluded by the caller.
_PUSH_REF_RE = re.compile(
    r"(?m)^\s*[+*]?\s*([0-9a-f]{7,40})\.\.\.?([0-9a-f]{7,40})\s+(\S+)\s+->\s+(\S+)"
)

# Other evidence that a commit command's commit landed, for when the
# "[branch hash] msg" line was truncated away: git commit's diffstat and
# create/delete-mode lines, git-safe-push-master's success line, and the
# output of pushing a new branch. Only consulted for commit commands.
_COMMIT_PUSH_EVIDENCE_RE = re.compile(
    r"Fast-forward pushed \d+ commit|\* \[new branch\]|remote: Create a pull request for"
)
# Diffstat-shaped evidence is also printed by `git diff --stat`, `git show`,
# and `git log --stat`, so it only counts when the command runs none of those.
_COMMIT_STAT_RE = re.compile(r"\b\d+ files? changed\b|(?m:^\s*(?:create|delete) mode \d{6} )")
_DIFFSTAT_CMD_RE = re.compile(r"--stat\b|\bgit(?:\s+-C\s+\S+)?\s+(?:show|log|diff)\b")
# The commit command reported that it did not (or may not have) committed.
_COMMIT_FAILED_RE = re.compile(
    r"COMMIT OUTCOME UNCONFIRMED|nothing to commit|no changes added to commit"
    r"|pre-commit checks failed|hook failed|Aborting commit"
)
# A push that did not (fully) land: ref-level rejections end in
# "error: failed to push"; transport/auth failures end in specific `fatal:`
# lines instead. Bare `fatal:` is not matched, so another command's error
# cannot mask a push.
_PUSH_FAILED_RE = re.compile(
    r"(?i)error: failed to push"
    r"|fatal: (?:unable to access|could not read from remote|unable to connect"
    r"|authentication failed|the remote end hung up)"
    r"|remote: permission to \S+ denied"
)
_MUTATION_FAILED_RE = re.compile(
    r"(?i)\brejected\b|fatal:|error:|permission denied|could not read from remote|"
    r"failed to (?:push|create)|timed out"
)

# Bash heredoc/redirect file writes: `cat > f <<EOF`, `cat >> f << 'EOF'`,
# `cat <<'EOF' > f`, `tee [-a] f <<EOF`. Only heredoc-fed writes count, so
# plain redirects of command output (`cmd > log`) are not credited.
# Path extraction (tree-sitter-bash when available, regex otherwise) lives in
# shell_parse.py; this wrapper only adds the file_writes scratch policy.


def _bash_heredoc_write_paths(cmd: str) -> list[str]:
    """Return non-scratch file paths written via heredoc in a Bash command.

    Excludes /dev/* and /tmp scratch (except /tmp/worktrees/, where real
    feature work happens). Journal paths are returned too; callers route them.
    """
    found = [
        path
        for path in _shell_parse_heredoc_write_paths(cmd)
        if not path.startswith("/dev/")
        and not path.startswith("/proc/")
        and not (path.startswith("/tmp/") and not path.startswith("/tmp/worktrees/"))
    ]
    # Deterministic order independent of the extractor (tree-sitter vs regex):
    # order by first appearance in the command.
    return sorted(found, key=cmd.find)


def _is_push_ref_update(dst: str) -> bool:
    """True for a push ref-update target, False for a fetch remote-tracking ref."""
    return not dst.startswith(("origin/", "upstream/", "refs/remotes/"))


def _command_flag_value(cmd: str, flag: str) -> str | None:
    match = re.search(
        rf"""(?:^|\s){re.escape(flag)}(?:=|\s+)(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s;|&]+))""",
        cmd,
    )
    if not match:
        return None
    value = next((group for group in match.groups() if group is not None), None)
    return value.replace('\\"', '"') if value else None


def _commit_subject(cmd: str) -> str | None:
    match = _COMMIT_HEREDOC_SUBJECT_RE.search(cmd)
    if match:
        return (match.group(2).strip().splitlines() or [""])[0].strip() or None
    match = _COMMIT_SUBJECT_RE.search(cmd)
    if not match:
        return None
    value = match.group(1) if match.group(1) is not None else match.group(2)
    return (value.replace('\\"', '"').splitlines() or [""])[0].strip() or None


# Same as _COMMIT_SUBJECT_RE but also accepts the long forms
# ("--message=...", "--message ..."), which the commit-command scan uses to
# decide whether a widened match can be checked against a stated subject.
_COMMIT_SUBJECT_LONG_RE = re.compile(
    r"(?:" + _COMMIT_M_FLAG + r"|--message)"
    r"""\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)')"""
    r"""|--message=("[^"]*"|'[^']*')"""
)


def _stated_commit_subjects(cmd: str) -> list[str]:
    """Every subject a commit command states, in command order.

    A command can commit more than once ("git commit -m a && git commit -m b"),
    so all stated subjects are returned, not just the first.
    """
    found: list[tuple[int, str]] = []
    heredocs = list(_COMMIT_HEREDOC_SUBJECT_RE.finditer(cmd))
    for match in _COMMIT_SUBJECT_LONG_RE.finditer(cmd):
        # The quoted-body match of a heredoc message ("$(cat <<'EOF' ...") is
        # not a subject; the heredoc match below states the real one.
        if any(h.start() <= match.start() < h.end() for h in heredocs):
            continue
        value = next((g for g in match.groups() if g is not None), "")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        subject = (value.replace('\\"', '"').splitlines() or [""])[0].strip()
        if subject:
            found.append((match.start(), subject))
    for heredoc in heredocs:
        body = heredoc.group(2).strip()
        if not body:  # empty heredoc message states no subject
            continue
        subject = body.splitlines()[0].strip()
        if subject:
            found.append((heredoc.start(), subject))
    subjects = [subject for _, subject in sorted(found)]
    return subjects


def _subject_matches(observed: str, expected: str) -> bool:
    """Compare a commit-output subject with the subject the command asked for.

    Git prints the commit subject verbatim after the "[branch sha] " prefix, so
    the comparison is exact after whitespace normalization. The prefix form
    tolerates a subject that was appended to (e.g. a hook rewriting the tail).
    """

    def norm(text: str) -> str:
        return " ".join(text.split())

    observed_n, expected_n = norm(observed), norm(expected)
    return observed_n == expected_n or observed_n.startswith(expected_n)


def _command_repo(cmd: str, cwd: str | None) -> str | None:
    return command_repo_dir(cmd, cwd)


def _cc_session_cwd(msgs: list[dict]) -> str | None:
    for record in msgs:
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd:
            return cwd
        snapshot = (record.get("attachment") or {}).get("snapshot")
        if isinstance(snapshot, dict):
            cwd = snapshot.get("workingDirectory")
            if isinstance(cwd, str) and cwd:
                return cwd
    return None


# Tools that write files in Claude Code
# Note: gptme has a "patch" tool but Claude Code does not — no "Patch" here
_CC_WRITE_TOOLS = {"Write", "Edit", "NotebookEdit"}

_WARNING_PHRASE_RE = re.compile(r"error:|\bfailed\b|\bfailures?\b|\btraceback\b|\bexception\b")


def _codex_output_text(raw_output: object) -> str:
    """Normalize Codex string or content-block-list tool output to text."""
    if isinstance(raw_output, str):
        return raw_output
    if isinstance(raw_output, list):
        return "\n".join(
            str(block.get("text", "")) for block in raw_output if isinstance(block, dict)
        )
    return ""


# The JS ``exec``/``wait`` wrapper identifies itself with ``Script completed``.
# Legacy ``exec_command`` output has no such marker, so its status is trusted only
# when the caller is known to be that tool. This keeps arbitrary JS-tool output
# beginning with ``Process exited with code N`` from impersonating metadata.
_CODEX_SCRIPT_WRAPPER_HEADER_RE = re.compile(
    r"^Script completed\nWall time [^\n]+" r"(?:\nProcess exited with code \d+)?\nOutput:"
)
_CODEX_EXEC_COMMAND_HEADER_RE = re.compile(r"^Process exited with code \d+(?:\nOutput:)?")


def _codex_output_metadata(
    output: str, *, allow_legacy_exec_command: bool = False
) -> tuple[str, int | None]:
    """Decode nested command output and exit code from a Codex wrapper."""
    header_match = _CODEX_SCRIPT_WRAPPER_HEADER_RE.match(output)
    if header_match is None and allow_legacy_exec_command:
        header_match = _CODEX_EXEC_COMMAND_HEADER_RE.match(output)
    code_match = (
        re.search(r"Process exited with code (\d+)", header_match.group(0))
        if header_match
        else None
    )
    wrapper_exit_code = int(code_match.group(1)) if code_match else None
    nested_parts: list[str] = []
    nested_exit_codes: list[int] = []
    if header_match:
        remainder = output[header_match.end() :].lstrip("\n")
        for line in remainder.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("{"):
                break
            try:
                value = json.loads(stripped)
            except (json.JSONDecodeError, TypeError):
                break
            if not isinstance(value, dict):
                break
            nested_output = value.get("output")
            nested_code = value.get("exit_code")
            if isinstance(nested_output, str) and isinstance(nested_code, int):
                nested_parts.append(nested_output)
                nested_exit_codes.append(nested_code)
            else:
                break
    # Raw JSON has escaped newlines that make commit regexes consume the whole
    # object as a message. Prefer decoded command output when it is available,
    # but never let command output override an explicit wrapper status.
    exit_code = (
        wrapper_exit_code
        if wrapper_exit_code is not None
        else nested_exit_codes[-1]
        if nested_exit_codes
        else None
    )
    return ("\n".join(nested_parts) if nested_parts else output, exit_code)


# Regex to detect background bash task output file paths in CC sessions.
# When CC runs a Bash command in background mode, the tool result contains:
# "Command running in background with ID: TASKID. Output is being written to: PATH"
# The actual git commit output (which matches _COMMIT_RE) is in that file, not the result.
# Note: paths are matched greedily up to the end of line to handle spaces in paths.
_BG_TASK_RE = re.compile(r"Output is being written to: (.+\.output)")

# Regex for gh pr merge success output.
# Format: "✓ Squashed and merged pull request #N (title)"
# This does NOT match _COMMIT_RE (no branch/hash format), so needs separate detection.
_PR_MERGE_RE = re.compile(r"(?:Squashed and merged|Rebased and merged|Merged) pull request #(\d+)")

# Marker injected by gptme-tooloutput-trimmer's summarization pass
# (tooloutput_trimmer.hooks.trimmer.SUMMARIZATION_MARKER).  Hardcoded to
# avoid a hard dep on the plugin; must stay in sync with the plugin string.
_SUMMARIZATION_MARKER = "[Summarized previous tool outputs]"

# Regex for GitHub CLI interactions that represent productive work but don't
# produce commits or file writes (PR reviews, issue comments, PR comments).
# These should count toward session productivity to avoid floor-grading
# review/triage sessions. Matches the command being invoked, not just output.
_GH_INTERACTION_RE = re.compile(
    r"gh\s+(?:"
    r"pr\s+(?:review|comment|close|reopen|merge|edit)"
    r"|issue\s+(?:comment|close|reopen|edit|create)"
    r"|api\s+(?:\S+\s+)*?repos/[^\s]+/(?:pulls|issues)/(?:\d+/)?(?:comments|reviews)"
    r")"
)

# `gh api` is a GET unless it carries a method override or body fields (gh
# switches to POST when -f/-F/--field/--raw-field/--input is given), so the
# api branches of _GH_INTERACTION_RE / _GH_COMMENT_CMD_RE only count when the
# *same* invocation writes. Without this, a read-only triage session that
# lists a PR's comments via `gh api repos/o/r/issues/N/comments` was graded
# productive (gh_interactions >= 1) despite posting nothing.


def _subst_end(cmd: str, i: int) -> int:
    """Index just past the substitution starting at ``cmd[i]``.

    ``cmd[i]`` is ``$``/``<``/``>`` followed by ``(``, or a backtick.
    Quotes inside the body are honoured when matching the closing paren.
    """
    n = len(cmd)
    if cmd[i] == "`":
        end = cmd.find("`", i + 1)
        return n if end < 0 else end + 1
    j, depth, inner = i + 2, 1, None
    while j < n:
        d = cmd[j]
        if d == "\\" and inner != "'":
            j += 2
            continue
        if inner:
            if d == inner:
                inner = None
        elif d in "'\"":
            inner = d
        elif d == "(":
            depth += 1
        elif d == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _split_shell_segments(cmd: str) -> list[str]:
    """Split a shell command on ``|``, ``||``, ``&&``, ``;`` and newlines.

    Operators inside single or double quotes are literal text, not separators,
    so ``--jq '.a | .b' -f body=x`` stays one segment. Backslash escapes are
    honoured outside single quotes. Not a full shell parser: an unterminated
    quote just runs to the end of the command.
    """
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            buf.append(cmd[i : i + 2])
            i += 2
            continue
        if quote != "'" and (
            c == "`" or (c in "$<>" and cmd[i + 1 : i + 2] == "(" and (c == "$" or not quote))
        ):
            # A substitution is one word of this command: operators inside
            # it (``$(printf 1 | cat)``) belong to the inner command.
            end = _subst_end(cmd, i)
            buf.append(cmd[i:end])
            i = end
            continue
        if quote:
            if c == quote:
                quote = None
            buf.append(c)
        elif c in "'\"":
            quote = c
            buf.append(c)
        elif c == "#" and (not buf or buf[-1] in (" ", "\t", "(")):
            # Unquoted comment: operators in it are not separators. Skip to
            # the newline, which still ends the segment.
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        elif c in "|&;\n":
            if c == "&" and (cmd[i + 1 : i + 2] == ">" or (buf and buf[-1] in "<>")):
                buf.append(c)  # redirect (2>&1, &>, >&), not a separator
            else:
                segments.append("".join(buf))
                buf = []
                if c in "|&" and cmd[i + 1 : i + 2] == c:
                    i += 1
        else:
            buf.append(c)
        i += 1
    segments.append("".join(buf))
    return segments


def _command_substitutions(cmd: str, *, heredoc: bool = False) -> list[str]:
    """Bodies of ``$(...)``, backtick and ``<(...)``/``>(...)`` substitutions
    that bash would execute.

    Substitutions run unquoted and inside double quotes
    (``x="$(gh api ... -f body=x)"``) but not inside single quotes or shell
    comments, so ``printf '$(gh api ... -f x)'`` yields nothing. Process
    substitution only happens unquoted. Only
    outermost bodies are returned; callers recurse for nested ones.
    In an unquoted heredoc, quotes and comment markers are literal and only
    command substitutions (not process substitutions) expand.
    """
    bodies: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if heredoc:
            if c == "`" or cmd.startswith("$(", i):
                end = _subst_end(cmd, i)
                offset, closing = (1, "`") if c == "`" else (2, ")")
                body_end = end - 1 if cmd[end - 1 : end] == closing else end
                bodies.append(cmd[i + offset : body_end])
                i = end
                continue
            i += 1
            continue
        if quote == "'":
            if c == "'":
                quote = None
        elif (c == "$" or (c in "<>" and quote is None)) and cmd[i + 1 : i + 2] == "(":
            end = _subst_end(cmd, i)
            body_end = end - 1 if cmd[end - 1 : end] == ")" else end
            bodies.append(cmd[i + 2 : body_end])
            i = end
            continue
        elif c == "`":
            end = _subst_end(cmd, i)
            body_end = end - 1 if cmd[end - 1 : end] == "`" else end
            bodies.append(cmd[i + 1 : body_end])
            i = end
            continue
        elif quote == '"':
            if c == '"':
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n(;|&"):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        i += 1
    return bodies


def _shell_tokens(segment: str) -> list[str]:
    """Shell words of a segment, with unquoted grouping/redirect punctuation
    split into tokens of its own (``(gh ... -X GET)`` -> ``GET``, ``)``).

    shlex's own comment handling is disabled: it treats a mid-word ``#`` as a
    comment (``-H X-Issue:#5 -f body=x`` would lose ``-f``), whereas bash
    only starts a comment at a word boundary. Segments come from
    ``_split_shell_segments``, which already drops real comments.
    """
    lexer = shlex.shlex(segment, posix=True, punctuation_chars="();<>|&")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return segment.split()


def _gh_api_args(segment: str) -> list[str] | None:
    """Arguments after an unquoted ``gh api`` in the segment, or None if absent.

    The ``gh api`` pair is located anywhere among the shell tokens, so any
    leading syntax resolves without enumerating it: ``VAR=x``, wrappers
    (``env``, ``command``, ``timeout 5``, ``xargs``), shell keywords (``if``,
    ``then``, ``while``, ``!``), grouping (``(gh``, ``{``).
    Substitutions are masked first, so a ``gh api`` inside one is checked
    separately via ``_command_substitutions``. Command names compare by
    basename (``/usr/bin/gh``). A ``gh api`` mentioned inside a
    quoted argument stays part of one token and does not count.
    """
    tokens = _shell_tokens(_mask_substitutions(segment))
    for i in range(len(tokens) - 1):
        name = re.split(r"[=({!$`]", tokens[i])[-1].rsplit("/", 1)[-1]
        if name == "gh" and tokens[i + 1] == "api":
            args = tokens[i + 2 :]
            # An unmatched ``)`` closes the group or substitution this
            # invocation sits in; what follows is not its arguments. Option
            # values are data, so a quoted ``--template ')'`` does not close it.
            values = _gh_api_parse(args).value_indices
            depth = 0
            for j, tok in enumerate(args):
                if j in values:
                    continue
                depth += _paren_delta(tok)
                if depth < 0:
                    return args[:j]
            return args
    return None


def _mask_substitutions(segment: str) -> str:
    """Replace each substitution in the raw segment with one opaque word.

    Process substitution (``<(...)``/``>(...)``), command substitution
    (``body=$(...)``) and backticks are separate commands whose output or
    path becomes part of a single argument, so ``--input <(gh api -X GET
    ...)`` or ``-f body=$(gh api -X GET ...)`` must not lend the inner
    ``-X GET`` to the outer invocation. ``_command_substitutions`` checks each
    body as a command of its own. Masking happens before quote removal, so a
    single-quoted backtick (``--jq '"`"'``) stays literal data.
    """
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(segment)
    while i < n:
        c = segment[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            out.append(segment[i : i + 2])
            i += 2
            continue
        if quote != "'" and (
            c == "`" or (c in "$<>" and segment[i + 1 : i + 2] == "(" and (c == "$" or not quote))
        ):
            out.append("/dev/fd/63" if c in "<>" else "SUBST")
            i = _subst_end(segment, i)
            continue
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        out.append(c)
        i += 1
    return "".join(out)


def _paren_delta(tok: str) -> int:
    """Net ``(`` minus ``)`` of an unquoted punctuation token, else 0."""
    if tok and not tok.strip("();<>|&"):
        return tok.count("(") - tok.count(")")
    return 0


class _GhApiArgs(NamedTuple):
    options: list[tuple[str, str | None]]  # (long name, value)
    positionals: list[str]
    value_indices: set[int]  # args indices consumed as a separate option value
    invalid: bool  # gh would reject the flags (unknown shorthand) and send nothing


# Short flags of ``gh api`` (see ``gh api --help``), mapped to long names.
_GH_API_SHORT_VALUE = {
    "F": "--field",
    "H": "--header",
    "q": "--jq",
    "X": "--method",
    "p": "--preview",
    "f": "--raw-field",
    "t": "--template",
}
_GH_API_SHORT_BOOL = {"i": "--include"}
_GH_API_LONG_VALUE = frozenset({"--cache", "--hostname", "--input", *_GH_API_SHORT_VALUE.values()})


def _gh_api_parse(args: list[str]) -> _GhApiArgs:
    """Parse ``gh api`` arguments the way gh's flag parser (pflag) does.

    Long options take ``--opt value`` or ``--opt=value``. Short boolean flags
    cluster with a trailing value flag (``-if body=x``, ``-iXPOST``,
    ``-X=POST``); the value of an option is never read as a flag
    (``--template '-f'``). An unknown shorthand (``-sf``) makes gh exit before
    sending anything, so the invocation is marked invalid. ``--`` ends options.
    """
    options: list[tuple[str, str | None]] = []
    positionals: list[str] = []
    value_indices: set[int] = set()
    invalid = False
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if eq:
                options.append((name, val))
            elif name in _GH_API_LONG_VALUE and i + 1 < n:
                options.append((name, args[i + 1]))
                value_indices.add(i + 1)
                i += 1
            else:
                options.append((name, None))
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            for j, ch in enumerate(tok[1:], start=1):
                if ch in _GH_API_SHORT_VALUE:
                    name = _GH_API_SHORT_VALUE[ch]
                    rest = tok[j + 1 :]
                    if rest:
                        options.append((name, rest.removeprefix("=")))
                    elif i + 1 < n:
                        options.append((name, args[i + 1]))
                        value_indices.add(i + 1)
                        i += 1
                    else:
                        options.append((name, None))
                    break
                if ch in _GH_API_SHORT_BOOL:
                    rest = tok[j + 1 :]
                    if rest.startswith("="):
                        value = rest[1:]
                        invalid |= value not in (
                            "1",
                            "t",
                            "T",
                            "TRUE",
                            "true",
                            "True",
                            "0",
                            "f",
                            "F",
                            "FALSE",
                            "false",
                            "False",
                        )
                        options.append((_GH_API_SHORT_BOOL[ch], value))
                        break
                    options.append((_GH_API_SHORT_BOOL[ch], None))
                else:
                    invalid = True
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return _GhApiArgs(options, positionals, value_indices, invalid)


def _gh_api_endpoint(args: list[str]) -> str | None:
    """The endpoint (first positional argument) of a ``gh api`` invocation."""
    positionals = _gh_api_parse(args).positionals
    return positionals[0] if positionals else None


def _gh_api_writes(args: list[str]) -> bool:
    """True if ``gh api`` arguments describe a write (non-GET) request.

    Flags are read from shell tokens, not raw text, so a quoted argument value
    such as ``-f body='Use -X GET'`` is not mistaken for a method flag, and the
    value of an option like ``--jq``/``--template`` is never read as a flag.
    gh switches to POST when any field or ``--input`` is given.
    """
    parsed = _gh_api_parse(args)
    if parsed.invalid:
        return False
    method: str | None = None
    has_field = False
    for name, value in parsed.options:
        if name == "--method":
            method = value
        elif name in ("--field", "--raw-field", "--input"):
            has_field = True
    if method is not None:
        # HEAD fetches headers only; like GET it posts nothing.
        return method.upper() not in ("GET", "HEAD")
    return has_field


_HEREDOC_OP_RE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([A-Za-z0-9_.@%+-]+))")


def _strip_heredoc_bodies(cmd: str) -> str:
    """Drop here-document bodies, which bash feeds as data, not commands.

    A body line such as ``gh api ... -f body=x`` inside ``cat > doc.md <<'EOF'``
    is text, not a command. With a quoted delimiter (``<<'EOF'``, ``<<"EOF"``,
    ``<<\\EOF``) the body is fully literal and is removed. With an unquoted
    delimiter bash still expands ``$(...)``/backticks in it, so only those
    substitutions are kept, one per line. ``<<-`` strips leading tabs before
    matching the terminator; ``<<<`` (here-string) is not a heredoc. Bodies
    supplied as a shell's stdin script are retained for recursive matching.
    """
    out: list[str] = []
    pending: list[tuple[str, bool, bool, int]] = []  # delimiter, quoted, strip_tabs, header_start
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and quote != "'" and i + 1 < n:
            out.append(cmd[i : i + 2])
            i += 2
            continue
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n;|&("):
            end = cmd.find("\n", i)
            end = n if end < 0 else end
            out.append(cmd[i:end])
            i = end
            continue
        elif cmd.startswith("$((", i) or cmd.startswith("((", i):
            # Arithmetic left shifts are not heredoc redirections. Preserve
            # the expression so later substitution extraction can inspect it.
            end = _subst_end(cmd, i) if c == "$" else i + _subst_end("$" + cmd[i:], 0) - 1
            out.append(cmd[i:end])
            i = end
            continue
        elif cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif c == "<" and cmd.startswith("<<", i):
            m = _HEREDOC_OP_RE.match(cmd, i)
            if m:
                bare = m.group(5)
                word = m.group(2) if m.group(2) is not None else m.group(3)
                quoted = bare is None or bool(m.group(4))
                header = "".join(out)
                start = len(header) - len(_split_shell_segments(header)[-1])
                pending.append((bare if word is None else word, quoted, bool(m.group(1)), start))
                # The shell consumes the operator and delimiter, not gh's
                # argument parser (where -EOF would look like a flag).
                out.append(" ")
                i = m.end()
                continue
        elif c == "\n" and pending:
            header = "".join(out)
            out.append(c)
            i += 1
            for word, quoted, strip_tabs, start in pending:
                script = _shell_reads_stdin(_split_shell_segments(header[start:])[0])
                body: list[str] = []
                while i < n:
                    end = cmd.find("\n", i)
                    end = n if end < 0 else end
                    line = cmd[i:end]
                    i = end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == word:
                        break
                    body.append(line.lstrip("\t") if strip_tabs else line)
                if script:
                    # A shell with no script operand (or with -s) executes
                    # stdin. Keep it as a separate script for recursive matching.
                    script_body = "\n".join(body)
                    out.append(f"$({script_body})\n")
                elif not quoted:
                    out.extend(
                        f"$({sub})\n"
                        for sub in _command_substitutions("\n".join(body), heredoc=True)
                    )
            pending = []
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _gh_cmd_matches(pattern: re.Pattern[str], cmd: str) -> bool:
    """Match a gh write-command pattern, ignoring read-only ``gh api`` calls.

    Non-api matches (``gh pr comment`` etc.) count when they start at an
    unquoted ``gh`` token, even when the same segment also runs a ``gh api``
    read (e.g. ``--body-file <(gh api ...)``); a quoted mention such as
    ``grep 'gh pr comment'`` does not. An api match counts only if the ``gh api`` invocation writes.
    Executable command substitutions are checked as commands of their own,
    so a write inside ``x="$(gh api ...)"`` counts even though shell
    tokenization keeps the quoted substitution in one token.
    """
    cmd = _strip_heredoc_bodies(cmd)
    for sub in _command_substitutions(cmd):
        if _gh_cmd_matches(pattern, sub):
            return True
    for segment in _split_shell_segments(cmd):
        script = _shell_c_script(segment)
        if script is not None and _gh_cmd_matches(pattern, script):
            return True
        matches = list(pattern.finditer(segment))
        if not matches:
            continue
        if _gh_invocation_matches(pattern, segment):
            return True
        # No tokenized ``gh api`` invocation means the match was quoted text
        # (``printf 'gh api ...'``), not a command, so it never counts.
        args = _gh_api_args(segment)
        if args is None or not _gh_api_writes(args):
            continue
        # Match the endpoint argument itself, not a path quoted in a field
        # value (``-f body='see repos/o/r/issues/6/comments'``).
        endpoint = _gh_api_endpoint(args)
        if endpoint is not None and pattern.search(f"gh api {endpoint}"):
            return True
    return False


_GH_API_MATCH_RE = re.compile(r"gh\s+api\b")


def _gh_invocation_matches(pattern: re.Pattern[str], segment: str) -> bool:
    """Whether an unquoted, non-api ``gh`` invocation in the segment matches.

    The raw-text match also fires on quoted arguments (``grep -R 'gh pr
    comment' .``, ``rg "gh issue close"``), which only search or print the
    text. Here ``gh`` must be the program the segment runs (``_command_words``):
    a quoted mention stays one token, and an unquoted ``echo gh pr comment``
    is an argument of ``echo``, so neither counts. Substitutions are masked;
    their bodies are checked separately via ``_command_substitutions``.
    """
    words = _command_words(segment)
    if not words or words[0].rsplit("/", 1)[-1] != "gh" or words[1:2] == ["api"]:
        return False
    m = pattern.match(" ".join(["gh", *words[1:]]))
    return m is not None and not _GH_API_MATCH_RE.match(m.group(0))


_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

# Agent wrapper scripts whose invocation posts to GitHub: a PR/issue comment,
# a review-thread reply, a workpad upsert, or a fresh review request. They
# wrap ``gh api`` internally, so the trajectory never shows the ``gh`` call.
_GH_WRAPPER_SCRIPTS = frozenset(
    {"comment-from-stdin.sh", "reply-to-thread.py", "find-or-create-workpad.sh", "ai-review-now.sh"}
)
# Wrappers that write only for one subcommand (``status`` is a read).
_GH_WRAPPER_SUBCOMMANDS = {"greptile-helper.sh": "trigger"}
# Wrappers that review and then ``git push`` their trailing arguments.
_PUSH_WRAPPER_SCRIPTS = frozenset({"pm-review-and-push.py"})
# ``xargs`` runs its command once per input batch, so it is a prefix too:
# ``printf '5\n' | xargs -n1 sh -c 'gh pr comment "$1" ...' _`` posts.
_CMD_PREFIXES = frozenset({"env", "command", "exec", "nohup", "sudo", "time", "timeout", "xargs"})
# Per-prefix options that take a separate value (``env -u VAR``, ``sudo -u
# user``, ``timeout -s KILL``, ``xargs -I {}``), so the value is not mistaken
# for the program. ``sudo -k`` takes none, unlike ``timeout -k``.
_PREFIX_VALUE_OPTS = {
    "env": frozenset({"-u", "-C", "-S"}),
    "sudo": frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"}),
    "timeout": frozenset({"-s", "-k"}),
    "xargs": frozenset({"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}),
}
# Words that open a compound command; the command they guard follows them.
_SHELL_KEYWORDS = frozenset({"(", "{", "!", "if", "then", "elif", "else", "while", "until", "do"})
_INTERPRETERS = frozenset({"python", "python3", *_SHELLS})
_UV_VALUE_OPTS = frozenset({"--package", "--with", "--project", "--directory", "--python"})


def _command_words(segment: str, keep_interpreter: bool = False) -> list[str]:
    """Words of the command a segment runs, from its program name onwards.

    Skips assignments (``GH_TOKEN=x``), grouping, common prefixes (``timeout
    30``, ``env``) and interpreters with their options (``python3``, ``bash``,
    ``uv run --no-sync``), so ``uv run python3 scripts/x.py`` yields
    ``["scripts/x.py", ...]``. Quoted text stays one word, so a script name
    mentioned in ``grep 'x.py'`` is an argument, never the program. With
    ``keep_interpreter`` the words start at the interpreter instead.
    """
    words = _shell_tokens(_mask_substitutions(segment))
    i = 0
    while i < len(words):
        word = words[i]
        name = word.rsplit("/", 1)[-1]
        if word in _SHELL_KEYWORDS or re.match(r"^\w+=", word):
            i += 1
        elif name in _CMD_PREFIXES:
            value_opts = _PREFIX_VALUE_OPTS.get(name, frozenset())
            i += 1
            while i < len(words) and (words[i].startswith("-") or words[i][:1].isdigit()):
                i += 2 if words[i] in value_opts else 1
        elif name == "uv" and words[i + 1 : i + 2] == ["run"]:
            i += 2
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in _UV_VALUE_OPTS else 1
        elif name in _INTERPRETERS and i + 1 < len(words):
            if keep_interpreter:
                return words[i:]
            i += 1
            while i < len(words) and words[i][:1] in ("-", "+"):
                opt = words[i]
                if name in _SHELLS and opt in ("-o", "+o", "-O", "+O"):
                    # ``bash -o noexec`` only parses; other options take a value.
                    if opt == "-o" and words[i + 1 : i + 2] == ["noexec"]:
                        return []
                    i += 2
                    continue
                if name in _SHELLS and opt[0] == "-" and not opt.startswith("--") and "n" in opt:
                    return []  # ``bash -n`` checks syntax without running anything
                i += 1
        else:
            return words[i:]
    return []


def _github_side_write(cmd: str) -> bool:
    """Whether a shell command changes GitHub-side state without a local commit.

    Counts ``gh`` write commands (``_GH_INTERACTION_RE``), the agent wrapper
    scripts above, and force pushes (direct or through a push wrapper), which
    is how a PR branch is rebased:
    the rebase creates no new commit of the agent's own, so without this a
    rebase-only maintenance session grades as a noop. A plain push is not
    counted; its commits already are.
    """
    if _gh_cmd_matches(_GH_INTERACTION_RE, cmd):
        return True
    cmd = _strip_heredoc_bodies(cmd)
    if any(_github_side_write(sub) for sub in _command_substitutions(cmd)):
        return True
    for segment in _split_shell_segments(cmd):
        script = _shell_c_script(segment)
        if script is not None and _github_side_write(script):
            return True
        words = _command_words(segment)
        if not words:
            continue
        name = words[0].rsplit("/", 1)[-1]
        if name in _GH_WRAPPER_SCRIPTS:
            return True
        if name in _GH_WRAPPER_SUBCOMMANDS and _GH_WRAPPER_SUBCOMMANDS[name] in words[1:3]:
            return True
        if name == "git" and "push" in words:
            push_args = words[words.index("push") + 1 :]
        elif name in _PUSH_WRAPPER_SCRIPTS:
            push_args = words[1:]
        else:
            continue
        if any(w in ("-n", "--dry-run") for w in push_args):
            continue  # a dry run changes nothing on the remote
        if any(
            w in ("-f", "--force") or w.startswith(("--force-with-lease", "+")) for w in push_args
        ):
            return True
    return False


def _shell_reads_stdin(segment: str) -> bool:
    """Whether a shell invocation consumes stdin as an executable script.

    Document producers mentioning a shell (``cat bash``) are not interpreters;
    only direct invocations and the usual command wrappers are recognized.
    ``-c``, a script-file operand and noexec mode do not execute stdin.
    """
    # Redirections are consumed by the caller shell, never script operands.
    # Strip them before shlex loses whether an adjacent number is an fd.
    segment = re.sub(
        r"(?<!\S)\d*(?:>>?|<|>&|<&|&>)(?:\s*)(?:'[^']*'|\"[^\"]*\"|[^\s;|&]+)", " ", segment
    )
    tokens = _shell_tokens(segment)
    for i, tok in enumerate(tokens):
        if tok.rsplit("/", 1)[-1] not in _SHELLS:
            continue
        prefix = tokens[:i]
        if (
            prefix
            and prefix[0].rsplit("/", 1)[-1]
            not in {
                "env",
                "timeout",
                "command",
                "exec",
                "sudo",
            }
            and not all("=" in word for word in prefix)
        ):
            return False
        stdin = False
        j = i + 1
        while j < len(tokens):
            opt = tokens[j]
            if opt == "--":
                j += 1
                break
            if opt in ("-o", "+o", "-O", "+O"):
                if opt == "-o" and tokens[j + 1 : j + 2] == ["noexec"]:
                    return False
                j += 2
                continue
            if opt.startswith("--"):
                j += 1
                continue
            if opt.startswith("-") and len(opt) > 1:
                if "c" in opt[1:] or "n" in opt[1:]:
                    return False
                stdin = stdin or "s" in opt[1:]
                j += 1
                continue
            break
        return stdin or j == len(tokens)
    return False


def _shell_c_script(segment: str) -> str | None:
    """The inline script of a ``bash -c '<script>'`` invocation in the segment.

    Shell tokenization keeps the quoted script in one token, so its ``gh api``
    is invisible to ``_gh_api_args``; bash still runs it, so the caller checks
    it as a command of its own. The shell must be the program the segment
    runs (``timeout 5 bash -c``, ``env X=1 sh -c``), so ``echo bash -c '...'``
    only prints the script. ``-c`` may be clustered (``-lc``, ``-ec``).
    Without ``-c`` the first operand is a script file, which we cannot see,
    so None.
    """
    tokens = _command_words(segment, keep_interpreter=True)
    if tokens and tokens[0].rsplit("/", 1)[-1] in _SHELLS:
        has_c = noexec = False
        j = 1
        while j < len(tokens):
            opt = tokens[j]
            if opt in ("-o", "+o", "-O", "+O"):
                noexec = noexec or (opt == "-o" and tokens[j + 1 : j + 2] == ["noexec"])
                j += 2
                continue
            if opt.startswith("--"):
                j += 1
                continue
            if opt[:1] in "-+" and len(opt) > 1:
                has_c = has_c or (opt[0] == "-" and "c" in opt[1:])
                noexec = noexec or (opt[0] == "-" and "n" in opt[1:])
                j += 1
                continue
            break
        if noexec:
            return None  # ``bash -n -c`` / ``-o noexec`` parses the script, never runs it
        if has_c and j < len(tokens):
            return tokens[j]
    return None


# Regex for gh pr create command detection (from Bash input).
# Tracked separately from gh_interactions because PR submission is higher-value
# work that should boost the session grade comparable to a real commit.
_PR_CREATE_CMD_RE = re.compile(r"\bgh\s+pr\s+create\b")

# Regex for gh issue close command detection (from Bash input).
# Tracks explicit issue closures as a forward-progress signal (blocker removal).
_ISSUE_CLOSE_CMD_RE = re.compile(r"\bgh\s+issue\s+close\b")

# Regex for gh pr merge command detection (from Bash input).
# Must be command-gated (not just output-gated) because _PR_MERGE_RE patterns
# can appear in test files, file-read results, and other non-merge contexts.
_GH_PR_MERGE_CMD_RE = re.compile(r"\bgh\s+pr\s+merge\b")


def _record_deliverable_detail(
    detail_by_value: dict[str, dict[str, object]],
    *,
    value: str,
    kind: str,
    provenance_class: str,
    evidence: dict[str, object],
) -> None:
    """Record first-seen structured detail for a deliverable value."""
    if not value or value in detail_by_value:
        return
    detail_by_value[value] = build_deliverable_detail(
        value,
        kind=kind,
        provenance_class=provenance_class,
        evidence=evidence,
    )


def _detect_codex_shell_file_writes(
    cmd: str,
    *,
    tool_name: str,
    journal_paths: list[str],
    file_writes: list[str],
    detail_by_value: dict[str, dict[str, object]],
    recent_sigs: list[str],
    retry_candidates: list[str],
) -> None:
    """Detect redirect/file-write patterns in a Codex shell command string.

    Shared by the "exec_command" (function_call) and "exec" (custom_tool_call)
    Codex tool shapes, which both ultimately wrap a shell `cmd` string.
    """
    # Detect redirects and file-writing commands.
    # >(?!=) excludes >= comparison operators in heredoc content.
    for write_match in re.finditer(
        r"(?:cat\s*>\s*|tee\s+(?:-\S+\s+)*|>(?!=)\s*)([^\s<>|&;]+)",
        cmd,
    ):
        path = write_match.group(1).strip("'\"")
        if path.startswith("/dev/"):
            continue
        elif "/journal/" in path:
            journal_paths.append(path)
        else:
            file_writes.append(path)
            _record_deliverable_detail(
                detail_by_value,
                value=path,
                kind="file",
                provenance_class="tool_authored",
                evidence={
                    "source": "trajectory",
                    "tool_name": tool_name,
                },
            )
            sig = f"{tool_name}:{path}"
            if sig in recent_sigs:
                retry_candidates.append(tool_name)
            recent_sigs.append(sig)
            if len(recent_sigs) > 20:
                recent_sigs.pop(0)


def _ordered_deliverable_details(
    deliverables: list[str],
    detail_by_value: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    """Project structured details into legacy order and fill any missing entries."""
    return project_deliverable_details(
        deliverables,
        detail_by_value,
        fallback_evidence={"source": "projection_fallback"},
    )


def _as_int(value: object) -> int | None:
    """Return integer token counters without accepting bools or lossy floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


# Regex to extract `--repo OWNER/REPO` from a `gh` command string.
# Used to learn the target repo for `gh pr merge`/`gh pr view` so we can
# resolve the server-side merge-commit SHA after a squash merge.
_GH_REPO_FLAG_RE = re.compile(r"--repo[=\s]+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")

# Regex to extract the PR number from a `gh pr merge <N>` style command.
# Lets us attach `pr create` repo context to a later `pr merge` for the same PR
# when only one side carries `--repo`.
# The inner group accepts a flag plus an optional space-separated value whose
# first character is neither `-` (next flag) nor a digit (the PR number), so
# patterns like `gh pr merge --repo owner/repo 99 --squash` parse correctly.
_GH_PR_MERGE_NUM_RE = re.compile(r"\bgh\s+pr\s+merge\s+(?:--?\S+(?:\s+[^-\d]\S*)?\s+)*(\d+)")

# Regex to extract owner/repo from a PR URL produced by `gh pr create`.
# Example: "https://github.com/owner/repo/pull/42" -> ("owner/repo", "42")
_PR_CREATE_URL_REPO_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")

# Fine-grained gh interaction regexes — split gh_interactions into signal types.
# These are detected on the command input side (same as _GH_INTERACTION_RE).
# The aggregate gh_interactions count is kept for backward compatibility.

# PR code reviews submitted (gh pr review — higher value than plain comments)
_GH_PR_REVIEW_CMD_RE = re.compile(r"gh\s+pr\s+review\b")

# Comments posted: PR comments, issue comments, and direct API comment endpoints
_GH_COMMENT_CMD_RE = re.compile(
    r"gh\s+(?:pr|issue)\s+comment\b"
    r"|gh\s+api\s+(?:\S+\s+)*?repos/[^\s]+/(?:pulls|issues)/\d+/comments\b"
)

# Issues created (gh issue create — creation event, analogous to prs_submitted)
_GH_ISSUE_CREATE_CMD_RE = re.compile(r"\bgh\s+issue\s+create\b")

# Regex for CI failure investigation: `gh run view --log-failed` examines failing CI logs.
# Detecting this command confirms the agent actively investigated a CI failure (not just
# glanced at the summary). Only credited when the check returns non-empty output (real
# failures found) AND the session subsequently produces commits (agent fixed something).
_CI_FAILURE_LOG_CMD_RE = re.compile(r"gh\s+run\s+view\b.*--log-failed")


# Reasoning-effort field names, per harness.  Kept together so the
# cross-harness telemetry contract is visible in one place:
#   Claude Code: top-level ``effort`` on ``type=assistant`` records (sibling of
#                ``message``), thinking tokens under
#                ``message.usage.output_tokens_details.thinking_tokens``.
#   Codex:       ``turn_context.payload.effort`` (also mirrored under
#                ``collaboration_mode.settings.reasoning_effort``) and, on older
#                rollouts, ``reasoning_effort`` inside the developer message's
#                ``internal_chat_message_metadata_passthrough`` which may be a
#                dict *or* a JSON-encoded string.  Reasoning tokens under
#                ``total_token_usage.reasoning_output_tokens``.
#   gptme:       ``metadata.reasoning_effort`` on assistant messages and
#                ``metadata.usage.reasoning_tokens`` (gptme/gptme PR in flight;
#                both optional).
_REASONING_EFFORT_RE = re.compile(r'\\?"reasoning_effort\\?"\s*:\s*\\?"([A-Za-z_-]+)')


def _dominant_value(values: list[str]) -> str | None:
    """Most common entry of ``values``; ties resolve to the first seen."""
    if not values:
        return None
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    best = max(counts.values())
    for value in values:
        if counts[value] == best:
            return value
    return None  # pragma: no cover - unreachable


def _find_nested_key(obj: object, key: str, *, depth: int = 6) -> object:
    """Depth-first lookup of ``key`` in nested dicts/lists (bounded depth)."""
    if depth < 0:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_nested_key(value, key, depth=depth - 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_nested_key(value, key, depth=depth - 1)
            if found is not None:
                return found
    return None


def _normalize_effort(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized or None


def _cc_reasoning_telemetry(msgs: list[dict]) -> tuple[str | None, int | None]:
    """Return ``(reasoning_effort, thinking_tokens)`` for a Claude Code trajectory.

    ``reasoning_effort`` is the dominant top-level ``effort`` across assistant
    records (ties → first seen).  ``thinking_tokens`` sums
    ``message.usage.output_tokens_details.thinking_tokens`` and is ``None``
    when no assistant record carried the detail block.
    """
    efforts: list[str] = []
    thinking_total = 0
    thinking_seen = False
    for record in msgs:
        if record.get("type") != "assistant":
            continue
        effort = _normalize_effort(record.get("effort"))
        if effort is not None:
            efforts.append(effort)
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        details = usage.get("output_tokens_details")
        if not isinstance(details, dict):
            continue
        thinking = _as_int(details.get("thinking_tokens"))
        if thinking is not None:
            thinking_total += thinking
            thinking_seen = True
    return _dominant_value(efforts), (thinking_total if thinking_seen else None)


def _codex_reasoning_effort(msgs: list[dict]) -> str | None:
    """Dominant reasoning effort across a Codex rollout (ties → first seen).

    Reads ``turn_context.payload.effort`` first (present since mid-2026),
    falling back to ``collaboration_mode.settings.reasoning_effort`` and to
    ``reasoning_effort`` inside a developer message's
    ``internal_chat_message_metadata_passthrough`` (dict or JSON string).
    """
    efforts: list[str] = []
    for record in msgs:
        rec_type = record.get("type", "")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if rec_type == "turn_context":
            effort = _normalize_effort(payload.get("effort"))
            if effort is None:
                effort = _normalize_effort(_find_nested_key(payload, "reasoning_effort"))
            if effort is not None:
                efforts.append(effort)
        elif rec_type == "response_item":
            passthrough = payload.get("internal_chat_message_metadata_passthrough")
            if passthrough is None:
                continue
            effort = None
            if isinstance(passthrough, str):
                try:
                    parsed = json.loads(passthrough)
                except (ValueError, TypeError):
                    parsed = None
                if parsed is not None:
                    effort = _normalize_effort(_find_nested_key(parsed, "reasoning_effort"))
                if effort is None:
                    match = _REASONING_EFFORT_RE.search(passthrough)
                    if match:
                        effort = _normalize_effort(match.group(1))
            else:
                effort = _normalize_effort(_find_nested_key(passthrough, "reasoning_effort"))
            if effort is not None:
                efforts.append(effort)
    return _dominant_value(efforts)


def parse_trajectory(jsonl_path: Path) -> list[dict]:
    """Parse a JSONL trajectory file into a list of records."""
    msgs: list[dict] = []
    pi_session = False
    with open(jsonl_path, "rb") as f:
        for line_number, raw_line in enumerate(f, start=1):
            try:
                line = raw_line.decode("utf-8").strip()
            except UnicodeDecodeError:
                # Native agy is a live append stream, including non-ASCII
                # tool output. Keep complete events before a partial UTF-8 tail.
                if is_agy_native(msgs):
                    continue
                raise
            if not line:
                continue
            try:
                record = json.loads(
                    line,
                    parse_constant=reject_nonfinite_json,
                    parse_float=parse_finite_json_float,
                )
            except json.JSONDecodeError as exc:
                if pi_session:
                    raise PiSessionFormatError(
                        f"invalid JSON in Pi session on line {line_number}: {exc.msg}"
                    ) from exc
                continue
            except (ValueError, RecursionError) as exc:
                if pi_session:
                    raise PiSessionFormatError(
                        f"invalid JSON in Pi session on line {line_number}: {exc}"
                    ) from exc
                continue
            if not isinstance(record, dict):
                # A bare array/string/number line is not a trajectory record;
                # downstream format detection calls .get() on every record.
                if pi_session:
                    raise PiSessionFormatError(
                        f"non-object record in Pi session on line {line_number}"
                    )
                continue
            msgs.append(record)
            if len(msgs) == 1 and is_pi_session_header(record):
                pi_session = True
    if is_agy_native(msgs):
        msgs = restore_truncated_fields(msgs, jsonl_path)
    return msgs


def _detect_format(msgs: list[dict]) -> str:
    """Detect trajectory format from parsed JSONL records.

    Returns one of: 'gptme', 'claude_code', 'codex', 'copilot', 'grok', 'pi',
    'agy'.

    Detection heuristics (checked in order):
    - **Codex**: first record has type='session_meta' with originator='codex_exec'
    - **Copilot**: first record has type='session.start' with producer='copilot-agent'
    - **Grok Build**: first record has type='available_commands' (capability broadcast)
    - **Pi**: first record is a native session header and all following records
      validate as the supported v3 tree schema
    - **gptme**: any record has a top-level 'role' field
    - **Claude Code**: any record has type in (user, assistant, result)

    Scans all records (not just the first few) to handle CC trajectories that
    begin with non-standard record types like 'queue-operation' or 'system_prompt'.
    """
    if msgs:
        first = msgs[0]
        # Pi: recognize the family before checking the exact version, then
        # validate the native tree immediately. Unsupported versions and Pi's
        # similarly headed print stream must fail here rather than falling
        # through to the gptme parser and manufacturing false NOOPs.
        if is_pi_session_header(first):
            validate_pi_records(msgs)
            return "pi"
        # agy: native step events, or a runner wrapper whose session_meta names
        # the harness. Checked before the generic heuristics: the wrapper's
        # user/result rows would otherwise read as Claude Code.
        if is_agy_records(msgs):
            return "agy"
        # Codex: first line is always session_meta
        if first.get("type") == "session_meta":
            payload = first.get("payload") or {}
            # "codex_exec" / "codex_interactive" = older CLI shapes;
            # "codex-tui" = interactive TUI (gpt-5.5 era);
            # "codex_cli_rs" = Rust-rewrite CLI.
            # All share the same JSONL schema and extractor.
            if payload.get("originator") in (
                "codex_exec",
                "codex_interactive",
                "codex-tui",
                "codex_cli_rs",
            ):
                return "codex"
        # Copilot: first line is always session.start
        if first.get("type") == "session.start":
            data = first.get("data") or {}
            if data.get("producer") == "copilot-agent":
                return "copilot"
        # Grok Build: first line is always available_commands capability broadcast
        if first.get("type") == "available_commands":
            return "grok"

    for msg in msgs:
        if "role" in msg:
            return "gptme"
        if msg.get("type") in ("user", "assistant", "result"):
            return "claude_code"
    return "gptme"  # default


def detect_format(msgs: list[dict]) -> str:
    """Public alias for trajectory format detection.

    Exposes format detection as stable API while preserving _detect_format for
    internal callers and backward compatibility.
    """
    return _detect_format(msgs)


def _parse_timestamp(ts_str: str) -> datetime | None:
    """Parse an ISO 8601 timestamp string, returning None on failure."""
    if not ts_str:
        return None
    try:
        from datetime import timezone as _tz

        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=_tz.utc)
        return ts
    except ValueError:
        return None


def _extract_path_from_args(args_str: str) -> str | None:
    """Extract the 'path' field from a tool call's JSON args string."""
    m = re.search(r'"path"\s*:\s*"([^"]+)"', args_str)
    return m.group(1) if m else None


def _resolve_merge_shas(pr_merges: list[str], pr_context: dict[int, str]) -> list[str]:
    """For each 'PR #N' in pr_merges, look up merge commit SHA via gh CLI.

    When a session runs ``gh pr merge --squash``, GitHub creates a new merge
    commit *server-side*; the session trajectory never observes that SHA. This
    helper calls ``gh pr view <N> --repo <owner/repo> --json mergeCommit`` after
    the fact so the SHA can be added to deliverables and thus be reverse-indexed
    for revert-attribution.

    Returns a list of merge-commit SHAs (full 40-char hex). Silently skips:
    - PR numbers with no known repo context (no --repo flag, no captured URL)
    - gh CLI failures (missing binary, network, auth, non-zero exit)
    - Timeouts
    - Malformed SHA output (not 40 hex chars)
    """
    shas: list[str] = []
    for pr_merge in pr_merges:
        m = re.match(r"PR #(\d+)", pr_merge)
        if not m:
            continue
        pr_num = int(m.group(1))
        repo = pr_context.get(pr_num)
        if not repo:
            continue
        try:
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(pr_num),
                    "--repo",
                    repo,
                    "--json",
                    "mergeCommit",
                    "-q",
                    ".mergeCommit.oid",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if result.returncode != 0:
            continue
        sha = result.stdout.strip()
        if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
            shas.append(sha)
    return shas


def _has_pr_create_command(command: str) -> bool:
    """Conservatively recognize creation as the final shell command.

    Heredocs and mixed-command output cannot establish which command produced
    a URL. Prefer missing ambiguous evidence to crediting a read-only lookup.
    """
    if "<<" in command:
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    for index in range(len(tokens) - 2):
        if tokens[index : index + 3] != ["gh", "pr", "create"]:
            continue
        # Only a silent directory change may precede creation. Arbitrary prior
        # commands can print existing PR URLs into the same successful result.
        prefix = tokens[:index]
        if prefix and not (
            len(prefix) == 3
            and prefix[0] == "cd"
            and prefix[1].startswith("/")
            and prefix[2] in (";", "&&", "\n")
        ):
            continue
        end = index + 3
        while end < len(tokens) and tokens[end].strip("\n") not in ("", ";", "&&", "||", "|", ")"):
            end += 1
        if "--dry-run" not in tokens[index:end] and all(
            not token.strip(";\n") for token in tokens[end:]
        ):
            return True
    return False


def _record_created_prs(
    output: str,
    tool_name: str,
    prs_submitted: list[str],
    pr_urls: list[str],
    detail_by_value: dict[str, dict[str, object]],
) -> None:
    """Record URL-only success lines, not URLs quoted in errors or PR bodies."""
    for line in output.splitlines():
        match = _PR_CREATE_URL_REPO_RE.fullmatch(line.strip())
        if match is None or match.group(0) in pr_urls:
            continue
        pr_urls.append(match.group(0))
        prs_submitted.append(f"PR #{match.group(2)}")
        _record_deliverable_detail(
            detail_by_value,
            value=match.group(0),
            kind="pull_request",
            provenance_class="session_committed",
            evidence={"source": "trajectory", "tool_name": tool_name, "action": "gh_pr_create"},
        )


def extract_signals(msgs: list[dict]) -> dict:
    """Extract productivity signals from parsed gptme trajectory messages.

    Returns a dict with counts and extracted deliverables — no LLM needed.

    Tool call formats in gptme trajectories:
      @tool_name(call_id): {"arg": "value", ...}   (tool format)
      ```tool_name [arg] ... ```                   (markdown format)
    Tool results are system messages with timestamps.
    """
    tool_calls: dict[str, int] = {}
    error_count = 0
    git_commits: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    retry_candidates: list[str] = []
    timestamps: list[datetime] = []
    steps = 0  # number of assistant turns that yielded to await tool results
    detail_by_value: dict[str, dict[str, object]] = {}
    summarizer_fired = False
    pr_create_calls: dict[str, str] = {}
    prs_submitted: list[str] = []
    pr_urls: list[str] = []
    # call_id -> full command for shell calls that are commit commands. Used to
    # widen the commit-output scan window for those calls only (see below).
    commit_cmd_calls: dict[str, str] = {}
    # GitHub write commands (PR comments/reviews, issue closes, api writes).
    # Same rule as extract_signals_cc, so both harnesses grade alike.
    gh_interactions = 0

    # Track recent (tool, path) pairs for retry detection
    recent_sigs: list[str] = []
    reasoning_efforts: list[str] = []
    # A conversation with no @tool(...) call used the markdown tool format.
    # Deciding per conversation keeps prose examples in tool-format sessions
    # from counting as calls.
    markdown_format = not any(
        msg.get("role") == "assistant"
        and isinstance(msg.get("content"), str)
        and has_tool_format_call(msg["content"])
        for msg in msgs
    )
    # Markdown results have no call_id; pair stamps only when the whole turn's
    # block sequence is understood, including calls with no observed result.
    md_turn_ids: list[str] = []

    for msg_index, msg in enumerate(msgs):
        role = msg.get("role", "")
        content = msg.get("content", "") or ""
        ts_str = msg.get("timestamp", "")
        if role == "assistant":
            _meta = msg.get("metadata")
            if isinstance(_meta, dict):
                _effort = _normalize_effort(_meta.get("reasoning_effort"))
                if _effort is not None:
                    reasoning_efforts.append(_effort)

        # Parse timestamps for duration
        if ts_str:
            ts = _parse_timestamp(ts_str)
            if ts is not None:
                timestamps.append(ts)

        if role == "assistant":
            # gptme writes either @tool_name(call_id): JSON_ARGS calls (tool
            # format) or fenced tool blocks (markdown format).
            if markdown_format:
                calls = markdown_format_calls(content, f"md{msg_index}")
                md_turn_ids = [
                    c[1]
                    for c in markdown_format_calls(
                        content, f"md{msg_index}", require_alignment=True
                    )
                ]
            else:
                calls = tool_format_calls(content)
            step_has_tool = False
            for tool, _call_id, args_str in calls:
                if tool in ("shell", "gh"):
                    try:
                        args = json.loads(args_str)
                    except (ValueError, TypeError):
                        args = {}
                    if isinstance(args, dict):
                        command = args.get("command", "")
                        if isinstance(command, str):
                            if tool == "gh":
                                command = "gh " + command
                            if _has_pr_create_command(command):
                                pr_create_calls[_call_id] = tool
                            if _github_side_write(command):
                                gh_interactions += 1
                            if tool == "shell" and _COMMIT_CMD_RE.search(command):
                                commit_cmd_calls[_call_id] = command
                tool_calls[tool] = tool_calls.get(tool, 0) + 1
                step_has_tool = True

                if tool in ("save", "write", "patch", "edit"):
                    path = _extract_path_from_args(args_str)
                    if path:
                        if "/journal/" not in path:
                            file_writes.append(path)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=path,
                                kind="file",
                                provenance_class="tool_authored",
                                evidence={"source": "trajectory", "tool_name": tool},
                            )
                            sig = f"{tool}:{path}"
                            if sig in recent_sigs:
                                retry_candidates.append(tool)
                            recent_sigs.append(sig)
                            if len(recent_sigs) > 20:
                                recent_sigs.pop(0)
                        else:
                            journal_paths.append(path)
                    # No else: tool calls without extractable paths are not counted as
                    # file writes. Placeholder strings like "<save>" would inflate the
                    # unique-write count used in grade_signals and push unproductive
                    # sessions into higher reward tiers.
            if step_has_tool:
                steps += 1

        elif role == "system" and (ts_str or msg.get("call_id")):
            content_stripped = content.strip()
            _call_id = msg.get("call_id", "")
            if not _call_id and markdown_format:
                _stamp = result_call_index(msg)
                if _stamp is not None and _stamp < len(md_turn_ids):
                    _call_id = md_turn_ids[_stamp]
            pr_tool = pr_create_calls.get(_call_id)
            if pr_tool and not re.search(r"(?:Return code:|exit code[: ]+)\s*-?[1-9]\d*", content):
                # Ignore the echoed command (which may contain a URL in --body).
                result_body = content.split("\n\n", 1)[-1]
                if not re.search(
                    r"(?im)^\s*(?:error\b|failed\b)|a pull request .*already exists",
                    result_body,
                ):
                    _record_created_prs(
                        result_body, pr_tool, prs_submitted, pr_urls, detail_by_value
                    )

            # Summarizer-fired detection: the trimmer plugin replaces evicted
            # tool outputs with a system message starting with this marker.
            if content_stripped.startswith(_SUMMARIZATION_MARKER):
                summarizer_fired = True

            # Error detection (guard applies to all conditions, not just the last)
            if not content_stripped.startswith("Ran command:") and (
                content_stripped.startswith("Error")
                or "Error during execution:" in content[:100]
                or "error:" in content[:80].lower()
            ):
                error_count += 1

            # Git commit detection from shell output (finditer handles multi-commit pushes).
            # Restrict to first 500 bytes: real git output appears early; reading a file
            # that happens to contain git-log-style lines would produce false positives.
            # Exception: when the paired command is a commit command, the real
            # "[branch sha] subject" line can sit far past that window (compound
            # commands like `tail ... && ... && git-safe-commit ...` put it
            # thousands of bytes in). Scanning the whole result for a known
            # commit command is safe: the bracketed form is only printed by the
            # commit itself, and the 500-byte guard is kept for every other
            # command.
            # Widening the scan past the first 500 bytes is only safe when the
            # commit command states the subject(s) it commits: the widened scan
            # can also see lines produced by EARLIER parts of a compound command
            # (e.g. a `cat saved-output.txt` whose file contains an old
            # "[branch sha] subject" line), so a match outside the window is
            # only accepted when its subject is one the command asked for.
            # Matches inside the 500-byte window keep the original behavior
            # (accepted as-is), so nothing detected before changes.
            _stated: list[str] = []
            if _call_id in commit_cmd_calls:
                _stated = _stated_commit_subjects(commit_cmd_calls[_call_id])
            _matches = _COMMIT_RE.finditer(content if _stated else content[:500])
            for commit_match in _matches:
                commit_hash = commit_match.group(1)
                commit_msg = commit_match.group(2).strip()
                if (
                    _stated
                    and commit_match.start() >= 500
                    and not any(_subject_matches(commit_msg, s) for s in _stated)
                ):
                    continue
                commit_value = f"{commit_msg} ({commit_hash})"
                git_commits.append(commit_value)
                _record_deliverable_detail(
                    detail_by_value,
                    value=commit_value,
                    kind="commit",
                    provenance_class="session_committed",
                    evidence={"source": "trajectory", "tool_name": "shell"},
                )

    # Session duration
    duration_s = 0
    if len(timestamps) >= 2:
        duration_s = int((max(timestamps) - min(timestamps)).total_seconds())

    # Combine deliverables: git commits + distinct file writes + created PRs
    deliverables = list(dict.fromkeys(git_commits + file_writes + pr_urls))
    deliverable_details = _ordered_deliverable_details(deliverables, detail_by_value)
    retry_count = len(retry_candidates)

    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": retry_count,
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
        "summarizer_fired": summarizer_fired,
        "prs_submitted": prs_submitted,
        "gh_interactions": gh_interactions,
        "reasoning_effort": _dominant_value(reasoning_efforts),
    }


def grade_signals(signals: dict, *, category: str | None = None) -> float:
    """Compute a graded reward (0.0-1.0) from trajectory signals.

    Based on ground-truth evidence from the transcript:
    - Git commits (strongest signal)
    - PR merges (gh pr merge → counted as ~1.5 commits)
    - PRs submitted (gh pr create → counted as ~1.2 commits)
    - CI fixed (gh run view --log-failed → fix → push → counted as ~0.8 commits)
    - Issues closed (blocker removal → counted as ~0.4 commits)
    - File writes / patches
    - Error rate penalty
    - Retry penalty

    Uses *effective_units* = commits + 1.5*pr_merges + 1.2*prs_submitted + 0.4*issues_closed
    + 0.8*ci_fixed so that sessions with no direct commits but high forward progress
    (e.g. submitting two PRs in worktrees, or merging reviewed PRs) are graded
    comparably to commit-producing sessions.

    Args:
        signals: Raw signal dict from extract_signals* functions.
        category: Optional session category hint. When the category is one
            where commits are not the primary output (monitoring, research,
            triage, social, self-review), two adjustments apply:
            1. The threshold for the 0.55 reward tier is lowered from 3
               effective writes to 1, preventing productive review/triage
               sessions from being floor-graded.
            2. Tool-active sessions with no writes or interactions get a
               neutral 0.35 floor instead of 0.25, treating "correctly found
               no work" scans as non-failures even when errors > 0 (e.g. gh
               CLI returning non-zero for "no results found").
    """
    commits = len(signals["git_commits"])
    # Use unique writes for tier placement — repeated edits to the same file
    # should not inflate the grade tier beyond what the retry penalty recovers.
    writes = len(set(signals["file_writes"]))
    errors = signals["error_count"]
    retries = signals["retry_count"]
    total_tools = sum(signals["tool_calls"].values())
    # gptme has a 'complete' tool that signals intentional session end (as opposed
    # to running out of context or timing out). Small bonus for structured completion.
    has_complete = "complete" in signals["tool_calls"]

    # GitHub interactions (PR reviews, issue comments) count as productive work
    gh_interactions = signals.get("gh_interactions", 0)

    # Forward-progress signals: PR merges, submissions, issue closures, and CI fixes.
    # These represent high-value work that may not produce direct commits
    # (e.g. PRs submitted from /tmp/worktrees without touching the main repo).
    pr_merges = len(signals.get("pr_merges", []))
    prs_submitted = len(signals.get("prs_submitted", []))
    issues_closed = signals.get("issues_closed", 0)
    ci_fixed = int(signals.get("ci_fixed", False))

    # Effective work units: weighted sum of all forward-progress signals.
    # Weights: merge=1.5, commit=1.0, PR submit=1.2, ci_fixed=0.8, issue close=0.4.
    # Merges scored above commits because they close a review loop (PR submit + reviewer feedback
    # + address + merge). CI fix scored at 0.8 commits: significant debugging work (log
    # investigation, root-cause analysis, fix, push) but may produce only 1 small commit.
    effective_units = (
        commits + 1.5 * pr_merges + 1.2 * prs_submitted + 0.4 * issues_closed + 0.8 * ci_fixed
    )

    # Categories where gh_interactions and file_writes are the PRIMARY output,
    # not commits. For these, a single useful interaction is sufficient for the
    # 0.55 "active" tier — don't floor-grade productive review/triage sessions.
    _NON_COMMIT_CATS = {"pm-react", "research", "triage", "social", "self-review"}
    is_non_commit_category = category in _NON_COMMIT_CATS

    if effective_units == 0 and writes == 0 and gh_interactions == 0:
        # Distinguish dead sessions (zero tool calls) from active-but-unproductive ones
        if total_tools == 0:
            reward = 0.10
        elif is_non_commit_category:
            # Non-commit categories (monitoring, triage, social, self-review, research)
            # that ran tools but produced no writes/interactions are likely "correctly
            # found no work" sessions, not failures. Give a neutral grade instead of
            # the 0.25 floor — even when errors > 0. Errors in these categories often
            # come from gh CLI commands returning non-zero for "no results found" or
            # transient API issues, not actual session failures.
            reward = 0.35
        else:
            reward = 0.25
    elif effective_units == 0:
        effective_writes = writes + gh_interactions
        # Non-commit categories: any interaction clears the 0.55 tier floor.
        # Commit-producing categories: require 3+ effective writes to hit 0.55.
        if effective_writes >= 3 or (is_non_commit_category and effective_writes >= 1):
            reward = 0.55
        else:
            reward = 0.40
    elif effective_units < 1.5:
        reward = 0.60
    elif effective_units < 2.5:
        reward = 0.70
    elif effective_units < 3.5:
        reward = 0.78
    else:
        reward = min(0.92, 0.80 + 0.03 * (effective_units - 4))

    if total_tools > 0:
        error_rate = errors / total_tools
        if error_rate > 0.15:
            reward -= 0.10
        elif error_rate > 0.05:
            reward -= 0.05

    if retries >= 3:
        reward -= 0.08
    elif retries >= 1:
        reward -= 0.03

    if has_complete:
        reward += 0.03

    return max(0.0, min(1.0, reward))


def _commit_entry_sha(entry: str) -> str | None:
    """Return the SHA from a ``"message (abc1234)"`` commit entry, or ``None``."""
    entry = entry.strip()
    if not entry.endswith(")") or "(" not in entry:
        return None
    candidate = entry[entry.rfind("(") + 1 : -1].strip().lower()
    if 7 <= len(candidate) <= 40 and all(c in "0123456789abcdef" for c in candidate):
        return candidate
    return None


def bookkeeping_commit_files(
    sha: str,
    commit_files: Mapping[str, Sequence[str]] | None,
    bookkeeping_path_prefixes: Sequence[str],
) -> list[str] | None:
    """Return a commit's files when every one is under a bookkeeping prefix.

    ``sha`` may be abbreviated; it matches ``commit_files`` keys by prefix.
    Returns ``None`` (the commit keeps counting as a commit) when prefixes or
    file info are missing, the SHA is unknown or ambiguous, the commit touched
    no files, or any file falls outside the bookkeeping prefixes.
    """
    prefixes = tuple(p for p in bookkeeping_path_prefixes if p)
    if not prefixes or not commit_files or not sha:
        return None
    needle = sha.strip().lower()
    matches = [files for key, files in commit_files.items() if key.lower().startswith(needle)]
    if len(matches) != 1:
        return None
    files = [str(f) for f in matches[0] if str(f).strip()]
    if not files or not all(f.startswith(prefixes) for f in files):
        return None
    return files


def _write_covers_commit_path(write: object, path: str) -> bool:
    """True if a trajectory write is the same file as a repo-relative commit path.

    Extractors record the path as written: absolute
    (``/home/user/repo/journal/a.md``) or repo-relative (``journal/a.md``).
    ``commit_files`` is always repo-relative, so match exact equality *or*
    an absolute path that ends with ``/`` + the commit path.
    """
    w = str(write)
    return w == path or w.endswith("/" + path)


def reclassify_bookkeeping_commits(
    signals: Mapping[str, Any],
    commit_files: Mapping[str, Sequence[str]] | None,
    bookkeeping_path_prefixes: Sequence[str],
) -> tuple[dict[str, Any], int]:
    """Count bookkeeping-only commits as file writes instead of commits.

    A commit that touched only journal entries or task files is not the same
    deliverable as a code change, but :func:`grade_signals` counts every
    commit as one effective unit. For each ``git_commits`` entry whose files
    (from ``commit_files``, SHA -> repo-relative paths) all sit under a
    bookkeeping prefix, drop it from ``git_commits`` and add its files to
    ``file_writes`` (skipping files the trajectory already wrote; see
    ``_write_covers_commit_path``).

    Commits without file info are left alone. Returns ``(signals_copy, n)``
    where ``n`` is the number of reclassified commits; with no prefixes, no
    file info, or ``n == 0`` the returned dict equals the input.
    """
    adjusted = dict(signals)
    if not bookkeeping_path_prefixes or not commit_files:
        return adjusted, 0
    kept: list[Any] = []
    moved_files: list[str] = []
    reclassified = 0
    for entry in signals.get("git_commits") or []:
        sha = _commit_entry_sha(str(entry))
        files = (
            bookkeeping_commit_files(sha, commit_files, bookkeeping_path_prefixes) if sha else None
        )
        if files is None:
            kept.append(entry)
            continue
        reclassified += 1
        moved_files.extend(files)
    if not reclassified:
        return adjusted, 0
    writes = list(signals.get("file_writes") or [])
    for path in moved_files:
        if not any(_write_covers_commit_path(w, path) for w in writes):
            writes.append(path)
    adjusted["git_commits"] = kept
    adjusted["file_writes"] = writes
    return adjusted, reclassified


def is_productive(signals: dict) -> bool:
    """Quick binary productive/noop classification from trajectory signals."""
    return bool(
        signals["git_commits"]
        or len(set(signals["file_writes"])) >= 2
        or signals.get("gh_interactions", 0) >= 1
        or signals.get("prs_submitted")  # any PR submitted = productive
        or signals.get("pr_merges")  # any PR merged = productive
        or signals.get("issues_closed", 0) >= 1  # confirmed issue close = productive
        or signals.get("ci_fixed", False)  # CI failure investigated and fixed = productive
    )


def extract_signals_cc(msgs: list[dict]) -> dict:
    """Extract productivity signals from Claude Code .jsonl trajectories.

    CC format: each record has a top-level 'type' field.
    - type='assistant': message.content is a list; tool calls have type='tool_use'
    - type='user': message.content is a list; tool results have type='tool_result'
    - type='result': final session result record

    Tool names for file writes: Write, Edit (input.file_path), NotebookEdit (input.notebook_path).
    Errors: tool_result items with is_error=True.
    Git commits: detected from Bash tool output content via regex.
    GitHub interactions: detected from Bash tool input commands (gh pr review, etc.).
    """
    session_cwd = _cc_session_cwd(msgs)
    tool_calls: dict[str, int] = {}
    error_count = 0
    warning_phrase_count = 0  # soft error signal: "error", "failed", etc. in output
    gh_interactions = 0  # count of productive GitHub CLI commands (reviews, comments)
    git_commits: list[str] = []
    mutation_deliverables: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    retry_candidates: list[str] = []
    timestamps: list[datetime] = []
    steps = 0  # number of assistant turns that yielded to await tool results
    recent_sigs: list[str] = []
    # Map tool_use id → tool name for filtering commit detection to Bash only
    tool_id_to_name: dict[str, str] = {}
    # Per-tool-call timing: map tool_use_id → (tool_name, dispatch_timestamp, batch_size)
    tool_dispatch: dict[str, tuple[str, datetime, int]] = {}
    tool_durations: dict[str, list[float]] = {}  # tool_name → list of durations (seconds)
    # Forward-progress signals: PR submissions, merges, and issue closures.
    prs_submitted: list[str] = []  # PR numbers/URLs for PRs created this session
    pr_merges: list[
        str
    ] = []  # PR numbers confirmed merged this session (higher weight than submit)
    issues_closed: int = 0  # count of confirmed successful gh issue close commands
    # Fine-grained gh interaction signals (alongside aggregate gh_interactions).
    reviews_submitted: int = 0  # count of gh pr review commands (code review)
    comments_posted: int = 0  # count of gh pr/issue comment + api comment posts
    issues_created: int = 0  # count of gh issue create commands
    _pr_create_pending: dict[str, dict[str, object]] = {}
    _issue_close_pending: set[str] = set()  # tool_use_ids awaiting issue close result
    # CI fix tracking: detect sessions that investigated CI failures and then pushed fixes.
    # Credited when: (1) gh run view --log-failed returns non-empty output (real failures),
    # AND (2) the session produces git commits (agent actually fixed something).
    _ci_failure_check_pending: set[str] = set()  # tool_use_ids awaiting CI failure log result
    _ci_failure_found: bool = False  # True when a --log-failed check returned non-empty output
    _pr_merge_pending: set[str] = set()  # tool_use_ids awaiting pr merge result
    _all_direct_commit_hashes: set[str] = set()  # session-wide dedup for git commits
    # Tool mutation command evidence retained until the matching result.
    _commit_cmd_pending: dict[str, dict[str, object]] = {}
    _quiet_push_pending: dict[str, dict[str, object]] = {}
    # Map PR number → "owner/repo" for post-session gh pr view lookups.
    # Populated from (a) gh pr create URL output and (b) `--repo` flags on gh pr merge
    # commands. Used by _resolve_merge_shas to fetch server-side merge-commit SHAs
    # for squash-merged PRs (which the session never observes directly).
    pr_context: dict[int, str] = {}
    # Stash the repo flag extracted from a `gh pr merge` command at dispatch time,
    # so it can be attributed to the actual PR number when the result is parsed.
    _pr_merge_repo_by_tool_id: dict[str, str] = {}
    # PR number extracted from `gh pr merge <N>` command (may be absent if the
    # command used `gh pr merge` without an explicit number). Keyed by tool_use_id.
    _pr_merge_num_by_tool_id: dict[str, int] = {}
    detail_by_value: dict[str, dict[str, object]] = {}
    # Subagent transcripts can repeat parent context verbatim. Count each
    # tool invocation/result once across the flattened session, keyed by the
    # stable Claude tool-use id. Records without an id cannot be identified
    # safely and retain the historical per-record behavior.
    seen_tool_use_ids: set[str] = set()
    seen_tool_result_ids: set[str] = set()

    for record in msgs:
        rec_type = record.get("type", "")

        # Parse top-level timestamp (present on user/assistant/result records)
        ts = _parse_timestamp(record.get("timestamp", ""))
        if ts is not None:
            timestamps.append(ts)

        if rec_type == "assistant":
            content = record.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue
            step_has_tool = False
            dispatch_ids: list[tuple[str, str]] = []
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                tool = item.get("name", "")
                if not tool:
                    continue

                # Track id → name for commit detection filtering and timing.
                # Skip an invocation already seen in parent/ancestor context.
                tool_id = item.get("id", "")
                if tool_id:
                    if tool_id in seen_tool_use_ids:
                        continue
                    seen_tool_use_ids.add(tool_id)
                    tool_id_to_name[tool_id] = tool
                    # Record dispatch ids for this assistant turn so each tool
                    # can later be tagged with the final batch size of the turn.
                    if ts is not None:
                        dispatch_ids.append((tool_id, tool))

                tool_calls[tool] = tool_calls.get(tool, 0) + 1
                step_has_tool = True

                if tool in _CC_WRITE_TOOLS:
                    inp = item.get("input", {})
                    # NotebookEdit uses 'notebook_path'; all other write tools use 'file_path'
                    path = (
                        inp.get("notebook_path", "")
                        if tool == "NotebookEdit"
                        else inp.get("file_path", "")
                    )
                    if path:
                        if "/journal/" not in path:
                            file_writes.append(path)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=path,
                                kind="file",
                                provenance_class="tool_authored",
                                evidence={"source": "trajectory", "tool_name": tool},
                            )
                            sig = f"{tool}:{path}"
                            if sig in recent_sigs:
                                retry_candidates.append(tool)
                            recent_sigs.append(sig)
                            if len(recent_sigs) > 20:
                                recent_sigs.pop(0)
                        else:
                            journal_paths.append(path)
                    # No else: tool calls without extractable paths are not counted as
                    # file writes — same rationale as the gptme path above.
                elif tool == "Bash":
                    # Detect GitHub CLI interactions (PR reviews, issue comments, etc.)
                    # These represent productive work but don't produce commits/writes.
                    bash_input = item.get("input", {})
                    cmd = bash_input.get("command", "")
                    command_cwd = bash_input.get("cwd") or bash_input.get("workdir") or session_cwd
                    if _github_side_write(cmd):
                        gh_interactions += 1

                    # Commit commands: remember them so a truncated result (output
                    # piped through tail, etc.) can still be credited below.
                    if tool_id and _COMMIT_CMD_RE.search(cmd):
                        _commit_cmd_pending[tool_id] = {
                            "stat_trusted": not _DIFFSTAT_CMD_RE.search(cmd),
                            "subject": _commit_subject(cmd),
                            "cwd": command_cwd,
                            "repo": _command_repo(cmd, command_cwd),
                            "quiet_push": bool(_QUIET_PUSH_RE.search(cmd)),
                        }
                    if tool_id and _GIT_PUSH_CMD_RE.search(cmd) and _QUIET_PUSH_RE.search(cmd):
                        # Skip if the same command has a commit: the commit path already
                        # records this push via quiet_push=True evidence, avoiding double-count.
                        if not _COMMIT_CMD_RE.search(cmd):
                            _quiet_push_pending[tool_id] = {
                                "cwd": command_cwd,
                                "repo": _command_repo(cmd, command_cwd),
                                "quiet": True,
                            }

                    # Heredoc file writes (`cat > f <<EOF`, `tee f <<EOF`) are
                    # file writes just like the Write tool; count them the same.
                    # Journal heredocs are handled by the journal parser below.
                    for hpath in _bash_heredoc_write_paths(cmd):
                        if "/journal/" in "/" + hpath:  # also relative journal/...
                            continue
                        file_writes.append(hpath)
                        _record_deliverable_detail(
                            detail_by_value,
                            value=hpath,
                            kind="file",
                            provenance_class="tool_authored",
                            evidence={"source": "trajectory", "tool_name": "Bash", "heredoc": True},
                        )

                    # Fine-grained gh interaction signal tracking.
                    # Populated alongside the aggregate gh_interactions count.
                    if _GH_PR_REVIEW_CMD_RE.search(cmd):
                        reviews_submitted += 1
                    if _gh_cmd_matches(_GH_COMMENT_CMD_RE, cmd):
                        comments_posted += 1
                    if _GH_ISSUE_CREATE_CMD_RE.search(cmd):
                        issues_created += 1

                    # Track PR creation commands for output-side URL detection.
                    # gh pr create does not appear in _GH_INTERACTION_RE intentionally —
                    # it's a higher-value signal tracked separately as prs_submitted.
                    if _PR_CREATE_CMD_RE.search(cmd):
                        if tool_id:  # guard against empty tool_id
                            _pr_create_pending[tool_id] = {
                                "cwd": command_cwd,
                                "repo": _command_flag_value(cmd, "--repo")
                                or _command_flag_value(cmd, "-R"),
                                "head": _command_flag_value(cmd, "--head"),
                                "title": _command_flag_value(cmd, "--title")
                                or _command_flag_value(cmd, "-t"),
                            }

                    # Track issue close commands for output-side confirmation.
                    # Only count confirmed closes (not failed/permission-denied).
                    if _ISSUE_CLOSE_CMD_RE.search(cmd):
                        if tool_id:
                            _issue_close_pending.add(tool_id)

                    # Track CI failure log checks for output-side confirmation.
                    # gh run view --log-failed returns non-empty output when failures exist.
                    if _CI_FAILURE_LOG_CMD_RE.search(cmd):
                        if tool_id:
                            _ci_failure_check_pending.add(tool_id)

                    # Track PR merge commands for output-side confirmation.
                    # Must be command-gated: _PR_MERGE_RE can false-positive on
                    # test fixtures and file reads that contain example output.
                    if _GH_PR_MERGE_CMD_RE.search(cmd):
                        if tool_id:
                            _pr_merge_pending.add(tool_id)
                            # Stash repo flag and PR number so the result parser
                            # can build pr_context (PR# -> owner/repo) for the
                            # later gh pr view mergeCommit lookup.
                            repo_m = _GH_REPO_FLAG_RE.search(cmd)
                            if repo_m:
                                _pr_merge_repo_by_tool_id[tool_id] = repo_m.group(1)
                            num_m = _GH_PR_MERGE_NUM_RE.search(cmd)
                            if num_m:
                                _pr_merge_num_by_tool_id[tool_id] = int(num_m.group(1))

                    # Parse Bash commands for journal writes via cat/tee heredoc
                    # redirects. Many CC sessions write journals via heredoc
                    # (cat > path << EOF) rather than the Write tool, so
                    # Write/Edit alone misses them. Uses tree-sitter-bash when
                    # available for reliable heredoc variant detection.
                    if "/journal/" in cmd:
                        # Journal paths may sit under /tmp scratch (e.g. tests);
                        # use the unfiltered extractor and route /journal/ below.
                        for jpath in _shell_parse_heredoc_write_paths(cmd):
                            if "/journal/" not in jpath:
                                continue
                            # Resolve common shell date expansions using
                            # trajectory timestamps (more reliable than wall clock).
                            # Handle both $(date ...) and \$(date ...) (escaped in heredocs).
                            if "$(" in jpath and timestamps:
                                latest_ts = max(timestamps)
                                for pattern_str, replacement in [
                                    ("$(date +%Y-%m-%d)", latest_ts.strftime("%Y-%m-%d")),
                                    ("$(date +%H%M)", latest_ts.strftime("%H%M")),
                                ]:
                                    jpath = jpath.replace("\\" + pattern_str, replacement)
                                    jpath = jpath.replace(pattern_str, replacement)
                            # If unresolved ${VAR} remains, glob for a match.
                            # Sort by proximity to session end time (not recency)
                            # to avoid picking a different session's journal.
                            if "${" in jpath:
                                pattern = re.sub(r"\$\{[^}]+\}", "*", jpath)
                                session_end = max(timestamps).timestamp() if timestamps else 0
                                matches = sorted(
                                    _glob.glob(pattern),
                                    key=lambda p: (
                                        abs(os.path.getmtime(p) - session_end)
                                        if os.path.exists(p)
                                        else float("inf")
                                    ),
                                )
                                if matches:
                                    jpath = matches[0]
                                else:
                                    continue  # no match found
                            elif "$(" in jpath:
                                continue  # unresolved command substitution
                            # Only include paths that exist on disk — avoids false
                            # positives from debug/inspect commands that print templates
                            if not os.path.isfile(jpath):
                                continue
                            journal_paths.append(jpath)
            if ts is not None and dispatch_ids:
                batch_size = len(dispatch_ids)
                for tool_id, tool in dispatch_ids:
                    tool_dispatch[tool_id] = (tool, ts, batch_size)
            if step_has_tool:
                steps += 1

        elif rec_type == "user":
            content = record.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "tool_result":
                    continue

                tool_use_id = item.get("tool_use_id", "")
                if tool_use_id:
                    if tool_use_id in seen_tool_result_ids:
                        continue
                    seen_tool_result_ids.add(tool_use_id)

                # Per-tool-call duration: match result back to dispatch.
                # When an assistant message batches multiple tool calls, they all
                # share the same dispatch timestamp. Divide by batch size so that
                # total_tool_time_s reflects wall-clock time, not N×wall-clock.
                if tool_use_id in tool_dispatch and ts is not None:
                    dispatch_name, dispatch_ts, batch_size = tool_dispatch.pop(tool_use_id)
                    dur = (ts - dispatch_ts).total_seconds() / max(batch_size, 1)
                    if dur >= 0:
                        tool_durations.setdefault(dispatch_name, []).append(dur)

                if item.get("is_error"):
                    error_count += 1
                    continue

                # Content can be a string or a list of content blocks
                result_content = item.get("content", "")
                if isinstance(result_content, list):
                    result_str = " ".join(
                        c.get("text", str(c)) if isinstance(c, dict) else str(c)
                        for c in result_content
                    )
                else:
                    result_str = str(result_content)

                # Error/warning phrase detection in tool output (soft signal).
                # Elevated counts indicate problems even when is_error is false.
                # Scan both the prefix and suffix because many command failures
                # print the actual error near the end of long outputs.
                if len(result_str) <= 4000:
                    _scan = result_str.lower()
                else:
                    _scan = (result_str[:2000] + "\n" + result_str[-2000:]).lower()
                warning_phrase_count += len(_WARNING_PHRASE_RE.findall(_scan))

                # Git commit detection: only from Bash tool output.
                # Other tools (Read, Glob, Write) can return content containing
                # commit-like patterns from files, which would be false positives.
                if tool_id_to_name.get(tool_use_id) == "Bash":
                    # Deduplicate commits across ALL Bash results in the session using
                    # _all_direct_commit_hashes (session-level, not per-tool-call).
                    # Rationale: the same commit can appear in multiple tool results
                    # (e.g., git commit output, then git show/log in a later call).
                    # Using a session-level set prevents double-counting when the same
                    # hash appears in two separate Bash tool results.
                    _direct_commit_matched = False
                    for commit_match in _COMMIT_RE.finditer(result_str):
                        _direct_commit_matched = True
                        commit_hash = commit_match.group(1)
                        if commit_hash in _all_direct_commit_hashes:
                            continue  # already seen in an earlier tool result
                        commit_msg = commit_match.group(2).strip()
                        commit_value = f"{commit_msg} ({commit_hash})"
                        git_commits.append(commit_value)
                        _all_direct_commit_hashes.add(commit_hash)
                        _record_deliverable_detail(
                            detail_by_value,
                            value=commit_value,
                            kind="commit",
                            provenance_class="session_committed",
                            evidence={
                                "source": "trajectory",
                                "tool_name": "Bash",
                                **{
                                    key: value
                                    for key, value in _commit_cmd_pending.get(
                                        tool_use_id, {}
                                    ).items()
                                    if key in ("cwd", "repo") and value is not None
                                },
                            },
                        )

                    # Formatting-independent fallback: a commit command whose
                    # "[branch hash] msg" line was cut off (e.g. `| tail -3`).
                    # Credit one commit when the same result shows the commit's
                    # diffstat or a push ref-update. Gated on the command so
                    # fetch/log/show output alone never counts.
                    if tool_use_id in _commit_cmd_pending:
                        commit_evidence = _commit_cmd_pending.pop(tool_use_id)
                        stat_trusted = bool(commit_evidence.pop("stat_trusted", False))
                        if not _direct_commit_matched and not _COMMIT_FAILED_RE.search(result_str):
                            # A failed push is not evidence that the commit
                            # landed; only the commit's own diffstat still is.
                            # A ref-update line is printed only for a ref that
                            # was updated, so it stays evidence even when
                            # another push in the same output failed.
                            push_ok = not _PUSH_FAILED_RE.search(result_str)
                            push_hash = None
                            for push_match in _PUSH_REF_RE.finditer(result_str):
                                if _is_push_ref_update(push_match.group(4)):
                                    push_hash = push_match.group(2)
                            if (
                                push_hash is not None
                                or (push_ok and _COMMIT_PUSH_EVIDENCE_RE.search(result_str))
                                or (stat_trusted and _COMMIT_STAT_RE.search(result_str))
                                or (push_ok and commit_evidence.get("quiet_push"))
                            ):
                                fallback_hash = push_hash or f"unknown-{tool_use_id}"
                                already = any(
                                    h.startswith(fallback_hash) or fallback_hash.startswith(h)
                                    for h in _all_direct_commit_hashes
                                )
                                if not already:
                                    commit_value = (
                                        f"(commit output truncated) ({push_hash})"
                                        if push_hash
                                        else f"(commit output truncated) [{tool_use_id[-8:]}]"
                                    )
                                    git_commits.append(commit_value)
                                    _all_direct_commit_hashes.add(fallback_hash)
                                    _record_deliverable_detail(
                                        detail_by_value,
                                        value=commit_value,
                                        kind="commit",
                                        provenance_class="session_committed",
                                        evidence={
                                            "source": "trajectory",
                                            "tool_name": "Bash",
                                            "truncated_output": True,
                                            **{
                                                key: value
                                                for key, value in commit_evidence.items()
                                                if value is not None
                                            },
                                        },
                                    )

                    if tool_use_id in _quiet_push_pending:
                        push_evidence = _quiet_push_pending.pop(tool_use_id)
                        if not _MUTATION_FAILED_RE.search(result_str):
                            push_value = f"(quiet push) [{tool_use_id[-8:]}]"
                            mutation_deliverables.append(push_value)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=push_value,
                                kind="push",
                                provenance_class="session_committed",
                                evidence={
                                    "source": "trajectory",
                                    "tool_name": "Bash",
                                    "output_swallowed": not bool(result_str.strip()),
                                    **{
                                        key: value
                                        for key, value in push_evidence.items()
                                        if value is not None
                                    },
                                },
                            )

                    # Background bash tasks: when CC runs a command in background mode,
                    # the tool result only contains a pointer to an output file like:
                    # "Command running in background with ID: X. Output is being written to: PATH"
                    # The actual git commit output (matching _COMMIT_RE) is in that file.
                    # Skip hashes already seen in any direct result to avoid double-counting.
                    for bg_match in _BG_TASK_RE.finditer(result_str):
                        bg_path = bg_match.group(1)
                        try:
                            bg_content = Path(bg_path).read_text(errors="replace")
                            for commit_match in _COMMIT_RE.finditer(bg_content):
                                commit_hash = commit_match.group(1)
                                if commit_hash in _all_direct_commit_hashes:
                                    continue  # already captured from a direct result
                                commit_msg = commit_match.group(2).strip()
                                commit_value = f"{commit_msg} ({commit_hash})"
                                git_commits.append(commit_value)
                                _all_direct_commit_hashes.add(commit_hash)
                                _record_deliverable_detail(
                                    detail_by_value,
                                    value=commit_value,
                                    kind="commit",
                                    provenance_class="session_committed",
                                    evidence={
                                        "source": "trajectory",
                                        "tool_name": "Bash",
                                        "background": True,
                                    },
                                )
                        except OSError:
                            pass  # File may not exist if session ran on a different host

                    # gh pr merge detection: output format is
                    # "✓ Squashed and merged pull request #N (title)"
                    # which doesn't match _COMMIT_RE (no branch/hash format).
                    # Tracked separately from git_commits so grade_signals can
                    # weight merges at 1.5× (closing a review loop is higher-value
                    # than a standalone commit).
                    # MUST be command-gated: _PR_MERGE_RE can false-positive on test
                    # fixtures and file reads that contain example "Merged pull request"
                    # strings. Only credit a merge when the command was `gh pr merge`.
                    if tool_use_id in _pr_merge_pending:
                        _pr_merge_pending.discard(tool_use_id)
                        repo_for_merge = _pr_merge_repo_by_tool_id.pop(tool_use_id, None)
                        stashed_num = _pr_merge_num_by_tool_id.pop(tool_use_id, None)
                        for merge_match in _PR_MERGE_RE.finditer(result_str):
                            pr_num = merge_match.group(1)
                            pr_merges.append(f"PR #{pr_num}")
                            _record_deliverable_detail(
                                detail_by_value,
                                value=f"merge PR #{pr_num}",
                                kind="pull_request",
                                provenance_class="session_committed",
                                evidence={
                                    "source": "trajectory",
                                    "tool_name": "Bash",
                                    "action": "gh_pr_merge",
                                },
                            )
                            # Prefer repo extracted from the command itself;
                            # do NOT overwrite context captured earlier from
                            # the gh pr create URL output.
                            if repo_for_merge and int(pr_num) not in pr_context:
                                pr_context[int(pr_num)] = repo_for_merge
                        # If the command specified a PR number explicitly but the
                        # output didn't match (rare — silent success format change),
                        # still record the repo so future sessions can pick it up.
                        if (
                            stashed_num is not None
                            and repo_for_merge
                            and stashed_num not in pr_context
                        ):
                            pr_context[stashed_num] = repo_for_merge

                    # gh pr create detection: successful output contains a PR URL.
                    # Only check when this tool_use_id was flagged as a pr create command.
                    if tool_use_id in _pr_create_pending:
                        pr_evidence = _pr_create_pending.pop(tool_use_id)
                        # Extract PR number AND owner/repo from the URL; the
                        # owner/repo mapping is used later to look up the server-
                        # side merge-commit SHA after `gh pr merge`.
                        repo_match = _PR_CREATE_URL_REPO_RE.search(result_str)
                        if repo_match:
                            owner_repo = repo_match.group(1)
                            pr_num_str = repo_match.group(2)
                            prs_submitted.append(f"PR #{pr_num_str}")
                            pr_context[int(pr_num_str)] = owner_repo
                            pr_value = repo_match.group(0)
                            mutation_deliverables.append(pr_value)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=pr_value,
                                kind="pull_request",
                                provenance_class="session_committed",
                                evidence={
                                    "source": "trajectory",
                                    "tool_name": "Bash",
                                    "action": "gh_pr_create",
                                    **{
                                        key: value
                                        for key, value in pr_evidence.items()
                                        if value is not None
                                    },
                                },
                            )
                        # No URL is still useful evidence when the command
                        # intentionally swallowed stdout.  Do not promote
                        # arbitrary non-empty output: gh and wrappers can
                        # report a semantic failure while the shell result is
                        # marked non-error (for example, "PR creation failed:
                        # already exists").
                        elif not result_str.strip():
                            pr_value = f"(PR creation output swallowed) [{tool_use_id[-8:]}]"
                            prs_submitted.append("PR (output swallowed)")
                            mutation_deliverables.append(pr_value)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=pr_value,
                                kind="pull_request",
                                provenance_class="session_committed",
                                evidence={
                                    "source": "trajectory",
                                    "tool_name": "Bash",
                                    "action": "gh_pr_create",
                                    "output_swallowed": True,
                                    **{
                                        key: value
                                        for key, value in pr_evidence.items()
                                        if value is not None
                                    },
                                },
                            )

                    # gh issue close confirmation: count only when result is not an error.
                    # is_error=True is already handled above (continue), so reaching here
                    # means the command succeeded — unlike command-side counting, this
                    # avoids crediting failed closes (permission errors, non-existent issues).
                    if tool_use_id in _issue_close_pending:
                        _issue_close_pending.discard(tool_use_id)
                        issues_closed += 1

                    # CI failure log check confirmation: non-empty output means failures exist.
                    # We don't require a subsequent CI pass in the same session — committing
                    # after finding failures is sufficient evidence of debugging/fix work.
                    if tool_use_id in _ci_failure_check_pending:
                        _ci_failure_check_pending.discard(tool_use_id)
                        # Guard against background-task pointer strings: when CC runs
                        # `gh run view --log-failed` in background mode the immediate
                        # result is "Output is being written to: PATH", not the actual
                        # log output. Resolve the real content before checking non-empty.
                        actual_str = result_str
                        for bg_match in _BG_TASK_RE.finditer(result_str):
                            bg_path = bg_match.group(1)
                            try:
                                actual_str = Path(bg_path).read_text(errors="replace")
                            except OSError:
                                actual_str = ""
                            break
                        if actual_str.strip():
                            _ci_failure_found = True

    duration_s = 0
    if len(timestamps) >= 2:
        duration_s = int((max(timestamps) - min(timestamps)).total_seconds())

    # ci_fixed: True when the session investigated CI failures (--log-failed returned
    # non-empty output) AND produced commits (agent actually fixed the failure).
    # Session-level signal (not per-cycle) since most sessions address one CI issue.
    ci_fixed = _ci_failure_found and bool(git_commits)

    # Resolve server-side merge-commit SHAs for squash-merged PRs. When a session
    # runs `gh pr merge --squash`, GitHub creates the merge commit *server-side*
    # and the session never observes that SHA — so it would be missing from
    # deliverables and not reverse-indexed for revert attribution. Look it up
    # via `gh pr view <N> --json mergeCommit` for every detected merge where we
    # have repo context. Graceful on failure (no gh, network down, auth missing).
    merge_shas = _resolve_merge_shas(pr_merges, pr_context)
    for sha in merge_shas:
        # Label commit message so grep / human-readable audits can tell these
        # apart from locally-observed commits. The SHA is the load-bearing bit —
        # that's what the harm-signal reverse index keys on.
        commit_entry = f"merge-commit ({sha})"
        if commit_entry not in git_commits:
            git_commits.append(commit_entry)
        _record_deliverable_detail(
            detail_by_value,
            value=commit_entry,
            kind="merge_commit",
            provenance_class="server_generated",
            evidence={"source": "gh_api", "action": "gh_pr_merge"},
        )

    # pr_merges entries in deliverables: "merge PR #N" format for readability.
    # git_commits now includes any resolved merge SHAs from the loop above, so
    # they flow into deliverables here without extra bookkeeping.
    deliverables = list(
        dict.fromkeys(
            git_commits + [f"merge {m}" for m in pr_merges] + mutation_deliverables + file_writes
        )
    )
    deliverable_details = _ordered_deliverable_details(deliverables, detail_by_value)

    # Summarize per-tool-call timing: total and max per tool name.
    # Enables detection of slow tests, long pre-commit hooks, and stalled tools.
    tool_time_total: dict[str, float] = {}
    tool_time_max: dict[str, float] = {}
    for name, durs in tool_durations.items():
        tool_time_total[name] = round(sum(durs), 1)
        tool_time_max[name] = round(max(durs), 1)
    total_tool_time_s = round(sum(tool_time_total.values()), 1)
    cc_reasoning_effort, cc_thinking_tokens = _cc_reasoning_telemetry(msgs)

    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "warning_phrase_count": warning_phrase_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "total_tool_time_s": total_tool_time_s,
        "tool_time_total": tool_time_total,
        "tool_time_max": tool_time_max,
        "retry_count": len(retry_candidates),
        "gh_interactions": gh_interactions,
        "prs_submitted": prs_submitted,
        "pr_merges": pr_merges,
        "issues_closed": issues_closed,
        "reviews_submitted": reviews_submitted,
        "comments_posted": comments_posted,
        "issues_created": issues_created,
        "ci_fixed": ci_fixed,
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
        "reasoning_effort": cc_reasoning_effort,
        "thinking_tokens": cc_thinking_tokens or 0,
    }


def _message_content_bytes(msg: dict) -> int:
    """Count UTF-8 bytes of message content (model-independent)."""
    content = msg.get("content", "")
    if isinstance(content, list):
        return sum(len(json.dumps(block, ensure_ascii=False).encode("utf-8")) for block in content)
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    return len(str(content).encode("utf-8"))


def _content_bytes(value: object) -> int:
    """Count UTF-8 bytes for arbitrary event payload content."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, list):
        return sum(_content_bytes(item) for item in value)
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _summarize_message_bytes(
    messages: list[dict[str, object]],
) -> tuple[int | None, int | None, int | None, int | None]:
    """Summarize byte-level context growth from normalized message entries."""
    if not messages:
        return None, None, None, None

    sys_prompt_bytes = 0
    for msg in messages:
        role = msg.get("role")
        msg_bytes = msg.get("bytes")
        if not isinstance(msg_bytes, int):
            continue
        if role == "user":
            break
        if role == "system":
            sys_prompt_bytes += msg_bytes

    first_turn_bytes = 0
    for msg in messages:
        msg_bytes = msg.get("bytes")
        if not isinstance(msg_bytes, int):
            continue
        if msg.get("role") == "assistant":
            break
        first_turn_bytes += msg_bytes

    context_peak_bytes = 0
    cumulative = 0
    for msg in messages:
        msg_bytes = msg.get("bytes")
        if not isinstance(msg_bytes, int):
            continue
        cumulative += msg_bytes
        if msg.get("role") == "assistant":
            context_before = cumulative - msg_bytes
            if context_before > context_peak_bytes:
                context_peak_bytes = context_before

    session_total_bytes: int = sum(b for msg in messages if isinstance(b := msg.get("bytes"), int))

    return (
        sys_prompt_bytes if sys_prompt_bytes > 0 else None,
        first_turn_bytes if first_turn_bytes > 0 else None,
        context_peak_bytes if context_peak_bytes > 0 else None,
        session_total_bytes if session_total_bytes > 0 else None,
    )


def _served_model_fields(served: list[str]) -> dict[str, object]:
    """Usage keys for the model(s) the provider reported serving.

    ``served_model`` is the last reported value (same last-seen rule as
    ``model``); ``served_models`` lists the distinct values, only when a
    session saw more than one (a mid-session fallback or reroute).
    """
    if not served:
        return {}
    fields: dict[str, object] = {"served_model": served[-1]}
    distinct = sorted(set(served))
    if len(distinct) > 1:
        fields["served_models"] = distinct
    return fields


def _served_model_value(value: object) -> str | None:
    if isinstance(value, str) and value and value != "<synthetic>":
        return value
    return None


def extract_usage_gptme(msgs: list[dict]) -> dict:
    """Extract cumulative token usage from a gptme conversation.jsonl trajectory.

    Reads token/cost data from msg.metadata, consistent with how gptme core
    tracks costs in gptme.util.cost_display.gather_conversation_costs().

    Only accumulates tokens from assistant turns (consistent with extract_usage_cc).
    Records the last-seen model (consistent with extract_usage_cc).

    Returns an empty dict if no usage data is found.
    """
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    cost = 0.0
    cost_found = False
    model: str | None = None
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    reasoning_efforts: list[str] = []
    reasoning_tokens = 0
    reasoning_seen = False
    served_models: list[str] = []

    # --- Byte-level metrics (model-independent; ErikBjare/bob#738) ---
    sys_prompt_bytes: int | None = None
    first_turn_bytes: int | None = None
    context_peak_bytes: int | None = None
    session_total_bytes: int | None = None

    _sys_b = 0
    _first_turn_b = 0
    _peak_b = 0
    _cumulative_b = 0
    _total_b = 0
    _first_assistant_seen = False
    _first_user_seen = False
    for msg in msgs:
        role = msg.get("role")
        if role is None:
            continue
        _cb = _message_content_bytes(msg)
        _total_b += _cb
        _cumulative_b += _cb
        if not _first_user_seen:
            if role == "user":
                _first_user_seen = True
            elif role == "system":
                _sys_b += _cb
        if not _first_assistant_seen:
            if role == "assistant":
                _first_assistant_seen = True
            else:
                _first_turn_b += _cb
        if role == "assistant":
            context_before = _cumulative_b - _cb
            if context_before > _peak_b:
                _peak_b = context_before

    if _sys_b > 0:
        sys_prompt_bytes = _sys_b
    if _first_turn_b > 0:
        first_turn_bytes = _first_turn_b
    if _peak_b > 0:
        context_peak_bytes = _peak_b
    if _total_b > 0:
        session_total_bytes = _total_b

    for msg in msgs:
        if msg.get("role") != "assistant":
            continue

        metadata = msg.get("metadata") or {}
        if not metadata:
            continue

        # Last-seen model wins (consistent with extract_usage_cc)
        m = metadata.get("model") or msg.get("model")
        if m:
            model = m
        # Provider-reported model (gptme metadata.served_model); ``model`` is
        # the requested one.
        _sm = _served_model_value(metadata.get("served_model"))
        if _sm is not None:
            served_models.append(_sm)

        # Support both nested format (usage sub-dict) and legacy flat format
        # Select source dict once per message to avoid per-field falsy fallback issues
        usage = metadata.get("usage") or metadata
        turn_input = _as_int(usage.get("input_tokens")) or 0
        turn_output = _as_int(usage.get("output_tokens")) or 0
        turn_cache_read = _as_int(usage.get("cache_read_tokens")) or 0
        turn_cache_create = _as_int(usage.get("cache_creation_tokens")) or 0
        turn_context = turn_input + turn_cache_read + turn_cache_create

        input_tokens += turn_input
        output_tokens += turn_output
        cache_read_tokens += turn_cache_read
        cache_creation_tokens += turn_cache_create
        if sys_prompt_tokens is None and turn_context > 0:
            sys_prompt_tokens = turn_context
        context_peak_tokens = (
            turn_context if context_peak_tokens is None else max(context_peak_tokens, turn_context)
        )
        reported_cost = metadata.get("cost")
        if not isinstance(reported_cost, bool) and isinstance(reported_cost, (int, float)):
            cost += float(reported_cost)
            cost_found = True
        # Reasoning telemetry (gptme/gptme in-flight PR; both fields optional).
        _effort = _normalize_effort(metadata.get("reasoning_effort"))
        if _effort is not None:
            reasoning_efforts.append(_effort)
        _reasoning = _as_int(usage.get("reasoning_tokens"))
        if _reasoning is not None:
            reasoning_tokens += _reasoning
            reasoning_seen = True

    total_tokens = input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens
    has_byte_metrics = any(
        v is not None
        for v in (sys_prompt_bytes, first_turn_bytes, context_peak_bytes, session_total_bytes)
    )
    if total_tokens == 0 and not cost_found and not has_byte_metrics:
        return {}
    result: dict[str, object] = {
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": total_tokens,
        "sys_prompt_tokens": sys_prompt_tokens,
        "context_peak_tokens": context_peak_tokens,
        "sys_prompt_bytes": sys_prompt_bytes,
        "first_turn_bytes": first_turn_bytes,
        "context_peak_bytes": context_peak_bytes,
        "session_total_bytes": session_total_bytes,
    }
    if cost_found:
        result["cost"] = cost
    _dominant_effort = _dominant_value(reasoning_efforts)
    if _dominant_effort is not None:
        result["reasoning_effort"] = _dominant_effort
    if reasoning_seen:
        result["reasoning_tokens"] = reasoning_tokens
    result.update(_served_model_fields(served_models))
    return result


def extract_timings_gptme(msgs: list[dict]) -> dict:
    """Extract per-step phase timings from a gptme conversation.jsonl trajectory.

    Reads ``metadata.timings`` attached by gptme core (gptme/gptme#3436).
    ``ttft_ms``/``gen_ms`` live on assistant messages; ``tool_ms`` lives on the
    system tool-result message that follows them, so it is read from both
    assistant and system messages. Returns session-level aggregates:

    - ``ttft_ms_avg``: mean time-to-first-token across all timed turns (ms)
    - ``ttft_ms_p50``: median TTFT (ms), more robust to outliers
    - ``gen_ms_total``: total generation (streaming) time across the session (ms)
    - ``tool_ms_total``: total tool-execution wall time across the session (ms)
    - ``timed_turns``: number of assistant turns with timing data

    Returns an empty dict when no timing data is present (old sessions, non-gptme
    formats, or sessions before gptme#3436 merged).
    """
    ttft_samples: list[float] = []
    gen_ms_total = 0.0
    tool_ms_total = 0.0

    for msg in msgs:
        role = msg.get("role")
        if role not in ("assistant", "system"):
            continue
        metadata = msg.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        timings = metadata.get("timings")
        if not timings or not isinstance(timings, dict):
            continue
        tool = timings.get("tool_ms")
        if tool is not None:
            tool_ms_total += float(tool)
        if role != "assistant":
            continue
        ttft = timings.get("ttft_ms")
        if ttft is not None:
            ttft_samples.append(float(ttft))
        gen = timings.get("gen_ms")
        if gen is not None:
            gen_ms_total += float(gen)

    if not ttft_samples and gen_ms_total == 0.0 and tool_ms_total == 0.0:
        return {}

    result: dict = {"timed_turns": len(ttft_samples)}
    if ttft_samples:
        result["ttft_ms_avg"] = round(sum(ttft_samples) / len(ttft_samples), 1)
        sorted_samples = sorted(ttft_samples)
        n = len(sorted_samples)
        mid = n // 2
        result["ttft_ms_p50"] = round(
            sorted_samples[mid] if n % 2 else (sorted_samples[mid - 1] + sorted_samples[mid]) / 2,
            1,
        )
    if gen_ms_total > 0.0:
        result["gen_ms_total"] = round(gen_ms_total, 1)
    if tool_ms_total > 0.0:
        result["tool_ms_total"] = round(tool_ms_total, 1)
    return result


def extract_usage_cc(msgs: list[dict]) -> dict:
    """Extract cumulative token usage from a Claude Code trajectory.

    Handles two CC trajectory formats:

    1. **~/.claude/projects/*.jsonl** (durable, per-turn API responses):
       Each ``type="assistant"`` record is a complete API response where
       ``message.usage`` carries the per-turn token counts.  Claude Code
       writes the same response once per streamed content block, so consecutive
       records sharing a ``message.id`` are de-duplicated before summing —
       otherwise
       multi-block responses (tool calls + text) multiply their usage.

    2. **--stream-json log** (streaming events):
       ``type="assistant"`` records are intermediate streaming events where
       ``message.usage`` reflects a partial snapshot — summing them produces
       wrong totals.  The final ``type="result"`` record carries the correct
       cumulative totals and is used instead when present.

    In both formats, per-turn metrics (``sys_prompt_tokens``,
    ``context_peak_tokens``, ``model``) are derived from assistant records.

    Returns an empty dict if no usage data is found.
    """
    # Accumulate per-turn metrics from assistant records regardless of format.
    # Bulk token counts (input/output/cache) are overridden by the result
    # message when present (stream-json format).
    per_turn_input = 0
    per_turn_output = 0
    per_turn_cache_creation = 0
    per_turn_cache_read = 0
    model: str | None = None
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    result_usage: dict | None = None
    stop_reason: str | None = None
    served_models: list[str] = []
    # CC emits one assistant record per streamed content block; the copies of a
    # single response are written as *consecutive* assistant records sharing the
    # same message id and byte-identical usage (verified: 0/356 duplicate groups
    # are non-consecutive; none vary in usage). De-duplicate only such
    # consecutive (message id, usage) repeats, so a genuinely distinct response
    # later in the session — even one that reuses an id, or a retry/resumed turn
    # with identical counters — is never dropped.
    prev_usage_key: tuple[str, int, int, int, int] | None = None

    for record in msgs:
        rec_type = record.get("type")

        if rec_type == "assistant":
            msg = record.get("message", {})
            usage = msg.get("usage") or {}
            turn_input = _as_int(usage.get("input_tokens")) or 0
            turn_output = _as_int(usage.get("output_tokens")) or 0
            turn_cache_create = _as_int(usage.get("cache_creation_input_tokens")) or 0
            turn_cache_read = _as_int(usage.get("cache_read_input_tokens")) or 0
            turn_context = turn_input + turn_cache_create + turn_cache_read

            # A duplicate content block of the same response must not multiply
            # the token totals, but per-turn metadata (model, stop_reason,
            # context) is still accumulated so a differing field on a later
            # block is not silently lost.
            message_id = msg.get("id")
            is_duplicate = False
            if isinstance(message_id, str) and message_id:
                dedup_key = (
                    message_id,
                    turn_input,
                    turn_output,
                    turn_cache_create,
                    turn_cache_read,
                )
                is_duplicate = dedup_key == prev_usage_key
                prev_usage_key = dedup_key
            else:
                prev_usage_key = None

            if not is_duplicate:
                per_turn_input += turn_input
                per_turn_output += turn_output
                per_turn_cache_creation += turn_cache_create
                per_turn_cache_read += turn_cache_read
            if usage and sys_prompt_tokens is None:
                sys_prompt_tokens = turn_context
            if usage:
                context_peak_tokens = (
                    turn_context
                    if context_peak_tokens is None
                    else max(context_peak_tokens, turn_context)
                )
            if msg.get("model"):
                model = msg["model"]
            # CC's assistant message.model is the Anthropic API response's
            # model, i.e. what was served (``<synthetic>`` entries are local).
            _sm = _served_model_value(msg.get("model"))
            if _sm is not None:
                served_models.append(_sm)
            # Track final stop reason — updated on every assistant turn so the
            # last assistant message's reason is the session's terminal signal.
            _sr = msg.get("stop_reason")
            if isinstance(_sr, str) and _sr:
                stop_reason = _sr

        elif rec_type == "result":
            # Stream-json format: result record has correct cumulative totals.
            # Accumulate across multiple result records — resumed/appended
            # stream-json output can contain more than one result record, each
            # representing one sub-session's cumulative totals.
            r_usage = record.get("usage") or {}
            if r_usage:
                if result_usage is None:
                    result_usage = {}
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                ):
                    v = _as_int(r_usage.get(key))
                    if v is not None:
                        result_usage[key] = (result_usage.get(key) or 0) + v

    # Prefer result-message totals (stream-json) over summed assistant events.
    # Fall back per-field to assistant-derived sums for absent/invalid counters
    # so a partial result record doesn't zero out valid counts.
    if result_usage:
        input_tokens = _as_int(result_usage.get("input_tokens")) or per_turn_input
        output_tokens = _as_int(result_usage.get("output_tokens")) or per_turn_output
        cache_creation_tokens = (
            _as_int(result_usage.get("cache_creation_input_tokens")) or per_turn_cache_creation
        )
        cache_read_tokens = (
            _as_int(result_usage.get("cache_read_input_tokens")) or per_turn_cache_read
        )
    else:
        input_tokens = per_turn_input
        output_tokens = per_turn_output
        cache_creation_tokens = per_turn_cache_creation
        cache_read_tokens = per_turn_cache_read

    total_tokens = input_tokens + output_tokens + cache_creation_tokens + cache_read_tokens
    if total_tokens == 0 and model is None:
        return {}
    result: dict = {
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "cache_read_tokens": cache_read_tokens,
        "total_tokens": total_tokens,
        "sys_prompt_tokens": sys_prompt_tokens,
        "context_peak_tokens": context_peak_tokens,
    }
    if stop_reason is not None:
        result["stop_reason"] = stop_reason
    cc_effort, cc_thinking = _cc_reasoning_telemetry(msgs)
    if cc_effort is not None:
        result["reasoning_effort"] = cc_effort
    if cc_thinking is not None:
        result["reasoning_tokens"] = cc_thinking
    result.update(_served_model_fields(served_models))
    return result


def _combine_cc_usage(parts: list[dict]) -> dict:
    """Roll up usage extracted independently from parent and subagents."""
    if not parts:
        return {}

    additive_fields = (
        "input_tokens",
        "output_tokens",
        "cache_creation_tokens",
        "cache_read_tokens",
        "total_tokens",
    )
    result = {
        field: sum(_as_int(part.get(field)) or 0 for part in parts) for field in additive_fields
    }
    # Reasoning tokens are additive too, but only when some part observed them —
    # ``None`` must stay distinguishable from "thought zero tokens".
    if any(part.get("reasoning_tokens") is not None for part in parts):
        result["reasoning_tokens"] = sum(
            _as_int(part.get("reasoning_tokens")) or 0 for part in parts
        )
    # Parent metadata describes the aggregate session. Fall back to a child
    # only when the parent did not carry the field at all.
    for field in (
        "model",
        "sys_prompt_tokens",
        "context_peak_tokens",
        "stop_reason",
        "reasoning_effort",
    ):
        value = next((part.get(field) for part in parts if part.get(field) is not None), None)
        if value is not None:
            result[field] = value
    return result


def extract_signals_codex(msgs: list[dict]) -> dict:
    """Extract productivity signals from Codex CLI .jsonl trajectories.

    Codex format uses typed entries:
    - session_meta: session start metadata
    - turn_context: per-turn context (model, cwd)
    - response_item: messages and tool calls (function_call / function_call_output /
      custom_tool_call for apply_patch, or newer "exec" / custom_tool_call_output
      shell-execution shapes)
    - event_msg: events (token_count, task lifecycle)

    Shell execution appears in two different tool shapes across Codex CLI
    versions:
    - exec_command (function_call) + function_call_output: the older shape,
      command args as a JSON string, plain-string output.
    - exec (custom_tool_call) + custom_tool_call_output: newer shape, where
      `input` is JS source wrapping one or more `tools.exec_command({...})`
      calls, and `output` is either a plain string or a list of content
      blocks (`[{"type": "input_text", "text": "..."}]`).

    File writes are detected from three sources:
    - apply_patch (custom_tool_call): "Add File" / "Update File" directives in patch input
    - exec_command (function_call): shell redirect patterns in the command string
    - exec (custom_tool_call): shell redirect patterns in embedded cmd strings
    Git commits are detected from exec_command, write_stdin, and exec outputs.
    """
    tool_calls: dict[str, int] = {}
    error_count = 0
    git_commits: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    retry_candidates: list[str] = []
    timestamps: list[datetime] = []
    steps = 0
    recent_sigs: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}

    # Track function_call ids for matching with their outputs
    call_id_to_name: dict[str, str] = {}
    pr_create_calls: set[str] = set()
    pr_create_sessions: dict[str, str] = {}
    pr_poll_sessions: dict[str, str] = {}
    prs_submitted: list[str] = []
    pr_urls: list[str] = []

    # Steps count turns (bounded by turn_context records), not individual tool calls.
    # When no turn_context is present, all function_calls fall into one implicit turn.
    current_turn_has_tool = False

    for record in msgs:
        rec_type = record.get("type", "")

        ts = _parse_timestamp(record.get("timestamp", ""))
        if ts is not None:
            timestamps.append(ts)

        if rec_type == "turn_context":
            # New turn boundary: finalize the previous turn's step count
            if current_turn_has_tool:
                steps += 1
            current_turn_has_tool = False

        elif rec_type == "response_item":
            payload = record.get("payload") or {}
            payload_type = payload.get("type", "")

            # Codex uses custom_tool_call (not function_call) for apply_patch.
            # Only "Add File" and "Update File" directives count as writes;
            # "Delete File" removes files rather than writing them.
            if payload_type == "custom_tool_call" and payload.get("name") == "apply_patch":
                tool_calls["apply_patch"] = tool_calls.get("apply_patch", 0) + 1
                current_turn_has_tool = True
                patch_input = payload.get("input", "") or ""
                if isinstance(patch_input, str):
                    for patch_match in re.finditer(
                        r"^\*\*\*\s+(?:Add|Update)\s+File:\s+(.+?)\s*$",
                        patch_input,
                        re.MULTILINE,
                    ):
                        path = patch_match.group(1).strip()
                        if "/journal/" in path or path.startswith("journal/"):
                            journal_paths.append(path)
                        else:
                            file_writes.append(path)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=path,
                                kind="file",
                                provenance_class="tool_authored",
                                evidence={"source": "trajectory", "tool_name": "apply_patch"},
                            )
                            sig = f"apply_patch:{path}"
                            if sig in recent_sigs:
                                retry_candidates.append("apply_patch")
                            recent_sigs.append(sig)
                            if len(recent_sigs) > 20:
                                recent_sigs.pop(0)

            elif payload_type == "function_call":
                tool = payload.get("name", "")
                if tool:
                    tool_calls[tool] = tool_calls.get(tool, 0) + 1
                    current_turn_has_tool = True
                    call_id = payload.get("call_id", "")
                    if call_id:
                        call_id_to_name[call_id] = tool

                    if tool == "write_stdin":
                        args = payload.get("arguments", "")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                args = {}
                        if isinstance(args, dict):
                            session_id = str(args.get("session_id"))
                            if session_id in pr_create_sessions:
                                if args.get("chars", ""):
                                    pr_create_sessions.pop(session_id)
                                else:
                                    pr_create_calls.add(call_id)
                                    pr_poll_sessions[call_id] = session_id

                    # Detect file writes from exec_command arguments
                    if tool == "exec_command":
                        args = payload.get("arguments", "")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except (json.JSONDecodeError, ValueError):
                                pass
                        if isinstance(args, dict):
                            cmd = args.get("cmd") or ""
                            if isinstance(cmd, str) and _has_pr_create_command(cmd):
                                pr_create_calls.add(call_id)
                            _detect_codex_shell_file_writes(
                                cmd,
                                tool_name="exec_command",
                                journal_paths=journal_paths,
                                file_writes=file_writes,
                                detail_by_value=detail_by_value,
                                recent_sigs=recent_sigs,
                                retry_candidates=retry_candidates,
                            )

            # Newer Codex CLI sessions wrap shell execution in a JS-source
            # "exec" custom_tool_call instead of the plain "exec_command"
            # function_call. The `input` field is JS source like:
            #   const r = await tools.exec_command({"cmd":"...","workdir":"..."})
            # and may contain multiple exec_command invocations. Without this
            # branch these sessions report zero tool calls / commits and grade
            # as noop despite doing real work.
            elif payload_type == "custom_tool_call" and payload.get("name") == "exec":
                tool_calls["exec"] = tool_calls.get("exec", 0) + 1
                current_turn_has_tool = True
                call_id = payload.get("call_id", "")
                if call_id:
                    call_id_to_name[call_id] = "exec"

                exec_input = payload.get("input", "") or ""
                if isinstance(exec_input, str):
                    for cmd_match in re.finditer(
                        r'tools\.exec_command\s*\(\s*[^)]*?(?:"cmd"|\bcmd)\s*:\s*("(?:[^"\\]|\\.)*")',
                        exec_input,
                    ):
                        try:
                            cmd = json.loads(cmd_match.group(1))
                        except (json.JSONDecodeError, ValueError):
                            continue
                        if exec_input.count("tools.exec_command") == 1 and _has_pr_create_command(
                            cmd
                        ):
                            pr_create_calls.add(call_id)
                        _detect_codex_shell_file_writes(
                            cmd,
                            tool_name="exec",
                            journal_paths=journal_paths,
                            file_writes=file_writes,
                            detail_by_value=detail_by_value,
                            recent_sigs=recent_sigs,
                            retry_candidates=retry_candidates,
                        )

            elif payload_type == "function_call_output":
                output = _codex_output_text(payload.get("output"))
                call_id = payload.get("call_id", "")
                tool_name = call_id_to_name.get(call_id, "")

                # Error detection from shell output. Async ``wait`` output often
                # nests the actual command result as escaped JSON.
                scan_output, exit_code = _codex_output_metadata(
                    output,
                    allow_legacy_exec_command=(tool_name in ("exec_command", "write_stdin")),
                )
                if exit_code is not None and exit_code != 0:
                    error_count += 1
                if call_id in pr_create_calls:
                    poll_session_id = pr_poll_sessions.get(call_id)
                    previous = (
                        pr_create_sessions.get(poll_session_id, "") if poll_session_id else ""
                    )
                    running = re.search(r"Process running with session ID (\d+)", output)
                    if running:
                        pr_create_sessions[running.group(1)] = previous + "\n" + scan_output
                    else:
                        if poll_session_id:
                            pr_create_sessions.pop(poll_session_id, None)
                        if exit_code == 0:
                            _record_created_prs(
                                previous + "\n" + scan_output,
                                tool_name,
                                prs_submitted,
                                pr_urls,
                                detail_by_value,
                            )

                # Git commit detection from shell output. Codex uses a persistent
                # shell session: an initial exec_command spawns the shell, and
                # subsequent commands (including `git commit`) are piped through
                # write_stdin — so the commit hash often appears in output
                # attached to a write_stdin call. Codex outputs are also verbose
                # (full file dumps), so scan a wider window than the legacy
                # 500-char head.
                if tool_name in ("exec_command", "write_stdin", "wait"):
                    for commit_match in _COMMIT_RE.finditer(scan_output[:8000]):
                        commit_hash = commit_match.group(1)
                        commit_msg = commit_match.group(2).strip()
                        commit_value = f"{commit_msg} ({commit_hash})"
                        git_commits.append(commit_value)
                        _record_deliverable_detail(
                            detail_by_value,
                            value=commit_value,
                            kind="commit",
                            provenance_class="session_committed",
                            evidence={"source": "trajectory", "tool_name": tool_name},
                        )

            # Parallel to function_call_output, but for the "exec" custom_tool_call
            # shape. `output` is either a plain string or a list of content
            # blocks (e.g. [{"type": "input_text", "text": "..."}]).
            elif payload_type == "custom_tool_call_output":
                call_id = payload.get("call_id", "")
                tool_name = call_id_to_name.get(call_id, "")

                if tool_name == "exec":
                    output = _codex_output_text(payload.get("output"))

                    # Error detection from shell output
                    scan_output, exit_code = _codex_output_metadata(output)
                    if exit_code is not None and exit_code != 0:
                        error_count += 1
                    elif call_id in pr_create_calls:
                        if exit_code == 0:
                            _record_created_prs(
                                scan_output, tool_name, prs_submitted, pr_urls, detail_by_value
                            )
                        elif exit_code is None:
                            # A single structured shell result can hand its live
                            # session to later read-only write_stdin polls.
                            header = _CODEX_SCRIPT_WRAPPER_HEADER_RE.match(output)
                            if header:
                                try:
                                    result = json.loads(output[header.end() :])
                                except ValueError:
                                    result = None
                                if (
                                    isinstance(result, dict)
                                    and result.get("exit_code") is None
                                    and type(result.get("session_id")) is int
                                    and isinstance(result.get("output"), str)
                                ):
                                    pr_create_sessions[str(result["session_id"])] = result["output"]

                    for commit_match in _COMMIT_RE.finditer(scan_output):
                        commit_hash = commit_match.group(1)
                        commit_msg = commit_match.group(2).strip()
                        commit_value = f"{commit_msg} ({commit_hash})"
                        git_commits.append(commit_value)
                        _record_deliverable_detail(
                            detail_by_value,
                            value=commit_value,
                            kind="commit",
                            provenance_class="session_committed",
                            evidence={"source": "trajectory", "tool_name": "exec"},
                        )

        elif rec_type == "event_msg":
            payload = record.get("payload") or {}
            if payload.get("type") == "patch_apply_end" and payload.get("success") is True:
                changes = payload.get("changes") or {}
                if not isinstance(changes, dict):
                    continue
                tool_calls["apply_patch"] = tool_calls.get("apply_patch", 0) + 1
                current_turn_has_tool = True
                for raw_path, change in changes.items():
                    if not isinstance(raw_path, str) or not isinstance(change, dict):
                        continue
                    if change.get("type") == "delete":
                        continue
                    path = raw_path.strip()
                    if not path:
                        continue
                    if "/journal/" in path or path.startswith("journal/"):
                        journal_paths.append(path)
                        continue
                    file_writes.append(path)
                    _record_deliverable_detail(
                        detail_by_value,
                        value=path,
                        kind="file",
                        provenance_class="tool_authored",
                        evidence={"source": "trajectory", "tool_name": "apply_patch"},
                    )

    # Finalize the last turn (not followed by another turn_context)
    if current_turn_has_tool:
        steps += 1

    duration_s = 0
    if len(timestamps) >= 2:
        duration_s = int((max(timestamps) - min(timestamps)).total_seconds())

    deliverables = list(dict.fromkeys(git_commits + file_writes + pr_urls))
    deliverable_details = _ordered_deliverable_details(deliverables, detail_by_value)
    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": len(retry_candidates),
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
        "prs_submitted": prs_submitted,
        "reasoning_effort": _codex_reasoning_effort(msgs),
    }


# Tools that write files in Copilot CLI (subset of CC tools, lowercase)
_COPILOT_WRITE_TOOLS = {"edit", "write", "create"}


def extract_signals_copilot(msgs: list[dict]) -> dict:
    """Extract productivity signals from Copilot CLI events.jsonl trajectories.

    Copilot format uses typed events:
    - session.start: session metadata (model, cwd, git context)
    - assistant.message: agent responses with toolRequests[]
    - tool.execution_complete: tool results with success flag
    - assistant.turn_start/turn_end: turn boundaries

    Tool names are lowercase (bash, edit, view, glob, grep).
    """
    tool_calls: dict[str, int] = {}
    error_count = 0
    git_commits: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    retry_candidates: list[str] = []
    timestamps: list[datetime] = []
    steps = 0
    recent_sigs: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}

    # Map toolCallId → tool name for filtering commit detection to bash only
    call_id_to_name: dict[str, str] = {}
    # Set of toolCallIds that dispatched a commit command (git commit / git-safe-commit).
    # When a commit command's result is processed, the full content is scanned instead of
    # the 500-byte window — compound commands push the "[branch sha] msg" line past the window.
    commit_cmd_call_ids: set[str] = set()

    for record in msgs:
        rec_type = record.get("type", "")

        ts = _parse_timestamp(record.get("timestamp", ""))
        if ts is not None:
            timestamps.append(ts)

        if rec_type == "assistant.message":
            data = record.get("data") or {}
            tool_requests = data.get("toolRequests") or []
            step_has_tool = False

            for req in tool_requests:
                tool = req.get("name", "")
                if not tool:
                    continue
                tool_calls[tool] = tool_calls.get(tool, 0) + 1
                step_has_tool = True

                call_id = req.get("toolCallId", "")
                if call_id:
                    call_id_to_name[call_id] = tool

                # Track bash commit commands so the result handler can scan the full output.
                if tool == "bash" and call_id:
                    args = req.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except (json.JSONDecodeError, ValueError):
                            args = {}
                    bash_cmd = args.get("command", "") if isinstance(args, dict) else ""
                    if isinstance(bash_cmd, str) and _COMMIT_CMD_RE.search(bash_cmd):
                        commit_cmd_call_ids.add(call_id)

                # File write detection from edit/write tools
                if tool in _COPILOT_WRITE_TOOLS:
                    args = req.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except (json.JSONDecodeError, ValueError):
                            args = {}
                    if isinstance(args, dict):
                        path = args.get("path", "") or args.get("file_path", "")
                    else:
                        path = ""
                    if path:
                        if "/journal/" not in path:
                            file_writes.append(path)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=path,
                                kind="file",
                                provenance_class="tool_authored",
                                evidence={"source": "trajectory", "tool_name": tool},
                            )
                            sig = f"{tool}:{path}"
                            if sig in recent_sigs:
                                retry_candidates.append(tool)
                            recent_sigs.append(sig)
                            if len(recent_sigs) > 20:
                                recent_sigs.pop(0)
                        else:
                            journal_paths.append(path)

            if step_has_tool:
                steps += 1

        elif rec_type == "tool.execution_complete":
            data = record.get("data") or {}

            # Error detection from tool failure
            if data.get("success") is False:
                error_count += 1

            # Git commit detection from bash tool output
            call_id = data.get("toolCallId", "")
            tool_name = call_id_to_name.get(call_id, "")
            if tool_name == "bash":
                result = data.get("result") or {}
                content = result.get("detailedContent", "") or result.get("content", "")
                if isinstance(content, str):
                    # Scan the full content for commit commands (compound commands push
                    # the "[branch sha] msg" line past the 500-byte window). Keep the
                    # 500-byte window for non-commit commands to avoid false positives
                    # from git log --stat or similar output embedded in file reads.
                    scan_content = content if call_id in commit_cmd_call_ids else content[:500]
                    for commit_match in _COMMIT_RE.finditer(scan_content):
                        commit_hash = commit_match.group(1)
                        commit_msg = commit_match.group(2).strip()
                        commit_value = f"{commit_msg} ({commit_hash})"
                        git_commits.append(commit_value)
                        _record_deliverable_detail(
                            detail_by_value,
                            value=commit_value,
                            kind="commit",
                            provenance_class="session_committed",
                            evidence={"source": "trajectory", "tool_name": "bash"},
                        )

        elif rec_type == "session.error":
            error_count += 1

    duration_s = 0
    if len(timestamps) >= 2:
        duration_s = int((max(timestamps) - min(timestamps)).total_seconds())

    deliverables = list(dict.fromkeys(git_commits + file_writes))
    deliverable_details = _ordered_deliverable_details(deliverables, detail_by_value)
    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": len(retry_candidates),
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
    }


def extract_usage_codex(msgs: list[dict]) -> dict:
    """Extract model, token, and rate-limit info from Codex CLI trajectories.

    Returns an empty dict if no model/usage data is found.
    Omits the ``model`` key when usage data exists but the model was never
    surfaced in a ``turn_context`` record.
    """
    model: str | None = None
    rate_limit_primary: float | None = None
    rate_limit_secondary: float | None = None
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    context_window: int | None = None
    final_total: dict | None = None

    for record in msgs:
        rec_type = record.get("type", "")

        if rec_type == "turn_context":
            m = (record.get("payload") or {}).get("model")
            if m:
                model = m

        elif rec_type == "event_msg":
            payload = record.get("payload") or {}
            if payload.get("type") == "token_count":
                info = payload.get("info") or {}
                if isinstance(info, dict):
                    last = info.get("last_token_usage")
                    if isinstance(last, dict):
                        turn_input = _as_int(last.get("input_tokens"))
                        if turn_input is not None:
                            if sys_prompt_tokens is None:
                                sys_prompt_tokens = turn_input
                            context_peak_tokens = (
                                turn_input
                                if context_peak_tokens is None
                                else max(context_peak_tokens, turn_input)
                            )
                    total = info.get("total_token_usage")
                    if isinstance(total, dict):
                        final_total = total
                    context_window = _as_int(info.get("model_context_window")) or context_window

                rl = payload.get("rate_limits") or {}
                primary = rl.get("primary") or {}
                secondary = rl.get("secondary") or {}
                if primary.get("used_percent") is not None:
                    rate_limit_primary = primary["used_percent"]
                if secondary.get("used_percent") is not None:
                    rate_limit_secondary = secondary["used_percent"]

    if (
        model is None
        and rate_limit_primary is None
        and rate_limit_secondary is None
        and final_total is None
        and context_peak_tokens is None
        and _codex_reasoning_effort(msgs) is None
    ):
        return {}
    result: dict = {}
    if model is not None:
        result["model"] = model
    if rate_limit_primary is not None:
        result["rate_limit_primary_pct"] = rate_limit_primary
    if rate_limit_secondary is not None:
        result["rate_limit_secondary_pct"] = rate_limit_secondary
    if final_total is not None:
        input_tokens = _as_int(final_total.get("input_tokens"))
        output_tokens = _as_int(final_total.get("output_tokens"))
        cache_read_tokens = _as_int(final_total.get("cached_input_tokens"))
        total_tokens = _as_int(final_total.get("total_tokens"))
        if input_tokens is not None:
            result["input_tokens"] = input_tokens
        if output_tokens is not None:
            result["output_tokens"] = output_tokens
        if cache_read_tokens is not None:
            # Normalize Codex's provider field to the SessionRecord schema.
            result["cache_read_tokens"] = cache_read_tokens
        if total_tokens is not None:
            result["total_tokens"] = total_tokens
    if sys_prompt_tokens is not None:
        result["sys_prompt_tokens"] = sys_prompt_tokens
    if context_peak_tokens is not None:
        result["context_peak_tokens"] = context_peak_tokens
    if context_window is not None:
        result["context_window"] = context_window
    codex_effort = _codex_reasoning_effort(msgs)
    if codex_effort is not None:
        result["reasoning_effort"] = codex_effort
    if final_total is not None:
        reasoning_tokens = _as_int(final_total.get("reasoning_output_tokens"))
        if reasoning_tokens is not None:
            result["reasoning_tokens"] = reasoning_tokens
    return result


def _extract_committed_files(git_commits: list[str]) -> list[str]:
    """Extract file paths changed in commits by running git diff-tree.

    Parses commit SHAs from the git_commits list (format: "message (sha)")
    and returns all unique file paths changed across those commits.

    For SHAs that don't resolve in the current repo, tries common submodule
    directories as fallback (cross-repo commits from submodules).

    Returns empty list if git is unavailable or SHAs can't be resolved.
    """
    import subprocess

    shas = []
    for entry in git_commits:
        # Extract SHA from "commit message (abc1234)" format
        m = re.search(r"\(([0-9a-f]{7,40})\)\s*$", entry)
        if m:
            shas.append(m.group(1))

    if not shas:
        return []

    # Discover candidate repos: submodules + sibling git repos in ../
    candidate_repos: list[str] = []

    # Submodules
    try:
        result = subprocess.run(
            ["git", "submodule", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().splitlines():
                parts = line.strip().lstrip("+-U").split()
                if len(parts) >= 2:
                    candidate_repos.append(parts[1])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    # Sibling directories that are git repos (../*)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            from pathlib import Path

            workspace_root = Path(result.stdout.strip())
            parent = workspace_root.parent
            for sibling in parent.iterdir():
                if sibling == workspace_root or not sibling.is_dir():
                    continue
                if (sibling / ".git").exists():
                    candidate_repos.append(str(sibling))
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    def _diff_tree(sha: str, cwd: str | None = None) -> list[str]:
        try:
            cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", sha]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5, cwd=cwd)
            if result.returncode == 0:
                return [line for line in result.stdout.strip().splitlines() if line]
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return []

    files: list[str] = []
    for sha in shas:
        found = _diff_tree(sha)
        if not found:
            for repo_path in candidate_repos:
                found = _diff_tree(sha, cwd=repo_path)
                if found:
                    # Prefix with repo name for context
                    from pathlib import Path as _Path

                    repo_name = _Path(repo_path).name
                    found = [f"{repo_name}/{f}" for f in found]
                    break
        files.extend(found)
    return files


def infer_category(signals: dict) -> str | None:
    """Infer work category from commit messages, committed files, and file writes.

    Uses three signal sources:
    - Conventional commit prefixes and scopes from commit messages
    - File paths changed in commits (via git diff-tree)
    - File paths written by tools during the session

    Returns a category string or None if insufficient signal (< 2 votes).
    """
    commits = signals.get("git_commits", [])
    file_writes = signals.get("file_writes", [])

    # Get actual files changed in commits
    committed_files = _extract_committed_files(commits)

    # (prefix, scope) pairs where the prefix vote is suppressed — the prefix
    # is misleading for these. e.g. "docs(journal)" isn't content work,
    # "chore(submodule)" isn't meaningful. But "feat(sessions)" IS real work.
    _SUPPRESS_PREFIX_PAIRS = {
        ("docs", "journal"),
    }

    # Count commit prefix signals (skip when prefix+scope pair is suppressed)
    prefix_counts: dict[str, int] = {}
    for commit in commits:
        m = re.match(r"(\w+)\(([^)]+)\)", commit)
        if m and (m.group(1).lower(), m.group(2).lower()) in _SUPPRESS_PREFIX_PAIRS:
            continue
        # Extract conventional commit prefix: "type(scope): msg (sha)"
        m = re.match(r"(feat|fix|refactor|perf|test|ci|build|docs|style)\b", commit)
        if m:
            prefix_counts[m.group(1)] = prefix_counts.get(m.group(1), 0) + 1

    # Count scope signals from commits (suppressed scopes are implicitly excluded
    # because they have no entry in scope_to_category, not by explicit loop filtering)
    scope_counts: dict[str, int] = {}
    for commit in commits:
        m = re.match(r"\w+\(([^)]+)\)", commit)
        if m:
            scope = m.group(1).lower()
            scope_counts[scope] = scope_counts.get(scope, 0) + 1

    def _dir_in_path(segment: str, p: str) -> bool:
        """True if `segment` appears as a directory component in path `p`."""
        return bool(re.search(r"(^|/)" + re.escape(segment) + r"(/|$)", p))

    # Path-based signals from tool writes + committed files
    # Committed files are ground truth — weight them higher than tool writes
    all_paths: list[tuple[str, int]] = []
    for p in file_writes:
        all_paths.append((p, 1))
    for p in committed_files:
        all_paths.append((p, 2))  # committed files are stronger signal

    path_signals: dict[str, int] = {}
    for path, weight in all_paths:
        p = path.lower()
        if _dir_in_path("lesson", p) or _dir_in_path("lessons", p) or _dir_in_path("patterns", p):
            path_signals["knowledge"] = path_signals.get("knowledge", 0) + weight
        elif _dir_in_path("test", p) or _dir_in_path("tests", p) or "_test." in p or "test_" in p:
            path_signals["code"] = path_signals.get("code", 0) + weight
        elif _dir_in_path("scripts", p) or _dir_in_path("hooks", p) or _dir_in_path("ci", p):
            path_signals["infrastructure"] = path_signals.get("infrastructure", 0) + weight
        elif _dir_in_path("standup", p) or _dir_in_path("standups", p):
            path_signals["coordination"] = path_signals.get("coordination", 0) + weight
        elif _dir_in_path("tasks", p):
            path_signals["triage"] = path_signals.get("triage", 0) + weight
        elif p.endswith((".py", ".sh", ".ts", ".js", ".rs", ".go")):
            path_signals["code"] = path_signals.get("code", 0) + weight

    # Map commit prefixes → categories
    prefix_to_category = {
        "feat": "code",
        "fix": "code",
        "refactor": "code",
        "perf": "code",
        "test": "code",
        "ci": "infrastructure",
        "build": "infrastructure",
        "docs": "content",
        "style": "code",
    }

    # Scope overrides: certain scopes imply category regardless of prefix
    # Canonical CASCADE categories — used for scope→self fallback below
    CASCADE_CATEGORIES = frozenset(
        {
            "code",
            "infrastructure",
            "content",
            "triage",
            "cross-repo",
            "self-review",
            "strategic",
            "research",
            "monitoring",
            "social",
            "news",
            "cleanup",
            "pm-react",
            "knowledge",
            "coordination",
            "novelty",
        }
    )

    scope_to_category = {
        "lessons": "knowledge",
        "lesson": "knowledge",
        "tasks": "triage",
        "standup": "coordination",
        "orchestration": "coordination",
        "scripts": "infrastructure",
        "hooks": "infrastructure",
        "ci": "infrastructure",
    }

    # Tally votes
    votes: dict[str, int] = {}
    for prefix, count in prefix_counts.items():
        cat = prefix_to_category.get(prefix)
        if cat:
            votes[cat] = votes.get(cat, 0) + count
    for scope, count in scope_counts.items():
        cat = scope_to_category.get(scope)
        if cat:
            # Scope signals are stronger than prefix alone
            votes[cat] = votes.get(cat, 0) + count * 2
        elif scope in CASCADE_CATEGORIES:
            # Unknown scopes that match a valid CASCADE category → self-map
            # This catches strategic/research/monitoring/social/news/self-review
            # scopes that would otherwise fall through to the prefix vote only.
            votes[scope] = votes.get(scope, 0) + count * 2
    for cat, count in path_signals.items():
        votes[cat] = votes.get(cat, 0) + count

    # Fallback heuristic: sessions with significant GitHub interactions but no
    # commit/file-write signals are monitoring sessions (PR reviews, issue triage,
    # notification handling). Threshold of 2 avoids false-positives from sessions
    # that post one incidental comment while doing something else.
    # Checked before vote count so commit-free review sessions aren't left uncategorised.
    if signals.get("gh_interactions", 0) >= 2 and not commits and not file_writes:
        return "pm-react"

    if not votes:
        return None

    best = max(votes, key=lambda k: votes[k])
    # Require at least 2 votes for confident classification
    if votes[best] < 2:
        return None
    return best


_PI_WRITE_TOOLS = {"write", "edit"}
_PI_STOP_REASONS = {"stop", "length", "toolUse", "error", "aborted"}


def _pi_message_usage(message: object) -> dict | None:
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    return usage if isinstance(usage, dict) else None


def extract_signals_pi(msgs: list[dict]) -> dict:
    """Extract productivity signals from a Pi native v3 tree session.

    Every stored entry is analyzed because abandoned branches still executed
    real tools and may have produced durable work. Tree entries are counted
    once each; embedded compaction snapshots are never traversed.
    """
    records = validate_pi_records(msgs)
    tool_calls: dict[str, int] = {}
    error_count = 0
    git_commits: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    retry_candidates: list[str] = []
    timestamps: list[datetime] = []
    steps = 0
    recent_sigs: list[str] = []
    detail_by_value: dict[str, dict[str, object]] = {}
    tool_by_id: dict[str, tuple[str, dict]] = {}
    provider_errors: list[str] = []
    stop_reason: str | None = None
    compaction_count = 0
    branch_summary_count = 0

    for entry in records:
        ts = _parse_timestamp(entry.get("timestamp", ""))
        if ts is not None:
            timestamps.append(ts)

        entry_type = entry.get("type")
        if entry_type == "compaction":
            compaction_count += 1
            continue
        if entry_type == "branch_summary":
            branch_summary_count += 1
            continue
        if entry_type != "message":
            continue

        message = entry.get("message") or {}
        if not isinstance(message, dict):
            continue
        role = message.get("role")

        if role == "assistant":
            reason = message.get("stopReason")
            if reason is not None:
                if reason not in _PI_STOP_REASONS:
                    raise ValueError(f"unsupported persisted Pi stop reason {reason!r}")
                stop_reason = reason
                if reason == "error":
                    error_count += 1
                    error_message = message.get("errorMessage")
                    if isinstance(error_message, str) and error_message:
                        provider_errors.append(error_message)

            step_has_tool = False
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                tool = block.get("name")
                if not isinstance(tool, str) or not tool:
                    continue
                arguments = block.get("arguments")
                if not isinstance(arguments, dict):
                    arguments = {}
                call_id = block.get("id")
                if isinstance(call_id, str) and call_id:
                    tool_by_id[call_id] = (tool, arguments)
                tool_calls[tool] = tool_calls.get(tool, 0) + 1
                step_has_tool = True

                if tool in _PI_WRITE_TOOLS:
                    path = arguments.get("path") or arguments.get("file_path")
                    if isinstance(path, str) and path:
                        normalized_path = path.replace("\\", "/")
                        if "/journal/" in normalized_path or normalized_path.startswith("journal/"):
                            journal_paths.append(path)
                        else:
                            file_writes.append(path)
                            _record_deliverable_detail(
                                detail_by_value,
                                value=path,
                                kind="file",
                                provenance_class="tool_authored",
                                evidence={"source": "trajectory", "tool_name": tool},
                            )
                            sig = f"{tool}:{path}"
                            if sig in recent_sigs:
                                retry_candidates.append(tool)
                            recent_sigs.append(sig)
                            if len(recent_sigs) > 20:
                                recent_sigs.pop(0)
            if step_has_tool:
                steps += 1

        elif role == "toolResult":
            if message.get("isError") is True:
                error_count += 1
            call_id = message.get("toolCallId")
            matched_tool = tool_by_id.get(call_id) if isinstance(call_id, str) else None
            if matched_tool is not None:
                result_tool, result_arguments = matched_tool
            else:
                raw_tool = message.get("toolName")
                result_tool = raw_tool if isinstance(raw_tool, str) else ""
                result_arguments = {}
            if result_tool != "bash":
                continue
            command = result_arguments.get("command")
            if not isinstance(command, str) or not re.search(
                r"(?:^|[;&|]\s*)git(?:-safe)?(?:-commit|\s+commit)\b", command
            ):
                continue
            output = pi_content_text(message.get("content"))
            for commit_match in _COMMIT_RE.finditer(output[:8000]):
                commit_hash = commit_match.group(1)
                commit_msg = commit_match.group(2).strip()
                commit_value = f"{commit_msg} ({commit_hash})"
                git_commits.append(commit_value)
                _record_deliverable_detail(
                    detail_by_value,
                    value=commit_value,
                    kind="commit",
                    provenance_class="session_committed",
                    evidence={"source": "trajectory", "tool_name": "bash"},
                )

    duration_s = 0
    if len(timestamps) >= 2:
        duration_s = int((max(timestamps) - min(timestamps)).total_seconds())

    git_commits = list(dict.fromkeys(git_commits))
    deliverables = list(dict.fromkeys(git_commits + file_writes))
    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": duration_s,
        "retry_count": len(retry_candidates),
        "deliverables": deliverables,
        "deliverable_details": _ordered_deliverable_details(deliverables, detail_by_value),
        "provider_errors": provider_errors,
        "stop_reason": stop_reason,
        "aborted": stop_reason == "aborted",
        "compaction_count": compaction_count,
        "branch_summary_count": branch_summary_count,
    }


def _pi_cost_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def extract_usage_pi(msgs: list[dict]) -> dict:
    """Normalize Pi provider/model/token/cache/cost/stop metadata.

    Usage is summed once across assistant, tool, compaction, and branch-summary
    records in the full retained tree because abandoned branches were billed.
    ``retainedTail`` snapshots are not traversed, preventing compaction from
    duplicating earlier message usage. Provider/model/stop metadata follows the
    active branch.
    """
    records = validate_pi_records(msgs)
    active_records = active_pi_records(msgs)
    provider: str | None = None
    model: str | None = None
    served_models: list[str] = []
    stop_reason: str | None = None
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    reasoning_tokens = 0
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    cost_breakdown = {
        "input": 0.0,
        "output": 0.0,
        "cache_read": 0.0,
        "cache_creation": 0.0,
        "total": 0.0,
    }
    cost_found = False

    for entry in active_records:
        entry_type = entry.get("type")
        if entry_type == "model_change":
            raw_provider = entry.get("provider")
            raw_model = entry.get("modelId")
            if isinstance(raw_provider, str) and raw_provider:
                provider = raw_provider
            if isinstance(raw_model, str) and raw_model:
                model = raw_model
            continue
        if entry_type != "message":
            continue
        message = entry.get("message") or {}
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        raw_provider = message.get("provider")
        raw_model = message.get("model")
        if isinstance(raw_provider, str) and raw_provider:
            provider = raw_provider
        if isinstance(raw_model, str) and raw_model:
            model = raw_model
        # Pi stamps ``responseModel`` only when the response's model differs
        # from the requested id, and only on Chat Completions providers; its
        # absence is "not reported", not "verified equal".
        _sm = _served_model_value(message.get("responseModel"))
        if _sm is not None:
            served_models.append(_sm)
        reason = message.get("stopReason")
        if reason is not None:
            if reason not in _PI_STOP_REASONS:
                raise ValueError(f"unsupported persisted Pi stop reason {reason!r}")
            stop_reason = reason
    for entry in records:
        if entry.get("type") != "message":
            continue
        message = entry.get("message") or {}
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = _pi_message_usage(message)
        if not usage:
            continue
        context_tokens = (
            (_as_int(usage.get("input")) or 0)
            + (_as_int(usage.get("cacheRead")) or 0)
            + (_as_int(usage.get("cacheWrite")) or 0)
        )
        if sys_prompt_tokens is None:
            sys_prompt_tokens = context_tokens
        context_peak_tokens = (
            context_tokens
            if context_peak_tokens is None
            else max(context_peak_tokens, context_tokens)
        )

    usage_found = False
    for usage in pi_usage_sources(records):
        usage_found = True
        turn_input = _as_int(usage.get("input")) or 0
        turn_output = _as_int(usage.get("output")) or 0
        turn_cache_read = _as_int(usage.get("cacheRead")) or 0
        turn_cache_write = _as_int(usage.get("cacheWrite")) or 0
        turn_reasoning = _as_int(usage.get("reasoning")) or 0
        computed_total = turn_input + turn_output + turn_cache_read + turn_cache_write
        reported_total = _as_int(usage.get("totalTokens"))
        if reported_total is not None and reported_total != computed_total:
            raise ValueError(
                "Pi usage totalTokens does not equal input+output+cacheRead+cacheWrite: "
                f"{reported_total} != {computed_total}"
            )
        input_tokens += turn_input
        output_tokens += turn_output
        cache_read_tokens += turn_cache_read
        cache_creation_tokens += turn_cache_write
        reasoning_tokens += turn_reasoning

        cost = usage.get("cost") or {}
        if isinstance(cost, dict):
            turn_cost = {
                "input": _pi_cost_number(cost.get("input")),
                "output": _pi_cost_number(cost.get("output")),
                "cache_read": _pi_cost_number(cost.get("cacheRead")),
                "cache_creation": _pi_cost_number(cost.get("cacheWrite")),
            }
            for key, value in turn_cost.items():
                if value is not None:
                    cost_breakdown[key] += value
            reported_cost = _pi_cost_number(cost.get("total"))
            if reported_cost is not None:
                cost_breakdown["total"] += reported_cost
                cost_found = True
            elif any(value is not None for value in turn_cost.values()):
                cost_breakdown["total"] += sum(
                    value for value in turn_cost.values() if value is not None
                )
                cost_found = True

    if not usage_found and provider is None and model is None and stop_reason is None:
        return {}
    result: dict[str, object] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens,
    }
    if cost_found:
        result["cost"] = cost_breakdown["total"]
        result["cost_breakdown"] = cost_breakdown
    if provider is not None:
        result["provider"] = provider
    if model is not None:
        result["model"] = model
    if stop_reason is not None:
        result["stop_reason"] = stop_reason
    result.update(_served_model_fields(served_models))
    if reasoning_tokens:
        result["reasoning_tokens"] = reasoning_tokens
    if sys_prompt_tokens is not None:
        result["sys_prompt_tokens"] = sys_prompt_tokens
    if context_peak_tokens is not None:
        result["context_peak_tokens"] = context_peak_tokens
    return result


def extract_usage_copilot(msgs: list[dict]) -> dict:
    """Extract model info, byte-level context metrics, and output tokens from Copilot trajectories.

    Copilot events expose ``outputTokens`` per assistant turn but not input tokens,
    so ``sys_prompt_tokens`` / ``context_peak_tokens`` remain unavailable; callers
    should fall back to byte-level estimates for those.  We sum ``outputTokens``
    across all assistant messages to populate ``output_tokens``.

    Model is extracted from ``session.model_change`` events (or ``session.start``).
    Tool requests live on assistant messages and tool outputs live on
    ``tool.execution_complete`` events, so both are counted in the byte-level
    message flow to avoid underestimating context growth.

    Returns an empty dict only when neither model info nor byte metrics are found.
    """
    model: str | None = None
    messages: list[dict[str, object]] = []
    total_output_tokens = 0

    for record in msgs:
        rec_type = record.get("type", "")
        data = record.get("data") or {}
        if not isinstance(data, dict):
            continue
        if rec_type == "session.model_change":
            m = data.get("newModel")
            if m:
                model = m
        elif rec_type == "session.start" and model is None:
            # Some versions may include model in start context
            m = data.get("selectedModel")
            if m:
                model = m

        if rec_type == "system.message":
            messages.append({"role": "system", "bytes": _content_bytes(data.get("content"))})
        elif rec_type == "user.message":
            content = data.get("content")
            if content is None:
                content = data.get("text")
            messages.append({"role": "user", "bytes": _content_bytes(content)})
        elif rec_type == "assistant.message":
            content = data.get("content")
            if content is None:
                content = data.get("text")
            messages.append(
                {
                    "role": "assistant",
                    "bytes": _content_bytes(content) + _content_bytes(data.get("toolRequests")),
                }
            )
            tok = data.get("outputTokens")
            if isinstance(tok, int) and tok > 0:
                total_output_tokens += tok
        elif rec_type == "tool.execution_complete":
            payload = data.get("result")
            if payload is None:
                payload = data.get("error")
            messages.append({"role": "tool", "bytes": _content_bytes(payload)})

    sys_prompt_bytes, first_turn_bytes, context_peak_bytes, session_total_bytes = (
        _summarize_message_bytes(messages)
    )
    if (
        model is None
        and sys_prompt_bytes is None
        and first_turn_bytes is None
        and context_peak_bytes is None
        and session_total_bytes is None
        and total_output_tokens == 0
    ):
        return {}

    usage: dict[str, object] = {}
    if model is not None:
        usage["model"] = model
    if sys_prompt_bytes is not None:
        usage["sys_prompt_bytes"] = sys_prompt_bytes
    if first_turn_bytes is not None:
        usage["first_turn_bytes"] = first_turn_bytes
    if context_peak_bytes is not None:
        usage["context_peak_bytes"] = context_peak_bytes
    if session_total_bytes is not None:
        usage["session_total_bytes"] = session_total_bytes
    if total_output_tokens > 0:
        usage["output_tokens"] = total_output_tokens
    return usage


_GROK_WRITE_TOOLS = {"write", "search_replace"}
_GROK_TERMINAL_OUTPUT_ROOT = Path.home() / ".grok" / "sessions"


def _read_grok_terminal_output(output_file: str, session_id: str | None) -> str:
    """Read a terminal log belonging to the Grok session being analyzed."""
    if not session_id:
        return ""
    try:
        output_path = Path(output_file).resolve()
        if output_path.parent.parent.name != session_id:
            return ""
        if not output_path.is_relative_to(_GROK_TERMINAL_OUTPUT_ROOT.resolve()):
            return ""
        if output_path.parent.name != "terminal" or output_path.suffix != ".log":
            return ""
        if not output_path.is_file():
            return ""
        with output_path.open(errors="replace") as output:
            return output.read(200_000)
    except OSError:
        return ""


def extract_signals_grok(msgs: list[dict]) -> dict:
    """Extract productivity signals from Grok Build streaming-json trajectories.

    Grok format uses typed NDJSON records (--output-format streaming-json):
    - available_commands: tool/command catalog (session start marker)
    - tool_call: agent tool invocation (toolName + rawInput)
    - tool_call_update: execution update (status=completed has rawOutput)
    - text/thought: response/reasoning text deltas
    - usage: per-turn token usage
    - end: session summary (cumulative usage, num_turns, cost)

    Shell tool: run_terminal_command (rawInput.command, rawOutput.output_for_prompt)
    File write tools: write, search_replace (rawInput.path)
    Git commits detected from run_terminal_command rawOutput.output_for_prompt.
    """
    tool_calls: dict[str, int] = {}
    error_count = 0
    git_commits: list[str] = []
    file_writes: list[str] = []
    journal_paths: list[str] = []
    steps = 0
    detail_by_value: dict[str, dict[str, object]] = {}
    call_id_to_input: dict[str, dict] = {}
    current_batch_has_tool = False
    # grok CLI >=0.2.117 runs terminal commands as BACKGROUND TASKS: the
    # run_terminal_command completed update carries only a BackgroundTaskStarted
    # envelope (task_id, output_file) — the actual output arrives later via
    # get_command_or_subagent_output TaskOutput results, or only ever lands in
    # the on-disk output_file. Track pending tasks so commit/journal detection
    # still sees the output (2026-08-20: 6 of 8 productive grok sessions graded
    # noop because commits were invisible to the old inline-output path).
    background_tasks: dict[str, dict[str, str]] = {}  # task_id -> command/output_file
    counted_error_tasks: set[str] = set()
    session_id: str | None = None

    def _scan_command_output(command: str, output_text: str) -> None:
        if not command or not output_text:
            return
        if "git commit" in command or "git-safe-commit" in command:
            for commit_match in _COMMIT_RE.finditer(output_text):
                commit_value = f"{commit_match.group(1)} {commit_match.group(2).strip()}"
                if commit_value not in git_commits:
                    git_commits.append(commit_value)
                    _record_deliverable_detail(
                        detail_by_value,
                        value=commit_value,
                        kind="git_commit",
                        provenance_class="tool_authored",
                        evidence={
                            "source": "trajectory",
                            "tool_name": "run_terminal_command",
                        },
                    )

    def _consume_task_output(result: dict) -> None:
        task_id = str(result.get("task_id", ""))
        task = background_tasks.get(task_id)
        command = str(result.get("command", "") or (task or {}).get("command", ""))
        output_text = str(result.get("output", "") or "")
        exit_code = result.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            nonlocal error_count
            if not task_id or task_id not in counted_error_tasks:
                error_count += 1
            if task_id:
                counted_error_tasks.add(task_id)
        _scan_command_output(command, output_text)

    for record in msgs:
        rec_type = record.get("type", "")
        record_session_id = record.get("sessionId")
        if isinstance(record_session_id, str) and record_session_id:
            session_id = record_session_id

        if rec_type == "tool_call":
            tool_name = record.get("toolName", "")
            raw_input = record.get("rawInput") or {}
            call_id = record.get("toolCallId", "")

            if tool_name:
                tool_calls[tool_name] = tool_calls.get(tool_name, 0) + 1
                current_batch_has_tool = True
            if call_id:
                call_id_to_input[call_id] = raw_input

            if tool_name in _GROK_WRITE_TOOLS:
                path = raw_input.get("path", "")
                if path:
                    if "/journal/" in path:
                        journal_paths.append(path)
                    else:
                        file_writes.append(path)
                    _record_deliverable_detail(
                        detail_by_value,
                        value=path,
                        kind="file",
                        provenance_class="tool_authored",
                        evidence={"source": "trajectory", "tool_name": tool_name},
                    )

        elif rec_type == "tool_call_update":
            if record.get("status") != "completed":
                continue
            call_id = record.get("toolCallId", "")
            raw_output = record.get("rawOutput") or {}
            if not isinstance(raw_output, dict):
                continue

            output_type = raw_output.get("type")
            exit_code = raw_output.get("exit_code")
            if (
                output_type not in {"BackgroundTaskStarted", "TaskOutput"}
                and isinstance(exit_code, int)
                and exit_code != 0
            ):
                error_count += 1

            raw_input = call_id_to_input.get(call_id, {})
            command = raw_input.get("command", "") or raw_output.get("command", "")

            if output_type == "BackgroundTaskStarted":
                task_id = str(raw_output.get("task_id", ""))
                if task_id:
                    background_tasks[task_id] = {
                        "command": str(command or raw_output.get("command", "")),
                        "output_file": str(raw_output.get("output_file", "")),
                    }
                continue

            if output_type == "TaskOutput":
                result = raw_output.get("Result")
                results = (
                    result
                    if isinstance(result, list)
                    else [result]
                    if isinstance(result, dict)
                    else []
                )
                if not results and isinstance(exit_code, int) and exit_code != 0:
                    error_count += 1
                for res in results:
                    if isinstance(res, dict):
                        _consume_task_output(res)
                continue

            # Legacy inline-output shape (grok CLI < 0.2.117)
            _scan_command_output(command, raw_output.get("output_for_prompt", ""))

        elif rec_type == "text" and current_batch_has_tool:
            steps += 1
            current_batch_has_tool = False

    if current_batch_has_tool:
        steps += 1

    # Background git-commit commands whose output never re-entered the
    # transcript: fall back to the on-disk output file (persists under
    # ~/.grok/sessions/.../terminal/).
    for task in background_tasks.values():
        command = task.get("command", "")
        if "git commit" not in command and "git-safe-commit" not in command:
            continue
        output_file = task.get("output_file", "")
        if output_file:
            _scan_command_output(command, _read_grok_terminal_output(output_file, session_id))

    deliverables = list(dict.fromkeys(git_commits + file_writes))
    deliverable_details = _ordered_deliverable_details(deliverables, detail_by_value)

    return {
        "tool_calls": tool_calls,
        "steps": steps,
        "error_count": error_count,
        "git_commits": git_commits,
        "file_writes": file_writes,
        "journal_paths": list(dict.fromkeys(journal_paths)),
        "session_duration_s": None,
        "retry_count": 0,
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
        "summarizer_fired": False,
    }


def extract_usage_grok(msgs: list[dict]) -> dict:
    """Extract token usage from Grok Build streaming-json trajectories.

    Per-turn ``usage`` records provide first/peak context, including caches.
    The final ``end`` record provides cumulative totals, never context size;
    incomplete streams retain the totals observed in their usage records.
    Model name comes from the modelUsage dict (keyed by model id).
    Terminal ``stopReason`` (e.g. ``end_turn``) is copied onto ``stop_reason``
    so post_session / sync can persist the harness-native stop signal.
    """
    token_fields = {
        "input_tokens": "input_tokens",
        "output_tokens": "output_tokens",
        "cache_read_input_tokens": "cache_read_tokens",
        "cache_creation_input_tokens": "cache_creation_tokens",
    }
    totals = dict.fromkeys(token_fields.values(), 0)
    observed = set()
    result: dict = {}
    for record in msgs:
        if record.get("type") != "usage":
            continue
        usage_data = record.get("usage")
        if not isinstance(usage_data, dict):
            continue
        turn_context = 0
        for source, field in token_fields.items():
            value = _as_int(usage_data.get(source))
            if value is not None and value >= 0:
                observed.add(field)
                totals[field] += value
                if field != "output_tokens":
                    turn_context += value
        if turn_context > 0:
            result.setdefault("sys_prompt_tokens", turn_context)
            result["context_peak_tokens"] = max(result.get("context_peak_tokens", 0), turn_context)

    for record in reversed(msgs):
        if record.get("type") != "end":
            continue
        usage_data = record.get("usage") or {}
        for source, field in token_fields.items():
            value = _as_int(usage_data.get(source))
            if value is not None and value >= 0:
                observed.add(field)
                totals[field] = value
        total_tokens = _as_int(usage_data.get("total_tokens"))
        if total_tokens is not None and total_tokens > 0:
            result["total_tokens"] = total_tokens
        model_usage = record.get("modelUsage") or {}
        if model_usage:
            model_name = next(iter(model_usage), None)
            if model_name:
                result["model"] = model_name
        raw_stop = record.get("stopReason")
        if isinstance(raw_stop, str) and raw_stop:
            result["stop_reason"] = raw_stop
        break
    result.update({field: value for field, value in totals.items() if field in observed})
    if observed:
        result.setdefault("total_tokens", sum(totals.values()))
    return result


def extract_from_path(jsonl_path: Path) -> dict:
    """Parse trajectory and return signals + grade in one call.

    Auto-detects format: gptme, Claude Code, Codex, Copilot, Grok Build, or Pi.
    Token usage is extracted when available (CC has full counts, Codex has
    rate-limit percentages only, Copilot has model info only).

    Accepts either a JSONL file path or a gptme session directory
    (containing ``conversation.jsonl``).
    """
    # gptme sessions are directories; resolve to the JSONL file inside
    if jsonl_path.is_dir():
        candidate = jsonl_path / "conversation.jsonl"
        if candidate.exists():
            jsonl_path = candidate
        else:
            raise FileNotFoundError(
                f"{jsonl_path} is a directory and does not contain conversation.jsonl"
            )
    msgs = parse_trajectory(jsonl_path)
    parent_msgs = list(msgs)
    subagent_msgs: list[list[dict]] = []
    child_specs: list = []
    # Include subagent records so their tool calls and file writes count toward
    # the parent session (trajectory attribution, item 1). Keep each transcript
    # separate for usage extraction: a stream-json ``result`` is cumulative for
    # one transcript and must not replace assistant usage from its siblings.
    # Best-effort: subagent resolution must never break signal extraction.
    try:
        from .subagent_summary import ChildSpec
        from .transcript import subagent_record_metadata

        for sub_file, meta, depth in subagent_record_metadata(
            jsonl_path, parent_records=parent_msgs
        ):
            try:
                child_msgs = parse_trajectory(sub_file)
            except (OSError, UnicodeDecodeError) as exc:
                logging.getLogger(__name__).warning(
                    "Skipping unreadable child %s: %s", sub_file, exc
                )
                continue
            # Separately discovered sessions (CC teammates, agy child brains)
            # feed subagent_summary only, matching the Codex rollout contract so
            # fleet totals do not double-count their tokens or deliverables.
            if not meta.get("standalone_session"):
                subagent_msgs.append(child_msgs)
                msgs.extend(child_msgs)
            child_specs.append(
                ChildSpec(
                    records=child_msgs,
                    spawn_depth=depth,
                    session_id=meta.get("session_id") or sub_file.stem,
                    tool_use_id=meta.get("toolUseId"),
                    agent_type=meta.get("agentType"),
                    kind=meta.get("kind") or "subagent",
                    team_name=meta.get("team_name"),
                    member_name=meta.get("member_name"),
                    tmux_pane_id=meta.get("tmux_pane_id"),
                )
            )
    except Exception:
        pass
    fmt = detect_format(msgs)
    if fmt == "codex":
        # Codex children are separate rollout threads. Feed them to the summary
        # only: merging them into ``msgs`` would let their cumulative token
        # events replace the parent's usage.
        try:
            from .subagent_summary import ChildSpec
            from .transcript import _codex_subagent_tree_entries

            for sub_file, thread_id, _parent_id, meta, depth in _codex_subagent_tree_entries(
                jsonl_path
            ):
                try:
                    child_records = parse_trajectory(sub_file)
                except (OSError, UnicodeDecodeError) as exc:
                    logging.getLogger(__name__).warning(
                        "Skipping unreadable Codex child %s: %s", sub_file, exc
                    )
                    continue
                child_specs.append(
                    ChildSpec(
                        records=child_records,
                        spawn_depth=depth,
                        session_id=thread_id or sub_file.stem,
                        agent_type=meta.get("agentType"),
                        member_name=meta.get("member_name"),
                    )
                )
        except Exception:
            pass
    if fmt == "claude_code":
        signals = extract_signals_cc(msgs)
        parent_usage = extract_usage_cc(parent_msgs)
        usage_parts = [parent_usage, *(extract_usage_cc(part) for part in subagent_msgs)]
        usage_parts = [part for part in usage_parts if part]
        usage = _combine_cc_usage(usage_parts)
        # Served identity is the parent's alone: subagents legitimately run
        # other models (e.g. a Haiku explorer under an Opus session).
        for _key in ("served_model", "served_models"):
            if parent_usage.get(_key) is not None:
                usage[_key] = parent_usage[_key]
    elif fmt == "pi":
        signals = extract_signals_pi(msgs)
        usage = extract_usage_pi(msgs)
    elif fmt == "codex":
        signals = extract_signals_codex(msgs)
        usage = extract_usage_codex(msgs)
    elif fmt == "copilot":
        signals = extract_signals_copilot(msgs)
        usage = extract_usage_copilot(msgs)
    elif fmt == "grok":
        signals = extract_signals_grok(msgs)
        usage = extract_usage_grok(msgs)
    elif fmt == "agy":
        from .agy import combine_agy_usage

        signals = extract_signals_agy(msgs)
        signals["deliverable_details"] = _ordered_deliverable_details(signals["deliverables"], {})
        parent_usage = extract_usage_agy(parent_msgs)
        usage = combine_agy_usage(parent_usage, [extract_usage_agy(part) for part in subagent_msgs])
    else:
        signals = extract_signals(msgs)
        usage = extract_usage_gptme(msgs)
        # Children may use different models. Keep parent identity/context metrics
        # while retaining the additive token/cost totals computed above.
        parent_usage = extract_usage_gptme(parent_msgs)
        for key in (
            "model",
            "served_model",
            "served_models",
            "sys_prompt_tokens",
            "context_peak_tokens",
            "sys_prompt_bytes",
            "first_turn_bytes",
            "context_peak_bytes",
            "reasoning_effort",
        ):
            if key in parent_usage:
                usage[key] = parent_usage[key]
            elif key in usage:
                # Parent has no value for this identity/context field, so a
                # child's value must not be reported as the parent's. Reachable
                # when the parent transcript is empty (e.g. a crashed parent
                # with retained children): no byte metrics means ``parent_usage``
                # is ``{}`` and the child's model/served identity would leak.
                usage.pop(key, None)
    inferred_category = infer_category(signals)
    grade = grade_signals(signals, category=inferred_category)
    result: dict = {
        **signals,
        "format": fmt,
        "productive": is_productive(signals),
        "grade": round(grade, 4),
        "inferred_category": inferred_category,
    }
    if usage:
        result["usage"] = usage
    # Attach per-step phase timings when available (gptme/gptme#3436).
    # extract_timings_gptme is format-agnostic: it looks for metadata.timings
    # on any assistant message and returns {} if none found, so it's safe to
    # call for all formats.
    timings = extract_timings_gptme(msgs)
    if timings:
        result["timings"] = timings
    # Subagent structure (count/depth/concurrency/classifier) reuses
    # child_specs already built from the transcripts loaded above so the
    # usage roll-up and this summary cannot diverge. A second tree walk
    # here could resolve a different child set than the usage numbers.
    try:
        from .subagent_summary import empty_summary, summarize_subagents

        harness_map = {
            "gptme": "gptme",
            "claude_code": "claude-code",
            "codex": "codex",
            "copilot": "copilot",
            "grok": "grok",
            "pi": "pi",
            "agy": "agy",
        }
        result["subagent_summary"] = summarize_subagents(
            parent_msgs, child_specs, harness=harness_map.get(fmt, fmt)
        )
    except Exception:
        from .subagent_summary import empty_summary

        result["subagent_summary"] = empty_summary()
    return result

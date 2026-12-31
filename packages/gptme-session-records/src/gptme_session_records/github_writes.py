"""Does a shell command write to GitHub?

Split out of :mod:`gptme_session_records.signals`, which is over the file-size
limit. Commands are parsed, not searched, so a quoted mention or a read through
``gh api`` is not a write.
"""

from __future__ import annotations

import re

from gptme_sessions.shell_parse import (
    _SHELLS,
    _command_substitutions,
    _command_words,
    _gh_api_args,
    _gh_api_endpoint,
    _gh_api_writes,
    _split_shell_segments,
    _strip_heredoc_bodies,
    has_git_push_command,
)

# Regex for gh pr merge command detection (from Bash input).
# Must be command-gated (not just output-gated) because _PR_MERGE_RE patterns
# can appear in test files, file-read results, and other non-merge contexts.
_GH_PR_MERGE_CMD_RE = re.compile(r"\bgh\s+pr\s+merge\b")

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


_GRAPHQL_MUTATION_RE = re.compile(r"^(?:query=)?\s*mutation\b")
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


# Agent wrapper scripts whose invocation posts to GitHub: a PR/issue comment,
# a review-thread reply, a workpad upsert, or a fresh review request. They
# wrap ``gh api`` internally, so the trajectory never shows the ``gh`` call.
_GH_WRAPPER_SCRIPTS = frozenset(
    {"comment-from-stdin.sh", "reply-to-thread.py", "find-or-create-workpad.sh", "ai-review-now.sh"}
)
# Wrappers that write only for one subcommand (``status`` is a read).
_GH_WRAPPER_SUBCOMMANDS = {"greptile-helper.sh": "trigger"}
# Wrappers that write unless one of these flags asks for a read.
_GH_WRAPPER_READ_FLAGS = {"ai-review-dispose.py": frozenset({"--list", "--dry-run"})}
# Wrappers that review and then ``git push`` their trailing arguments.
_PUSH_WRAPPER_SCRIPTS = frozenset({"pm-review-and-push.py"})


def writes_to_github(cmd: str) -> bool:
    """Whether a shell command pushes, or changes anything on GitHub.

    The question to ask about one command when no session grade is involved:
    unlike :func:`_github_side_write`, any push counts, not only a forced one,
    and so do ``gh pr ready`` and GraphQL mutations.
    """
    return has_git_push_command(cmd) or _github_side_write(cmd, every_write=True)


def merges_pr(cmd: str) -> bool:
    """Whether a shell command runs ``gh pr merge``; a quoted mention does not count."""
    return _gh_cmd_matches(_GH_PR_MERGE_CMD_RE, cmd)


def _git_subcommand(words: list[str]) -> str | None:
    """The subcommand of a ``git`` command line, past options such as ``-C DIR``."""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return words[i] if i < len(words) else None


def _is_ungraded_gh_write(words: list[str], segment: str) -> bool:
    """``gh pr ready`` or a GraphQL mutation, which session grades do not count."""
    if words[0].rsplit("/", 1)[-1] != "gh":
        return False
    if words[1:3] == ["pr", "ready"]:
        return True
    if words[1:2] != ["api"] or "graphql" not in words:
        return False
    return any(_GRAPHQL_MUTATION_RE.search(arg) for arg in _gh_api_args(segment) or [])


def _github_side_write(cmd: str, *, every_write: bool = False) -> bool:
    """Whether a shell command changes GitHub-side state without a local commit.

    Counts ``gh`` write commands (``_GH_INTERACTION_RE``), the agent wrapper
    scripts above, and force pushes (direct or through a push wrapper), which
    is how a PR branch is rebased:
    the rebase creates no new commit of the agent's own, so without this a
    rebase-only maintenance session grades as a noop. A plain push is not
    counted; its commits already are. ``every_write`` is for
    :func:`writes_to_github` and counts the writes a grade leaves out.
    """
    if _gh_cmd_matches(_GH_INTERACTION_RE, cmd):
        return True
    cmd = _strip_heredoc_bodies(cmd)
    if any(_github_side_write(sub, every_write=every_write) for sub in _command_substitutions(cmd)):
        return True
    for segment in _split_shell_segments(cmd):
        script = _shell_c_script(segment)
        if script is not None and _github_side_write(script, every_write=every_write):
            return True
        words = _command_words(segment)
        if not words:
            continue
        name = words[0].rsplit("/", 1)[-1]
        if name != "git" and {"-h", "--help"} & set(words[1:]):
            continue  # prints the usage and exits
        if name in _GH_WRAPPER_SCRIPTS:
            return True
        if name in _GH_WRAPPER_SUBCOMMANDS and _GH_WRAPPER_SUBCOMMANDS[name] in words[1:3]:
            return True
        if name in _GH_WRAPPER_READ_FLAGS and not _GH_WRAPPER_READ_FLAGS[name] & set(words[1:]):
            return True
        if every_write and _is_ungraded_gh_write(words, segment):
            return True
        if name == "git" and _git_subcommand(words) == "push":
            push_args = words[words.index("push") + 1 :]
        elif name in _PUSH_WRAPPER_SCRIPTS:
            push_args = words[1:]
        else:
            continue
        if any(w in ("-n", "--dry-run") for w in push_args):
            continue  # a dry run changes nothing on the remote
        if every_write:
            return True
        if any(
            w in ("-f", "--force") or w.startswith(("--force-with-lease", "+")) for w in push_args
        ):
            return True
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

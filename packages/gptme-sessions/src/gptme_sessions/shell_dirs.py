"""Which directory the steps of a Bash command run in.

``shell_cwd_at`` follows the ``cd`` steps of a command; ``command_repo_dir``
finds the checkout its ``git commit``/``git push`` lands in, or None when unsure.
"""

from __future__ import annotations

import os.path
import re

from . import shell_parse
from .shell_parse import (
    _CMD_POS,
    _COMMIT_CMD_RE,
    _GIT_VALUE_OPTS,
    _PUSH_CMD_RE,
    _join_lines,
    _lands_nothing,
    _literal_words,
    _mask_quoted,
    _strip_heredoc_bodies,
    _ts_find_all,
    _words_after,
)

# Command-position git calls; ``git`` is where the call's own words start. Whether
# one lands is up to ``_git_call_dir``: its options can hold a substitution, which
# a pattern for the subcommand would not get past.
_GIT_CALL_AT_CMD_POS_RE = re.compile(
    # ``env X=1 git commit``: assignments can follow the wrapper too.
    _CMD_POS + r"(?:\w+=\S*\s+)*" + r"(?P<git>git(?=\s)|git-safe-commit\b)"
)
# Steps that move the shell, at command position. No target group matched means
# a bare ``cd`` (home). Matched against masked text, where quoted spans are ``x``.
_CD_RE = re.compile(
    r"(?:^|[;&|(\n{!])\s*(?:(?:if|while|until|then|do|else|elif)\s+)*(?:(?:builtin|command)\s+)?"
    r"(?:(?P<stack>pushd|popd)(?=[\s;&|)]|$)"
    r"|cd(?=[\s;&|)]|$)(?:[ \t]+(?:-[LPe@]+|--)(?=[\s;&|)]|$))*"
    r"""(?:[ \t]+(?:"(?P<dq>(?:[^"\\]|\\.)*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s;&|)<>]+)))?)"""
)
# A shell that runs a script given as an argument.
_NESTED_SHELL_RE = re.compile(r"\b(?:eval|(?:ba|z|da|k)?sh\s+(?:-\S+\s+)*-\w*c)\b")
# Things that point git at another repository, or run it elsewhere, in ways the
# directory steps above do not show. (``--git-dir`` counts only on the landing
# call itself, see ``_git_call_dir``: ``git rev-parse --git-dir`` is a question.)
_GIT_ELSEWHERE_RE = re.compile(
    r"\bGIT_(?:DIR|WORK_TREE)\b|\benv(?:[ \t]+(?!git\b)[^\s;&|]+)*?[ \t]+(?:-C|--chdir)"
)
_UNSET_RE = re.compile(r"\bunset(?:[ \t]+(?:-v|\w+)(?=[\s;&|)]|$))+")


def _subshell_spans(cmd: str) -> list[tuple[int, int]]:
    """(open, close) offsets of each balanced ``( … )`` the shell runs as a subshell.

    Parens inside single quotes are literal; a ``$( … )`` inside double quotes
    is still a command substitution, so it opens a span and resets quoting
    until its ``)``, after which the enclosing double quote resumes.
    """
    spans: list[tuple[int, int]] = []
    stack: list[tuple[int, str | None]] = []  # (open offset, quote to restore)
    quote: str | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == "\\":
                i += 1
            elif ch == '"':
                quote = None
            elif ch == "$" and cmd.startswith("(", i + 1):
                i += 1
                stack.append((i, quote))
                quote = None
        elif ch == "\\":
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            stack.append((i, None))
        elif ch == ")" and stack:
            start, quote = stack.pop()
            spans.append((start, i))
        i += 1
    return spans


def shell_cwd_at(cmd: str, cwd: str | None, end: int | None = None) -> str | None:
    """Working directory of the shell at offset ``end`` (default: end of cmd).

    Starts at ``cwd`` and applies each top-level ``cd <dir>`` that executes
    before ``end``, so relative steps resolve as the shell would. A ``cd``
    inside a subshell that has already closed before ``end``, ``(cd x && make)``
    or ``$(cd x; pwd)``, does not move the parent shell.

    Returns ``None`` when the directory is unknown: after a ``cd`` whose target
    needs expansion (``cd "$(git rev-parse --show-toplevel)"``, ``cd $WT``), until
    a later absolute ``cd``. The analyzer cannot expand it the way the shell did.
    """
    end = len(cmd) if end is None else end
    # Positions come from the masked text, so a ``; cd x`` in a quoted argument
    # or a comment is not a step; the targets come from the text itself.
    masked = _mask_quoted(cmd)
    closed = [(a, b) for a, b in _subshell_spans(masked) if b < end]
    here = cwd
    unknown = False
    for m in _CD_RE.finditer(masked, 0, end):
        # The cd itself must sit inside the subshell: in ``cd $(pwd)`` the span
        # is only the cd's argument.
        if any(a <= m.start() and m.end() <= b for a, b in closed):
            continue
        group = m.lastgroup
        target = cmd[slice(*m.span(group))] if group else "~"
        if group == "stack" or target == "-" or (group != "sq" and _needs_expansion(target)):
            here, unknown = None, True
            continue
        step = os.path.expanduser(target)
        if unknown and not os.path.isabs(step):
            continue
        unknown = False
        here = _join_dir(here, step)
    return here


def _needs_expansion(target: str) -> bool:
    return "$" in target or "`" in target


def _join_dir(base: str | None, step: str) -> str:
    if os.path.isabs(step) or not base:
        return step
    return os.path.normpath(os.path.join(base, step))


def _byte_to_char(cmd: str, offset: int) -> int:
    """Convert a UTF-8 byte offset (tree-sitter) to a Python str index."""
    return len(cmd.encode()[:offset].decode("utf-8", errors="ignore"))


def _ts_git_call_starts(cmd: str) -> set[int]:
    """Tree-sitter: where each git (or git-safe-commit) command word starts."""
    return {
        _byte_to_char(cmd, child.start_byte)
        for node in _ts_find_all(shell_parse._PARSER.parse(cmd.encode()).root_node, "command")
        for child in node.children
        if child.type == "command_name" and child.text in (b"git", b"git-safe-commit")
    }


def _is_split(word: str) -> bool:
    """Whether a word from ``_words_after`` holds a substitution.

    That function cuts ``$(cat dir)`` into words, also inside double quotes.
    """
    word = re.sub(r"'[^']*'", "", word)
    return "$(" in word or "`" in word


def _lands_after_substitution(cmd: str, start: int) -> bool:
    """Whether the git call at ``start`` commits or pushes, past a ``$(...)`` option value."""
    tail = re.sub(r"\$\([^()]*\)|`[^`]*`", " ", _mask_quoted(cmd)[start:], count=1)
    words = re.split(r"[;&|\n]", tail, maxsplit=1)[0].split()
    sub = next((k for k, w in enumerate(words) if w in ("commit", "push")), None)
    return sub is not None and not _lands_nothing(words[sub + 1 :], push=words[sub] == "push")


def _git_call_dir(cmd: str, cwd: str | None, start: int) -> tuple[bool, str | None]:
    """Whether the git call at ``start`` lands a commit or push, and in which directory."""
    name, *words = _words_after(cmd, start)
    here = shell_cwd_at(cmd, cwd, start)
    # An unknown ``cd`` (``cd $VAR``) leaves a relative ``-C`` without a base.
    # (Probing from a real base tells this apart from "no cwd supplied".)
    unknown = here is None and shell_cwd_at(cmd, "/", start) is None
    if name == "git-safe-commit":
        return not _lands_nothing(words), here
    i = 0
    elsewhere = False
    while i < len(words) and words[i].startswith("-"):
        takes_value = words[i] in _GIT_VALUE_OPTS
        if any(_is_split(word) for word in words[i : i + 1 + takes_value]):
            # The word after a cut substitution is not the subcommand. Whether the
            # call lands is read from the words that follow; its directory counts
            # as unknown.
            return _lands_after_substitution(cmd, start), None
        if words[i].startswith(("--git-dir", "--work-tree")):
            elsewhere = True
        if words[i] == "-C" and i + 1 < len(words):
            word = words[i + 1]
            step = os.path.expanduser(_literal_words([word])[0])
            if not word.startswith("'") and _needs_expansion(word):
                here, unknown = None, True
            elif os.path.isabs(step) or not unknown:
                here, unknown = _join_dir(here, step), False
        i += 1 + takes_value
    subcommand = words[i] if i < len(words) else None
    lands = subcommand in ("commit", "push") and not _lands_nothing(
        words[i + 1 :], push=subcommand == "push"
    )
    return lands, None if elsewhere else here


def command_repo_dir(cmd: str, cwd: str | None = None) -> str | None:
    """Directory a command's ``git commit``/``git push`` runs in.

    Finds the calls that land something, not mentions of them in comments,
    quotes or heredocs. Starts at ``cwd`` and applies each ``cd <dir>`` before
    the call, then the call's own ``git -C <dir>``, so relative steps resolve as
    the shell would. Returns a local directory (not a remote slug); callers
    resolve the remote if they need one.

    Returns ``None`` when the directory is unknown, so that a caller publishing
    by repository never guesses: an unexpanded ``cd``/``-C`` target, ``pushd``,
    ``GIT_DIR`` and the like, calls in different directories, or a call inside
    a script passed to another shell.
    """
    cmd = _join_lines(_strip_heredoc_bodies(cmd))
    masked = _mask_quoted(cmd)
    # Both finders: the regex misses calls whose options hold a substitution,
    # tree-sitter those behind a wrapper such as ``timeout 60``.
    starts = {m.start("git") for m in _GIT_CALL_AT_CMD_POS_RE.finditer(masked)}
    if shell_parse._TREE_SITTER_AVAILABLE:
        starts |= _ts_git_call_starts(cmd)
    calls = [_git_call_dir(cmd, cwd, start) for start in sorted(starts)]
    dirs = {directory for lands, directory in calls if lands}
    mentions = {m.start() for r in (_COMMIT_CMD_RE, _PUSH_CMD_RE) for m in r.finditer(cmd)}
    if (dirs or mentions) and _GIT_ELSEWHERE_RE.search(_UNSET_RE.sub("", masked)):
        return None
    quoted = {i for i in mentions if masked[i] != cmd[i]}
    # The script of ``bash -c '...'`` is quoted, so its calls are not in ``calls``;
    # nor is a call behind a command neither finder knows to be a wrapper.
    if (quoted and _NESTED_SHELL_RE.search(masked)) or mentions - quoted - starts:
        return None
    if not dirs:
        return shell_cwd_at(cmd, cwd)
    if len(dirs) > 1:
        return None
    return dirs.pop()

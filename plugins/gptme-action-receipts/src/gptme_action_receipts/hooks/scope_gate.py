"""Scope-check gate for gptme-action-receipts — Phase 2.

Runs synchronously after the ledger write (Phase 1) and before tool execution.
Returns a violation description string when an out-of-scope action is detected,
or None when the action is permitted.

In ``warn`` mode the gate is fail-open: an extraction or config error never
crashes or blocks. In ``block`` mode it fails closed: a sensitive command whose
repo cannot be resolved is judged as ``<unresolved: ...>`` (only a ``*`` entry
allows it), and an unexpected error denies the call.
"""

from __future__ import annotations

import contextvars
import copy
import fnmatch
import itertools
import logging
import os
import re
import shlex
import subprocess
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gptme_action_receipts.hooks import merge_scan
from gptme_action_receipts.hooks.shell_text import (  # noqa: F401
    _DIR_CHANGE_RE,
    _GH_SHORT_BOOL,
    _GH_SHORT_VALUE,
    _HASH,
    _NL,
    _OPERATORS,
    _OPERATORS_LONGEST,
    _REDIRECTS,
    _SEGMENT_END_RE,
    _SEPARATORS,
    _UNRESOLVED,
    _mark_newlines,
    _protect_hashes,
    _quote_walk,
    _repo_before_quote_debris,
    _selector_words,
    _short_group_repo,
    _split_operators,
    _strip_heredoc_bodies,
    _tokenize,
    _without_stray_quote,
)

from .git_config import (  # noqa: F401
    _EXTRACT_TIMEOUT,
    _GLOB_CHARS,
    _branch_name,
    _config_forces_push,
    _current_branch,
    _default_push_destinations,
    _default_push_remote,
    _destination_names,
    _git_config,
    _GitConfigExpansion,
    _GitUnknown,
    _remote_mirrors,
    _upstream_destinations,
)
from .session_taint import (
    GIT_RETARGET,
    INHERITED_ENV,
    TAINT_MARKER,
    TAINTED_SESSIONS,
    call_unnamed_writes,
    inherited_env_mentions,
    taint_hint,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Sensitive-action patterns                                                    #
# --------------------------------------------------------------------------- #

_REPO_PATTERN = r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+"


def _extract_gh_repo(command: str, workspace: Path | None) -> str | None:
    """Extract owner/repo from a gh command (the pattern fallback's reader).

    Without ``workspace``, only a repo the command names itself:

    - When the text parses, the walk's own ``gh`` parser reads it: a ``-R``/
      ``--repo`` flag (also inside a combined short-flag group), a PR URL or
      ``OWNER/REPO#N`` selector, a ``repo delete`` positional. Comments and
      flag values (``--body``, ``-t``) are not selectors.
    - Unparseable text: a ``-R``/``--repo`` flag or a positional repo as
      before; a PR URL or a combined group holding ``R`` cannot be placed, so
      the target is unresolved.

    With ``workspace`` (an implicit target): the same default-remote resolver
    as the walk. The gate cannot see whether the command dropped an inherited
    ``GH_REPO`` (``env -u``, ``env -i``), so disagreement is unresolved.
    """
    try:
        # No comment handling: shlex ends a word at any ``#``, even mid-word
        # (``fix#12``, a URL fragment), where bash keeps a literal, and that
        # would drop a real ``-R`` after it. A comment naming a second repo
        # is caught by the two-repo rule below.
        words = shlex.split(command)
    except ValueError:
        words = None
    if words is None:
        # Unparseable text cannot say which ``-R`` is the real one: body text
        # (an apostrophe, an escaped quote) can name a repo too. Fail closed.
        if re.search(r"(?<![\w-])-[A-Za-z]+R", command):
            return _UNRESOLVED.format(
                f"short flag group in unparsed text: {command.strip()}"
            )
        flag = r"(?:^|\s)(?:--repo|-R)(?:\s|=|(?=[A-Za-z0-9_]))"
        if re.search(flag, command):
            named = sorted(set(re.findall(flag + r"(" + _REPO_PATTERN + r")", command)))
            return _UNRESOLVED.format(f"--repo in unparseable text {named}")
    if words is not None:
        # Read the parsed words, not the raw text: ``--body 'see -R a/b'`` is one
        # word whose text names no repo.
        flag_repos: set[str] = set()  # lowercased: GitHub repo names are
        flag_repo: str | None = None
        positionals: list[str] = []
        i = 0
        while i < len(words):
            word = words[i]
            opt, eq, value = word.partition("=")
            if opt in ("-R", "--repo"):
                if not eq and i + 1 < len(words):
                    value, i = words[i + 1], i + 1
                flag_repo = value
                flag_repos.add(value.lower())
            elif word.startswith("-R") and len(word) > 2:
                flag_repo = word[2:]
                flag_repos.add(flag_repo.lower())
            elif re.match(r"-[A-Za-z]{2,}", word):
                # A combined group (``-yR evil/x``): read it as the walk does.
                group_repo, take_next = _short_group_repo(word)
                if take_next and i + 1 < len(words):
                    if take_next == "repo":
                        group_repo = words[i + 1]
                    i += 1
                if group_repo:
                    if group_repo.startswith("<unresolved"):
                        return group_repo
                    flag_repo = group_repo
                    flag_repos.add(group_repo.lower())
            elif opt in _GH_FLAGS_WITH_VALUE:
                i += 0 if eq else 1  # its value is text, not a repo or selector
            elif not word.startswith("-"):
                positionals.append(word)
            i += 1
        if len(flag_repos) > 1:
            # Escaped quotes can leave body text parsed as flags, and the last
            # one would win: more than one distinct repo is unresolved.
            return _UNRESOLVED.format(f"--repo names {sorted(flag_repos)}")
        if (
            positionals[:3] == ["gh", "pr", "merge"]
            and len(positionals) > 3
            and (
                _PULL_URL_RE.match(positionals[3])
                or re.fullmatch(r"(" + _REPO_PATTERN + r")#\d+", positionals[3])
                or "$" in positionals[3]
                or "`" in positionals[3]
            )
        ):
            # A shell selector is a branch name, not gptme's native-tool
            # shorthand. Do not authorize it against the apparent prefix.
            if re.fullmatch(r"(" + _REPO_PATTERN + r")#\d+", positionals[3]):
                return _UNRESOLVED.format("ambiguous shell PR selector")
            # Keep URL resolution identical to the walk, including conflicts
            # with --repo and unknown shell expansions.
            action = _gh_action(words, None, {})
            if action is not None and action[1] is not None:
                return action[1]
        if flag_repo is not None:
            if re.fullmatch(_REPO_PATTERN, flag_repo):
                return flag_repo
            return _UNRESOLVED.format(f"--repo {flag_repo}")
        # Positional owner/repo: gh repo delete / gh release delete / gh repo view
        for word, nxt in zip(positionals, positionals[1:]):
            if word in ("delete", "view", "clone", "archive") and re.fullmatch(
                _REPO_PATTERN, nxt
            ):
                return nxt
    else:
        m = re.search(r"(?:--repo|-R)(?:\s+|=)?(" + _REPO_PATTERN + r")", command)
        if m:
            return m.group(1)
        m = re.search(
            r"(?:delete|view|clone|archive)\s+(" + _REPO_PATTERN + r")", command
        )
        if m:
            return m.group(1)
    if not workspace:
        return None
    default_repo = _gh_default_repo(workspace)
    inherited = os.environ.get("GH_REPO")
    if inherited and default_repo and inherited.lower() != default_repo.lower():
        return _UNRESOLVED.format(
            f"inherited GH_REPO {inherited} with default repo {default_repo}"
        )
    # No known default: an inherited GH_REPO alone cannot vouch for the target.
    return default_repo


def _extract_git_push_repo(command: str, workspace: Path | None) -> str | None:
    """Extract owner/repo for a git push command via remote URL resolution."""
    remote = _extract_git_push_remote(command)
    if remote is None:
        remote = "origin"

    repo = _parse_repo_from_url(remote)
    if repo is not None:
        return repo

    if workspace:
        urls = _git_push_urls(["-C", str(workspace)], remote)
        parsed = [_parse_repo_from_url(u) for u in urls or []]
        if None in parsed:
            # A pushurl that names no repo is a push to somewhere unknown.
            return _UNRESOLVED.format(f"push to {remote} has an unparseable pushurl")
        repos = {r for r in parsed if r}
        if len(repos) > 1:
            # A push goes to every pushurl; one repo cannot stand for them all.
            return _UNRESOLVED.format(f"push to {remote} reaches {sorted(repos)}")
        if repos:
            return repos.pop()
    return None


def _extract_git_push_remote(command: str) -> str | None:
    """Return the git push remote argument, ignoring flags before the remote."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return None

    try:
        push_index = next(
            i
            for i in range(len(parts) - 1)
            if parts[i] == "git" and parts[i + 1] == "push"
        )
    except StopIteration:
        return None

    tokens = parts[push_index + 2 :]
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            continue
        if token.startswith("-"):
            skip_next = _push_opt_takes_value(token)
            continue
        return token

    return None


def _parse_repo_from_url(url: str) -> str | None:
    """Convert git remote URL to 'owner/repo' string."""
    # SSH: git@github.com:owner/repo.git
    m = re.search(r"[:/]([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+?)(?:\.git)?$", url)
    return m.group(1) if m else None


# --------------------------------------------------------------------------- #
# Directory-aware command walk                                                 #
# --------------------------------------------------------------------------- #
#
# The repo a git/gh command acts on depends on the directory it runs in, which
# an earlier ``cd``/``pushd`` (in this command or, through the persistent shell,
# an earlier call), ``git -C``, ``GIT_DIR`` or ``gh -R``/``GH_REPO`` can change.
# Resolving every command against the workspace's ``origin`` judged a force
# push in ``cd /tmp/worktrees/gptme && git push -f`` against the workspace repo.
# The walk below tracks the directory per simple command and resolves each
# sensitive action against it. A directory it cannot know (``cd "$WT"``,
# ``cd -``) yields an ``<unresolved ...>`` repo, which no allowlist entry but
# ``*`` matches, so block mode denies rather than guessing.

_WRAPPERS = {"command", "builtin", "exec", "nohup", "time", "env"}
_RUN_THROUGH = {"git", "gh", "gh-stack", "bash", "sh", "zsh"}
_WALKED = _RUN_THROUGH | {"cd", "pushd", "popd", "export", "eval"}
# Control flow and grouping: whether a ``cd`` inside them ran, and where a
# function body runs, is not known from the text, so the walk does not model them.
_KEYWORDS = {
    "if", "then", "else", "elif", "fi", "while", "until", "do", "done", "for",
    "case", "esac", "select", "function", "coproc", "{", "}", "!", "[[", "]]",
}  # fmt: skip
# Text the walk cannot see into: a heredoc body or a substitution can run a
# command (``bash <<EOF``, ``$(gh pr merge 1)``) in a directory it does not know.
_GH_API_WRITE_HINT_RE = re.compile(
    r"\bgh\s+(?:\S+\s+)*?api\b[^\n;&|]*?\s(?:-X|--method|-f|-F|--field|--raw-field|--input)\b"
    r"|\bgh\s+(?:\S+\s+)*?api\s+graphql\b"
)
# ``$(...)`` is not here: the walk recurses into it (``_substitutions``). What
# stays opaque is text it cannot see into: a backtick or process substitution,
# and a heredoc that may be fed to a shell (``_hidden_text``).
_HEREDOC_OPEN_RE = re.compile(r"(?<!<)<<(?!<)")
_BACKTICK_RE = re.compile(r"`|[<>]\(")
# A hidden ``gh api`` write is only treated as a merge when the hidden text says
# merge or reads a body the gate cannot see (a file, stdin, ``$(cat ...)``).
_MERGE_WORD_RE = re.compile(r"merge", re.IGNORECASE)
_HIDDEN_INPUT_RE = re.compile(
    r"--input\b|(?:-F|--field|-f|--raw-field)\s+\S*=@|\$\(\s*(?:cat\b|<)"
)
# Something later in the command line that runs text it was given.
_SHELL_SINK_RE = re.compile(
    r"\|&?\s*(?:\S+\s+)*?(?:bash|sh|zsh|dash|xargs|source|eval)\b|\b(?:source|eval)\b"
)
# Commands that only print or search the text they are given, so a quoted
# command name in their arguments is data, not an action. Not ``find``,
# ``awk`` or ``sed``: those can run a command.
_INERT_TEXT_COMMANDS = {
    "grep", "egrep", "fgrep", "rg", "ag", "ack", "echo", "printf", "cat",
    "head", "tail", "less", "more", "wc", "man", "which", "type",
}  # fmt: skip
_INERT_GIT_SUBCOMMANDS = {
    "grep", "log", "show", "diff", "blame", "shortlog", "commit", "tag",
}  # fmt: skip
# ``gh`` subcommands whose text arguments are a message or body: a command name
# inside them is prose, not an action (``gh pr comment 7 --body "run ..."``).
_INERT_GH_SUBCOMMANDS = {
    ("pr", "comment"), ("pr", "create"), ("pr", "edit"), ("pr", "review"),
    ("issue", "comment"), ("issue", "create"), ("issue", "edit"),
}  # fmt: skip
# Prefixes that run the next command in the same directory. ``sudo`` also
# resets the environment (so ``GH_REPO`` is lost). Anything else is unknown.
_SAME_DIR_PREFIXES = {"timeout", "nice", "ionice", "stdbuf", "setsid", "chrt"}
_USER_PREFIXES = {"sudo", "doas"}
_PREFIX_VALUE_FLAGS = {
    "-n", "-s", "-k", "-u", "-g", "-p", "--signal", "--kill-after", "--user",
    "--group", "--adjustment",
}  # fmt: skip
_SHELL_C_FLAG_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
_PREFIX_WORD_RE = re.compile(r"^[A-Za-z0-9._-]+$")


_DECODED = "command output run as a command"
# A substitution that decodes or fetches text for the shell to run: the gate
# cannot see the command it produces. ``eval "$(ssh-agent -s)"`` is not one.
_DECODER_RE = re.compile(
    r"\b(?:base64|b64decode|xxd|openssl|gunzip|zcat|uudecode|curl|wget)\b"
    r"|(?<![\w-])rev(?![\w-])"
)


def _runs_decoded_output(text: str) -> bool:
    """Does ``text`` hold a ``$(...)``/backtick that decodes or downloads the
    command it runs (``eval "$(echo ... | base64 -d)"``)?"""
    return ("$(" in text or "`" in text) and bool(_DECODER_RE.search(text))


def _prefix_kind(prefix: list[str]) -> str | None:
    """``"same-dir"``, ``"user"`` or None for the words before a git/gh command.

    Only a prefix made of the wrapper and plain options or option values keeps
    the directory known; ``timeout 60 ssh host git ...`` is not one."""
    name = os.path.basename(prefix[0])
    if name in _USER_PREFIXES:
        kind = "user"
    elif name in _SAME_DIR_PREFIXES:
        kind = "same-dir"
    else:
        return None
    for i, word in enumerate(prefix[1:], 1):
        if word.startswith("-"):
            if kind == "user" and (
                word in ("-i", "-s", "-E", "--login", "--shell")
                or word.startswith(("-D", "--chdir", "--preserve-env"))
            ):
                return None  # moves the directory or keeps the environment
            continue
        if _DURATION_RE.match(word):
            continue
        if prefix[i - 1] in _PREFIX_VALUE_FLAGS and _PREFIX_WORD_RE.match(word):
            continue
        return None
    return kind


def _substitutions(word: str) -> list[str] | None:
    """Inner text of each ``$(...)`` in a word; None if one is unbalanced."""
    out: list[str] = []
    i = 0
    while (start := word.find("$(", i)) != -1:
        depth, j, quote = 1, start + 2, ""
        while j < len(word) and depth:
            c = word[j]
            if quote:
                if c == quote:
                    quote = ""
                elif c == "\\" and quote == '"':
                    j += 1
            elif c in "'\"":
                quote = c
            elif c == "\\":
                j += 1
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            j += 1
        if depth:
            return None
        out.append(word[start + 2 : j - 1])
        i = j
    return out


def _segment_words(text: str, pos: int) -> list[str]:
    """Words of the simple command containing ``pos``, up to ``pos``."""
    start = max((e.end() for e in _SEGMENT_END_RE.finditer(text, 0, pos)), default=0)
    head = text[start:pos]
    if "$(" in head:  # ``--body "$(cat <<EOF``: the command inside the substitution
        head = head.rsplit("$(", 1)[1]
    words = head.split()
    while words and (
        _ASSIGN_RE.match(words[0]) or words[0] in _WRAPPERS or words[0] == "("
    ):
        words.pop(0)
    return words


def _is_inert_text(text: str, pos: int) -> bool:
    """Is the match at ``pos`` an argument of a command that only prints or
    searches it (``rg "<command>" plugins/``), and nothing runs it later?"""
    words = _segment_words(text, pos)
    if not words or "--pre" in words or _SHELL_SINK_RE.search(text[pos:]):
        return False
    first = os.path.basename(words[0])
    if first == "git":
        return any(w in _INERT_GIT_SUBCOMMANDS for w in words[1:3])
    if first == "gh":
        return tuple(words[1:3]) in _INERT_GH_SUBCOMMANDS
    return first in _INERT_TEXT_COMMANDS


# Commands that read a heredoc as data: ``cat`` prints it, ``gh``/``git`` take it
# as a body or message (``--body-file - <<EOF``). Anything else may run it.
_HEREDOC_DATA_COMMANDS = {"cat", "gh", "git"}


def _hidden_text(text: str) -> str | None:
    """Why part of ``text`` is invisible to the walk, or None."""
    if m := _BACKTICK_RE.search(text):
        return f"{m.group(0)!r} (backtick or process substitution)"
    for m in _HEREDOC_OPEN_RE.finditer(text):
        words = _segment_words(text, m.start())
        if not words or os.path.basename(words[0]) not in _HEREDOC_DATA_COMMANDS:
            return "'<<' (heredoc fed to a command that may run it)"
        # The body is data, so ``open source`` in it is not a ``source`` sink.
        if _SHELL_SINK_RE.search(_strip_heredoc_bodies(text[m.start() :])):
            return "'<<' (heredoc piped to a shell)"
    return None


_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_PULL_URL_SEARCH = r"https?://(?:www\.)?github\.com/(" + _REPO_PATTERN + r")/pull/\d+"
_PULL_URL_RE = re.compile("^" + _PULL_URL_SEARCH)
_FORCE_FLAG_RE = re.compile(
    r"^(?:--force(?:-[A-Za-z]+)*(?:=.*)?|-[A-Za-z]*f[A-Za-z]*)$"
)
_GIT_OPTS_WITH_VALUE = {
    "-c",
    "--exec-path",
    "--namespace",
    "--work-tree",
    "--config-env",
}
# Flags of ``gh pr merge``/``repo delete``/``release delete`` whose next word is
# their value (a subject, body, email or SHA), not a positional argument.
_GH_FLAGS_WITH_VALUE = {
    "-t",
    "--subject",
    "-b",
    "--body",
    "-F",
    "--body-file",
    "-A",
    "--author-email",
    "--match-head-commit",
}
_GH_SCOPES = {
    ("pr", "merge"): "merge_repos",
    ("stack", "merge"): "merge_repos",  # the gh-stack extension
    ("repo", "delete"): "repo_delete",
    ("release", "delete"): "release_delete",
}
_GH_EXTENSION_WORDS = {"extension", "extensions", "ext"}

Cwd = Path | str | None  # a directory, an _UNRESOLVED marker, or unknown


def _chdir(cwd: Cwd, arg: str | None) -> Cwd:
    if isinstance(cwd, str):
        return cwd
    if arg is None:
        return Path.home()
    if arg.startswith(("$HOME", "${HOME}")) and os.environ.get("HOME"):
        rest = arg.split("}", 1)[1] if arg.startswith("${") else arg[5:]
        if not rest or rest.startswith("/"):
            arg = os.environ["HOME"] + rest
    if arg == "-" or any(c in arg for c in "$`*?[{"):
        return _UNRESOLVED.format(f"cd {arg}")
    try:
        path = Path(arg).expanduser()
    except RuntimeError:  # ``~user`` with no such user, or no HOME
        return _UNRESOLVED.format(f"cd {arg}")
    if not path.is_absolute():
        if cwd is None:
            return _UNRESOLVED.format(f"cd {arg} with no known base directory")
        path = cwd / path
    return Path(os.path.normpath(path))


def _git_remote_url(git_args: list[str], remote: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *git_args, "remote", "get-url", remote],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT,
        )
    except Exception:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _git_push_urls(git_args: list[str], remote: str) -> list[str] | None:
    """Every URL a push to ``remote`` goes to. ``get-url`` alone prints the
    fetch URL, but a push goes to each ``pushurl``, which can name another repo."""
    try:
        result = subprocess.run(
            ["git", *git_args, "remote", "get-url", "--push", "--all", remote],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return [u.strip() for u in result.stdout.splitlines() if u.strip()] or None


def _gh_default_repo(where: Path) -> str | None:
    """Repo gh targets from a checkout: ``gh repo set-default``, else the
    remote named upstream, github, then origin (gh's own order)."""
    names = ["upstream", "github", "origin"]
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(where),
                "config",
                "--get-regexp",
                r"^remote\..*\.gh-resolved$",
            ],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT,
        )
        for line in result.stdout.splitlines() if result.returncode == 0 else []:
            m = re.match(r"^remote\.(.+)\.gh-resolved\s+base$", line.strip())
            if m:
                names.insert(0, m.group(1))
    except Exception:
        pass
    for name in names:
        url = _git_remote_url(["-C", str(where)], name)
        if url:
            return _parse_repo_from_url(url)
    return None


_REMOTE_URL_CONFIG_RE = re.compile(r"remote\.[^=]*\.(?:push)?url=", re.IGNORECASE)
# ``url.<base>.insteadOf`` rewrites every URL that starts with ``<base>``.
_INSTEADOF_CONFIG_RE = re.compile(r"url\..*\.(?:push)?insteadof=", re.IGNORECASE)


def _repo_option(args: list[str]) -> str | None:
    """The value of git push's ``--repo`` option, if given."""
    for i, arg in enumerate(args):
        if arg == "--repo" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--repo="):
            return arg[len("--repo=") :]
    return None


_PUSH_OPTS_WITH_VALUE = {
    "--receive-pack",
    "--exec",
    "--push-option",
    "--repo",
    "--recurse-submodules",  # a required value: ``--recurse-submodules check``
    "-o",
}


def _push_opt_takes_value(token: str) -> bool:
    """Whether the next word is this push option's value. Git accepts any
    unambiguous prefix of a long option (``--recurse check``)."""
    opt, eq, _ = token.partition("=")
    if eq:
        return False
    if opt in _PUSH_OPTS_WITH_VALUE:
        return True
    return (
        len(opt) >= 4
        and opt.startswith("--")
        and any(full.startswith(opt) for full in _PUSH_OPTS_WITH_VALUE)
    )


_REFS_KEY = "force_push_protected_refs"
# Resolving a push destination runs git; only do it when protected refs are set.
_REFS_ENABLED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "scope_gate_refs_enabled", default=False
)


# ``git push`` accepts any unambiguous prefix of a long option.
_PUSH_ALL_OPTS = ("--all", "--branches", "--mirror")


def _has_long_opt(flags: set[str] | list[str], names: tuple[str, ...]) -> bool:
    for flag in flags:
        opt = flag.partition("=")[0]
        if len(opt) >= 3 and opt.startswith("--"):
            if any(full.startswith(opt) for full in names):
                return True
    return False


def _push_switches(args: list[str]) -> set[str]:
    """The options among ``git push`` arguments; an option's value is not one."""
    flags: set[str] = set()
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            flags.add(a)
            skip = _push_opt_takes_value(a)
    return flags


def _pushes_every_branch(flags: set[str]) -> bool:
    return _has_long_opt(flags, _PUSH_ALL_OPTS)


def _git_dir_unknown(git_dir: str) -> bool:
    """A ``GIT_DIR`` that is not a path: shell text, or an earlier call's taint."""
    return git_dir.startswith("<unresolved") or any(c in git_dir for c in "$`")


def _config_taint(env: dict[str, str]) -> str | None:
    """The taint pin of the ``GIT_CONFIG`` family, if an earlier call named it,
    or an unresolved marker when ``GIT_CONFIG_*`` in this call's environment
    holds a ``url.*.insteadOf`` rewrite. A literal ``GIT_CONFIG`` value is not a
    git setting."""
    taint = env.get("GIT_CONFIG", "")
    if taint.startswith("<unresolved"):
        return taint
    # Assignments are stored unexpanded: a count, key or parameter list that
    # still needs shell expansion may name an insteadOf, so fail closed.
    expands = any(
        re.fullmatch(r"GIT_CONFIG_(COUNT|KEY_\d+|PARAMETERS)", k) and set("$`") & set(v)
        for k, v in env.items()
    )
    if expands or any(
        _INSTEADOF_CONFIG_RE.match(a) for a in _env_config_args(env)[1::2]
    ):
        return _UNRESOLVED.format("GIT_CONFIG_* sets a url insteadOf rewrite")
    return None


def _git_dir_env(env: dict[str, str]) -> str | None:
    """The ``GIT_CONFIG`` taint, else ``GIT_DIR``. An earlier call's ``insteadOf``
    rewrite redirects remotes like a moved git dir, and it applies to whichever
    git dir a later ``--git-dir`` or ``GIT_DIR=`` picks, so the taint wins."""
    return _config_taint(env) or env.get("GIT_DIR") or None


def _unknown_git_dir(git_dir: str) -> str:
    if git_dir.startswith("<unresolved"):
        return git_dir
    return _UNRESOLVED.format(f"GIT_DIR={git_dir}")


def _push_ref_actions(
    args: list[str],
    where: Cwd,
    git_dir: str | None,
    remote: str | None,
    positionals: list[str],
    config_args: list[str],
) -> list[tuple[str, str | None]]:
    """One ``force_push_protected_refs`` action per branch a force push
    rewrites: the destination of each forced refspec, or the current branch.
    ``remote`` is None when the command names none; ``config_args`` are the
    ``git -c`` settings in front of ``push``."""
    flags = _push_switches(args)
    global_force = any(_FORCE_FLAG_RE.match(a) for a in flags)
    refspecs = positionals[1:]  # the first positional is the remote
    mirror = _has_long_opt(flags, ("--mirror",))
    forced = global_force or mirror or any(r.startswith("+") for r in refspecs)
    # Where HEAD, a missing refspec or push.default is read from.
    git_args: list[str] | None
    # Independent of ``where``: an unknown directory must not mask a taint.
    git_dir_tainted = bool(git_dir) and _git_dir_unknown(git_dir or "")
    unresolved = where if isinstance(where, str) else _UNRESOLVED.format("directory")
    if isinstance(where, str):
        git_args = None
    elif git_dir:
        if git_dir_tainted:
            git_args, unresolved = None, _unknown_git_dir(git_dir)
        else:
            gd = Path(git_dir).expanduser()
            if not gd.is_absolute() and where is not None:
                gd = where / gd
            git_args = ["--git-dir", str(gd), *config_args]
    elif where is None:
        git_args = None
    else:
        git_args = ["-C", str(where), *config_args]
    # A bare name (``feat``) is mapped through ``remote.<name>.push``, which can
    # also force it; an explicit ``src:dst`` ignores that setting.
    bare = [r for r in refspecs if ":" not in r]
    config_forces = bool(
        git_args and (not refspecs or bare) and _config_forces_push(git_args, remote)
    )
    if not (forced or config_forces):
        # When a tainted ``GIT_DIR`` hides the checkout's config, a push
        # without explicit ``src:dst`` refspecs could still be forced by
        # ``remote.<name>.mirror`` or ``remote.<name>.push``. Other unresolved
        # causes (a prefix such as ``then``/``echo``) stay allowed as before.
        if (
            git_dir_tainted
            and (not refspecs or bare)
            and not (not refspecs and flags & {"--tags"})
        ):
            # Name the way out: an explicit ``src:dst`` refspec is never
            # rewritten by ``remote.<name>.mirror``/``push``, so it passes in
            # the same tainted session. Without it the deny reads as a force
            # push of an unknown branch and every retry is denied again.
            return [
                (
                    _REFS_KEY,
                    _UNRESOLVED.format(
                        "GIT_DIR unknown, so git config may force this push; "
                        "use an explicit refspec: git push <remote> HEAD:<branch>"
                    ),
                )
            ]
        return []
    if _pushes_every_branch(flags):
        return [(_REFS_KEY, _UNRESOLVED.format("push --all/--branches/--mirror"))]
    if not refspecs:
        if flags & {"--tags"}:
            return []  # tags only: no branch is rewritten
        return [
            (_REFS_KEY, d)
            for d in _default_push_destinations(git_args, remote, unresolved)
        ]
    out: list[tuple[str, str | None]] = []
    for spec in refspecs:
        forced = (
            global_force or spec.startswith("+") or (config_forces and spec in bare)
        )
        if not forced:
            continue
        spec = spec.lstrip("+")
        src, colon, dst = spec.partition(":")
        if not colon:
            if git_args is not None and _git_config(
                git_args,
                f"remote.{remote or _default_push_remote(git_args, _current_branch(git_args))}.push",
                all_values=True,
            ):
                out.append((_REFS_KEY, _UNRESOLVED.format("remote push refspec")))
                continue
            dst = src
            # ``push.default=upstream``: a bare branch name goes to the branch
            # it tracks. Judge both, as git's rule depends on the ``+`` prefix.
            out += [
                (_REFS_KEY, name)
                for name in _upstream_destinations(git_args, _branch_name(src))
            ]
        if any(c in dst for c in _GLOB_CHARS) or not dst:
            out.append((_REFS_KEY, _UNRESOLVED.format(f"refspec {spec!r}")))
        elif dst.startswith("refs/tags/"):
            continue  # a tag, not a branch (``tags/x`` may still be a branch)
        elif dst in ("HEAD", "@"):
            # An explicit HEAD is the current branch under its own name,
            # whatever push.default says.
            branch = _current_branch(git_args) if git_args is not None else None
            out.append(
                (
                    _REFS_KEY,
                    branch or _UNRESOLVED.format("HEAD (detached HEAD or not a repo)"),
                )
            )
        else:
            out += [(_REFS_KEY, name) for name in _destination_names(dst)]
    return out


def _git_action(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> list[tuple[str, str | None]] | None:
    """One action per repo a force push reaches (a remote can have several
    push URLs), plus one ``force_push_protected_refs`` action per branch it
    rewrites; None if the command is not a force push."""
    acts = _git_repo_action(words, cwd, env)
    refs = _git_ref_action(words, cwd, env)
    if acts is None:
        if not refs:
            return None
        # Forced by git config (``remote.<name>.push=+...``, ``.mirror``).
        acts = _git_repo_action(words, cwd, env, assume_forced=True)
        if acts is None:
            return None
    return acts + refs


def _git_ref_action(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> list[tuple[str, str | None]]:
    if not _REFS_ENABLED.get():
        return []
    try:
        return _resolve_ref_actions(words, cwd, env)
    except _GitUnknown as e:
        # Fail closed for explicit force or unexpanded command config, which
        # may itself force the push. Other unreadable settings retain the
        # repo-gate verdict when the command has no force marker.
        if _args_force(words) or isinstance(e, _GitConfigExpansion):
            return [(_REFS_KEY, _UNRESOLVED.format(str(e)))]
        return []


def _args_force(words: list[str]) -> bool:
    """Whether the arguments after ``push`` force it (``-f``, ``--mirror``, ``+``).
    An option's value is not one (``--push-option --mirror`` is data)."""
    if "push" not in words:
        return False
    args = words[words.index("push") + 1 :]
    switches = _push_switches(args)
    if any(_FORCE_FLAG_RE.match(a) for a in switches) or _has_long_opt(
        switches, ("--mirror",)
    ):
        return True
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = _push_opt_takes_value(a)
        elif a.startswith("+"):
            return True
    return False


def _resolve_ref_actions(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> list[tuple[str, str | None]]:
    where, git_dir, args, config_args = _push_context(words, cwd, env)
    if args is None:
        return []
    env_args = _env_config_args(env)
    if any("$" in arg or "`" in arg for arg in env_args):
        raise _GitConfigExpansion("git config argument needs shell expansion")
    config_args = [*env_args, *config_args]
    positionals: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = _push_opt_takes_value(a)
        else:
            positionals.append(a)
    # None: git picks the remote (pushRemote, remote.pushDefault, ...).
    remote = _extract_git_push_remote("git push " + shlex.join(args)) or _repo_option(
        args
    )
    return _push_ref_actions(args, where, git_dir, remote, positionals, config_args)


def _env_config_args(env: dict[str, str]) -> list[str]:
    """``GIT_CONFIG_COUNT``/``GIT_CONFIG_PARAMETERS`` settings as ``-c`` args."""
    out: list[str] = []
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    for n in range(count):
        key = env.get(f"GIT_CONFIG_KEY_{n}")
        if key:
            out += ["-c", f"{key}={env.get(f'GIT_CONFIG_VALUE_{n}', '')}"]
    try:
        params = shlex.split(env.get("GIT_CONFIG_PARAMETERS", ""))
    except ValueError:
        params = []
    for param in params:
        out += ["-c", param]
    return out


def _push_context(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> tuple[Cwd, str | None, list[str] | None, list[str]]:
    """(directory, GIT_DIR, push arguments, ``-c`` settings) of a ``git push``
    command; the arguments are None for any other command."""
    where, git_dir = cwd, _git_dir_env(env)
    config_args: list[str] = []
    i = 1
    while i < len(words) and words[i].startswith("-"):
        opt, _, value = words[i].partition("=")
        if opt == "-C" and i + 1 < len(words):
            where = _chdir(where, words[i + 1])
            i += 2
            continue
        if opt == "--git-dir":
            if not value and i + 1 < len(words):
                value, i = words[i + 1], i + 1
            git_dir = _config_taint(env) or value
        elif opt in _GIT_OPTS_WITH_VALUE and not value:
            if opt == "-c" and i + 1 < len(words):
                if "$" in words[i + 1] or "`" in words[i + 1]:
                    raise _GitConfigExpansion(
                        "git config argument needs shell expansion"
                    )
                config_args += [opt, words[i + 1]]
            elif opt == "--config-env" and i + 1 < len(words):
                config_args += _config_env_arg(words[i + 1], env)
            i += 1
        elif opt == "--config-env" and value:
            config_args += _config_env_arg(value, env)
        i += 1
    if i >= len(words) or words[i] != "push":
        return where, git_dir, None, config_args
    return where, git_dir, words[i + 1 :], config_args


def _config_env_arg(spec: str, env: dict[str, str]) -> list[str]:
    """``--config-env name=VAR`` as ``-c name=value``. The gate's own git runs
    in gptme's environment, not the command's, so replaying the option there
    reads the wrong VAR or fails. A VAR set by neither, or set to a value the
    shell still has to expand, is unresolved."""
    if "$" in spec or "`" in spec:
        raise _GitConfigExpansion("--config-env specification needs shell expansion")
    name, eq, var = spec.partition("=")
    value = env.get(var, os.environ.get(var)) if eq and var else None
    if not name or value is None:
        raise _GitUnknown(f"--config-env {spec}")
    if var in env and ("$" in value or "`" in value):
        # The walk stores assignments unexpanded (``PD=$MODE``); the shell
        # expands them before git sees the value, so it is not known here.
        raise _GitConfigExpansion(f"--config-env {spec} (value needs shell expansion)")
    return ["-c", f"{name}={value}"]


def _git_repo_action(
    words: list[str], cwd: Cwd, env: dict[str, str], assume_forced: bool = False
) -> list[tuple[str, str | None]] | None:
    """One action per repo a force push reaches (a remote can have several
    push URLs); None if the command is not a force push."""
    where, git_dir = cwd, _git_dir_env(env)
    url_override = False
    i = 1
    while i < len(words) and words[i].startswith("-"):
        opt, _, value = words[i].partition("=")
        if (
            opt == "-c"
            and i + 1 < len(words)
            and _REMOTE_URL_CONFIG_RE.match(words[i + 1])
        ):
            url_override = True
        # ``-c name=value`` and ``--config-env name=VAR`` set the same key.
        setting = value or (words[i + 1] if i + 1 < len(words) else "")
        if opt in ("-c", "--config-env") and _INSTEADOF_CONFIG_RE.match(setting):
            env = {**env, "GIT_CONFIG": _UNRESOLVED.format("-c url insteadOf rewrite")}
        if opt == "-C" and i + 1 < len(words):
            where = _chdir(where, words[i + 1])
            i += 2
            continue
        if opt == "--git-dir":
            if not value and i + 1 < len(words):
                value, i = words[i + 1], i + 1
            git_dir = value
        elif opt in _GIT_OPTS_WITH_VALUE and not value:
            i += 1
        i += 1
    if i >= len(words) or words[i] != "push":
        return None
    args = words[i + 1 :]
    positionals = [a for a in args if not a.startswith("-")]
    remote = (
        _extract_git_push_remote("git push " + shlex.join(args))
        or _repo_option(args)  # ``--repo`` is the destination when no positional is
        or "origin"
    )
    forced = any(_FORCE_FLAG_RE.match(a) for a in args) or any(
        p.startswith("+") for p in positionals[1:]
    )
    # ``--mirror`` overwrites every remote ref without ``-f``; with protected
    # refs configured it is judged like a force push.
    forced = forced or assume_forced
    forced = forced or (
        _REFS_ENABLED.get() and _has_long_opt(_push_switches(args), ("--mirror",))
    )
    if not forced:
        return None
    key = "force_push_repos"
    # An ``insteadOf`` in the inherited ``GIT_CONFIG_*`` env rewrites every push
    # URL, an explicit one and one read from any ``--git-dir`` included.
    if taint := _config_taint(env):
        return [(key, taint)]
    if (repo := _parse_repo_from_url(remote)) and ("/" in remote or ":" in remote):
        return [(key, repo)]
    if url_override:  # ``-c remote.X.url=...`` changes where the remote points
        return [(key, _UNRESOLVED.format("git -c remote.*.url push"))]
    if isinstance(where, str):
        return [(key, where)]
    if git_dir:
        if _git_dir_unknown(git_dir):
            return [(key, _unknown_git_dir(git_dir))]
        gd = Path(git_dir).expanduser()
        if not gd.is_absolute() and where is not None:
            gd = where / gd
        urls = _git_push_urls(["--git-dir", str(gd)], remote)
    elif where is None:
        return [(key, None)]
    else:
        urls = _git_push_urls(["-C", str(where)], remote)
    if not urls:
        return [(key, None)]
    return [(key, _parse_repo_from_url(url)) for url in urls]


# ``gh api`` reaches the same REST/GraphQL operations as ``gh pr merge``,
# ``gh repo delete`` and ``gh release delete``; without these the allowlists
# were bypassed by spelling the call as an API request (shell or gh tool).
_GH_API_VALUE_FLAGS = {
    "-X": "method",
    "--method": "method",
    "-f": "field",
    "--raw-field": "field",
    "-F": "field",
    "--field": "field",
    "--input": "input",
    "-H": None,
    "--header": None,
    "-q": None,
    "--jq": None,
    "-t": None,
    "--template": None,
    "--hostname": None,
    "-p": None,
    "--preview": None,
    "--cache": None,
}
_GH_API_REST = [
    # (method, path regex after optional leading "/" or api.github.com, scope)
    ("PUT", r"repos/([^/]+/[^/]+)/pulls/[^/]+/merge/?", "merge_repos"),
    ("POST", r"repos/([^/]+/[^/]+)/merges/?", "merge_repos"),
    ("DELETE", r"repos/([^/]+/[^/]+)/?", "repo_delete"),
    ("DELETE", r"repos/([^/]+/[^/]+)/releases/[^/]+/?", "release_delete"),
]
_NONLITERAL_QUERY_RE = re.compile(r"\$\(|`|^\s*\$\{?\w+\}?\s*$")
_GH_API_GRAPHQL_MERGE = re.compile(
    r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest|mergeBranch)\b"
)


def _read_api_file(ref: str, cwd: Cwd) -> str | None:
    """Text of a file ``gh api`` reads a body or field from; None if unknown."""
    if not ref or ref == "-" or any(c in ref for c in "$`"):
        return None
    try:
        path = Path(ref).expanduser()
    except RuntimeError:
        return None
    if not path.is_absolute():
        if not isinstance(cwd, Path):
            return None
        path = cwd / path
    try:
        # A FIFO, ``/dev/stdin`` or a tty would block the read: not a file.
        if not path.is_file():
            return None
        with path.open(encoding="utf-8", errors="replace") as f:
            return f.read(1 << 20)
    except OSError:
        return None


# One sample endpoint per ``_GH_API_REST`` row, for an endpoint that is only a
# variable (``gh api -X PUT "$EP"``).
_WHOLE_VARIABLE_ENDPOINTS = [
    "repos/x/x/pulls/1/" + "mer" + "ge",
    "repos/x/x/" + "mer" + "ges",
    "repos/x/x",
    "repos/x/x/releases/1",
]
_EXPANSION_RE = re.compile(r"\$\{[^}]*\}|\$\([^)]*\)|\$\w+|`[^`]*`")


def _endpoint_expansions(path: str) -> list[str]:
    """Plausible texts a ``gh api`` endpoint with shell variables can expand to:
    each variable becomes one segment, an ``owner/repo`` pair or ``repos/o/r``."""
    parts = _EXPANSION_RE.split(path)
    n = len(parts) - 1
    if n and not any(parts):  # the whole endpoint is a variable
        return _WHOLE_VARIABLE_ENDPOINTS
    if n == 0 or n > 4:
        return [path] if n == 0 else [path.replace("$", "x") + "/x"]
    out: list[str] = []
    fills = ["x", "x/x", "repos/x/x", "x/x/pulls/1", "repos/x/x/pulls/1"]
    for combo in itertools.product(fills, repeat=n):
        text = parts[0]
        for fill, tail in zip(combo, parts[1:], strict=True):
            text += fill + tail
        out.append(text)
    return out


def _gh_api_action(
    args: list[str], cwd: Cwd, env: dict[str, str]
) -> tuple[str, str | None] | None:
    """(scope_key, repo) for a ``gh api`` call that merges or deletes."""
    method, endpoint, fields, inputs = None, None, [], []
    i = 0
    while i < len(args):
        word = args[i]
        opt, eq, value = word.partition("=")
        kind = _GH_API_VALUE_FLAGS.get(opt, "?") if opt.startswith("-") else "?"
        if kind == "?" and word[:2] in ("-X", "-f", "-F") and len(word) > 2:
            opt, eq, value, kind = (
                word[:2],
                "=",
                word[2:],
                _GH_API_VALUE_FLAGS[word[:2]],
            )
        if kind != "?":
            if not eq:
                value = args[i + 1] if i + 1 < len(args) else ""
                i += 1
            if kind == "method":
                method = value.upper()
            elif kind == "field":
                fields.append(value)
            elif kind == "input":
                inputs.append(value)
        elif not word.startswith("-") and endpoint is None:
            endpoint = word
        i += 1
    if endpoint is None:
        return None
    path = re.sub(r"^(?:https?://api\.github\.com)?/*", "", endpoint).split("?")[0]
    if path == "graphql":
        # ``-F query=@file`` and ``--input file`` carry the query in a file;
        # read it. One the gate cannot read (stdin, an unknown directory)
        # could hold a merge, so it is unresolved.
        refs = [f.split("=", 1)[1][1:] for f in fields if "=@" in f] + inputs
        for ref in refs:
            text = _read_api_file(ref, cwd)
            if text is None:
                return "merge_repos", _UNRESOLVED.format(f"gh api graphql from {ref}")
            fields.append(text)
        if any(_GH_API_GRAPHQL_MERGE.search(f) for f in fields):
            # A node ID names no repo the gate can check.
            return "merge_repos", _UNRESOLVED.format("gh api graphql mergePullRequest")
        # A query the shell builds (``-f query="$Q"``, ``-f query="$(cat <<EOF
        # ...)"``) is text the gate has not seen; a literal one with GraphQL
        # variables (``query($o: String!)``) is not a substitution.
        for f in fields:
            name, _, value = f.partition("=")
            if name == "query" and _NONLITERAL_QUERY_RE.search(value):
                return "merge_repos", _UNRESOLVED.format(
                    "gh api graphql query built by the shell"
                )
        return None
    method = method or ("POST" if fields or inputs else "GET")
    # A method held in a variable (``-X "$M"``) can be any write.
    method_unknown = "$" in method or "`" in method
    if "$" in path or "`" in path:
        # The shell fills the variable in before gh runs. If any expansion of
        # it could be a merge or delete endpoint, the repo is unknown.
        for want, pattern, scope_key in _GH_API_REST:
            if (method == want or method_unknown) and any(
                re.fullmatch(pattern, c) for c in _endpoint_expansions(path)
            ):
                return scope_key, _UNRESOLVED.format(f"{endpoint} (shell expansion)")
        return None
    for want, pattern, scope_key in _GH_API_REST:
        m = re.fullmatch(pattern, path)
        if not (method == want or method_unknown) or not m:
            continue
        repo = m.group(1)
        if "{" in repo or "$" in repo:
            # gh fills {owner}/{repo} from GH_REPO or the checkout it runs in.
            if "$" in repo:
                return scope_key, _UNRESOLVED.format(endpoint)
            if env.get("GH_REPO"):
                return scope_key, env["GH_REPO"]
            if git_dir := _git_dir_env(env):  # gh reads the checkout through git
                return scope_key, _unknown_git_dir(git_dir)
            if isinstance(cwd, str):
                return scope_key, cwd
            return scope_key, _gh_default_repo(cwd) if cwd is not None else None
        return scope_key, repo
    return None


def _gh_action(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> tuple[str, str | None] | None:
    if len(words) > 1 and words[1] == "api":
        return _gh_api_action(words[2:], cwd, env)
    flag_repo, global_repo, flags, i = None, None, [], 1
    positionals: list[str] = []
    while i < len(words):
        word = words[i]
        opt, eq, value = word.partition("=")
        if opt in ("-R", "--repo"):
            if not eq and i + 1 < len(words):
                value, i = words[i + 1], i + 1
            flag_repo = value
            global_repo = value if not positionals else global_repo
        elif word.startswith("-R") and len(word) > 2:
            flag_repo = word[2:]
            global_repo = word[2:] if not positionals else global_repo
        elif re.match(r"-[A-Za-z]{2,}", word):
            group_repo, take_next = _short_group_repo(word)
            if take_next and i + 1 < len(words):
                if take_next == "repo":
                    group_repo = words[i + 1]
                i += 1
            if group_repo:
                flag_repo = group_repo
        elif opt in _GH_FLAGS_WITH_VALUE:
            i += 0 if eq else 1  # its value is not a PR selector
        elif word.startswith("-") and len(word) > 2 and word[1] in _GH_SHORT_VALUE:
            pass  # ``-b"$MSG"``: the rest of the word is the flag's value
        elif not word.startswith("-"):
            positionals.append(word)
        else:
            flags.append(word)
        i += 1
    if positionals[:1] and positionals[0] in _GH_EXTENSION_WORDS:
        if positionals[1:2] == ["exec"]:
            positionals = positionals[2:]  # ``gh ext exec stack merge 7``
    scope_key = _GH_SCOPES.get(tuple(positionals[:2]))  # type: ignore[arg-type]
    if scope_key is None:
        return None
    selector = positionals[2] if len(positionals) > 2 else ""
    if positionals[0] == "stack":
        # No ``--repo``, only a number: an argument after the subcommand must
        # not vouch, and an expansion cannot retarget it. A ``-R`` before it
        # is gh's global flag and does name the target.
        flag_repo, selector = global_repo, ""
    else:
        # The shell fills these in before gh runs, so the text names no repo
        # (a PR URL held in a variable, passed as "$U"). Any argument does: an
        # unquoted ``$ARGS`` or ``$(...)`` after the selector, or in a flag word
        # (``--squash=$OPTS``, ``--$O``), can word-split into ``-R other/repo``.
        # Values of the flags above are skipped.
        for value in (*positionals[2:], *flags, flag_repo or ""):
            if "$" in value or "`" in value:
                return scope_key, _UNRESOLVED.format(f"{value} (shell expansion)")
    # A PR URL or gptme's ``OWNER/REPO#N`` shorthand names the repo itself.
    # gptme's gh tool lets it win over ``--repo``; the gh CLI does not parse the
    # shorthand at all (it is a branch name there). The executor is not known
    # here, so when the two name different repos the target is unresolved.
    named = None
    if scope_key == "merge_repos" and (
        (m := _PULL_URL_RE.match(selector))
        or (m := re.fullmatch(r"(" + _REPO_PATTERN + r")#\d+", selector))
    ):
        named = m.group(1)
    if named:
        if flag_repo and flag_repo.lower() != named.lower():
            return scope_key, _UNRESOLVED.format(f"{selector} with --repo {flag_repo}")
        return scope_key, named
    if flag_repo:
        return scope_key, flag_repo
    if scope_key == "repo_delete" and re.fullmatch(_REPO_PATTERN, selector):
        return scope_key, selector
    if env.get("GH_REPO"):
        return scope_key, env["GH_REPO"]
    # ``gh`` finds the checkout's remotes through git, which GIT_DIR redirects.
    if git_dir := _git_dir_env(env):
        return scope_key, _unknown_git_dir(git_dir)
    if isinstance(cwd, str):
        return scope_key, cwd
    return scope_key, _gh_default_repo(cwd) if cwd is not None else None


def _sensitive_actions(
    command: str,
    cwd: Cwd,
    depth: int = 0,
    api_seen: Counter[str] | None = None,
    exported: dict[str, str] | None = None,
    opaque: list[str] | None = None,
    seen: Counter[tuple[str, ...]] | None = None,
    tainted: Collection[str] = (),
) -> list[tuple[str, str | None]] | None:
    """(scope_key, repo) for each sensitive git/gh command, each judged in the
    directory it runs in. None if the text cannot be tokenized.

    The modelled subset is simple commands joined by ``; && || | &``,
    ``( ... )`` subshells, redirections, ``VAR=x`` prefixes, the wrappers in
    ``_WRAPPERS`` (``env`` only without options), ``cd``/``pushd``/``popd``,
    ``export`` and ``bash -c``/``eval`` text. Anything else fails closed
    instead of being approximated:

    - a command behind an unknown prefix (``sudo``, ``timeout 60``, ``env -i``,
      ``ssh host``) is judged with no known directory and no environment, so
      only an explicit ``--repo``, PR URL or remote URL resolves;
    - a shell keyword (``if``, ``for``, ``{``, ...) is appended to ``opaque``;
      the caller then treats every action in the command as unresolved.

    ``tainted`` names the ``INHERITED_ENV`` variables an earlier call of the
    session mentioned: their value is unknown, so they start as unresolved.
    """
    tokens = _tokenize(command)
    if tokens is None:
        return None
    actions: list[tuple[str, str | None]] = []
    # What the persistent shell holds is unknown, and whether a later assignment
    # in this call reaches it depends on subshells, pipeline stages and
    # background jobs. So a tainted variable stays unresolved for the whole call.
    pin = {n: _UNRESOLVED.format(TAINT_MARKER.format(n)) for n in tainted}
    if exported is None:  # outermost command: start from the inherited environment
        exported = {k: os.environ[k] for k in INHERITED_ENV if os.environ.get(k)}
    else:  # ``bash -c``/``eval``: start from the caller's exports
        exported = dict(exported)
    stack: list[tuple[Cwd, dict[str, str]]] = []  # subshell scopes
    dirs: list[Cwd] = []  # pushd stack
    words: list[str] = []

    def walk(
        text: str, where: Cwd, env: dict[str, str]
    ) -> list[tuple[str, str | None]]:
        """The actions of a nested command (``$(...)``, ``bash -c``, ``eval``)."""
        return (
            _sensitive_actions(
                text, where, depth + 1, api_seen, env, opaque, seen, tainted
            )
            or []
        )

    def run(words: list[str]) -> None:
        nonlocal cwd
        env = dict(exported)
        where = cwd
        for word in words:
            if "$(" not in word:
                continue
            # ``"$(...)"`` in a word (an unquoted one parses as a subshell):
            # walk what it runs, here, before this command's own cd.
            inner_cmds = _substitutions(word) if depth < 3 else None
            if inner_cmds is None:
                if opaque is not None:
                    opaque.append(f"unbalanced or deeply nested '$(' in {word[:40]!r}")
                continue
            for inner in inner_cmds:
                actions.extend(walk(inner, cwd, dict(exported)))
        while words and (words[0] in _WRAPPERS or _ASSIGN_RE.match(words[0])):
            # ``env -i``/``-u``/``-C`` change the environment or directory;
            # leave them as an unknown prefix below.
            if words[0] == "env" and len(words) > 1 and words[1].startswith("-"):
                break
            if m := _ASSIGN_RE.match(words[0]):
                env[m.group(1)] = m.group(2)
            words = words[1:]
        env.update(pin)
        if not words:
            return
        if "/" in words[0] and words[0].rsplit("/", 1)[-1] in _RUN_THROUGH:
            words = [words[0].rsplit("/", 1)[-1], *words[1:]]  # /bin/bash, /usr/bin/gh
        if words[0] in _KEYWORDS and opaque is not None:
            opaque.append(f"shell keyword {words[0]!r}")
        if words[0] not in _WALKED:
            # An unknown prefix (sudo, timeout 60, xargs -n1, env -i, ssh
            # host, ...) may still run a git/gh/shell command after it, but
            # it can change the user, environment, directory or host first.
            # Judge that command with neither known: only an explicit repo
            # resolves.
            for i, word in enumerate(words[1:], 1):
                if word in _RUN_THROUGH:
                    kind = _prefix_kind(words[:i])
                    if kind is None:
                        where = _UNRESOLVED.format(f"behind {shlex.join(words[:i])}")
                        # xargs, ``env -u`` and ``sudo -E`` pass the environment
                        # on, so a ``GIT_CONFIG*`` rewrite still reaches git.
                        env = {
                            k: v for k, v in env.items() if k.startswith("GIT_CONFIG")
                        }
                    elif kind == "user":
                        env = {}  # sudo resets the environment, not the directory
                    words = words[i:]
                    break
        if words[0].rsplit("/", 1)[-1] == "gh-stack":  # after re-anchoring
            words = ["gh", "stack", *words[1:]]
        name, args = words[0], [w for w in words[1:] if w not in ("--", "-L", "-P")]
        if name == "cd":
            cwd = _chdir(cwd, args[0] if args else None)
        elif name == "pushd":
            if args:
                dirs.append(cwd)
                cwd = _chdir(cwd, args[0])
            elif dirs:  # bare pushd swaps the top two directories
                cwd, dirs[-1] = dirs[-1], cwd
        elif name == "popd":
            cwd = dirs.pop() if dirs else _UNRESOLVED.format("popd")
        elif name == "export":
            for arg in args:
                if m := _ASSIGN_RE.match(arg):
                    exported[m.group(1)] = m.group(2)
        elif (
            name in ("bash", "sh", "zsh")
            and any(_SHELL_C_FLAG_RE.fullmatch(a) for a in args)
            and depth < 3
        ):
            # ``-c``, ``-lc``, ``-ec``: any short-flag cluster holding ``c``.
            idx = next(i for i, a in enumerate(args) if _SHELL_C_FLAG_RE.fullmatch(a))
            if idx + 1 < len(args):
                # ``GH_REPO=x bash -c ...`` hands the child ``env``, not just
                # what was exported.
                if _runs_decoded_output(args[idx + 1]):
                    actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
                actions.extend(walk(args[idx + 1], where, env))
        elif name == "eval" and depth < 3:
            if _runs_decoded_output(" ".join(args)):
                actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
            actions.extend(walk(" ".join(args), where, env))
        elif name.startswith(("$(", "`")) and _runs_decoded_output(name):
            # ``"$(... | base64 -d)"`` as the command word runs its output.
            actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
        elif name == "git":
            if acts := _git_action(words, where, env):
                actions.extend(acts)
                if seen is not None:
                    seen[tuple(words)] += sum(1 for k, _ in acts if k != _REFS_KEY)
        elif name == "gh":
            if act := _gh_action(words, where, env):
                actions.append(act)
                if seen is not None:
                    seen[tuple(words)] += 1
                if api_seen is not None and len(words) > 1 and words[1] == "api":
                    api_seen[act[0]] += 1

    skip = False
    for i, tok in enumerate(tokens):
        if skip:
            skip = False
        elif tok in _REDIRECTS:
            if words and words[-1].isdigit():
                words.pop()
            skip = True
        elif tok in _SEPARATORS or tok in ("(", ")"):
            if tok == "(" and words == ["$"]:  # ``$(...)`` as the command word
                end = next(
                    (j for j in range(i + 1, len(tokens)) if tokens[j] == ")"), i
                )
                if _DECODER_RE.search(" ".join(tokens[i + 1 : end])):
                    actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
            run(words)
            words = []
            if tok == "(":
                stack.append((cwd, dict(exported)))
            elif tok == ")" and stack:
                # A subshell's cd and export do not reach its parent.
                cwd, saved = stack.pop()
                exported.clear()
                exported.update(saved)
        else:
            words.append(tok)
    run(words)
    return actions


def _first_command_words(text: str) -> tuple[str, ...] | None:
    """Words of the first simple command in ``text``, as the walk reads them.

    A match cut out of a quoted string (``bash -c 'gh ...'``) still carries the
    closing quote and brackets, so those are dropped when it will not parse."""
    candidates = [text]
    # Drop trailing closers one at a time: ``... --subject "x y"'`` must lose
    # the outer ``'`` but keep the ``"`` that closes ``"x y"``.
    trimmed = text
    while trimmed and trimmed[-1] in "'\")} \n":
        trimmed = trimmed[:-1]
        candidates.append(trimmed)
    for candidate in candidates:
        tokens = _tokenize(candidate)
        if tokens is None:
            continue
        words: list[str] = []
        skip = False
        for tok in tokens:
            if skip:
                skip = False
            elif tok in _REDIRECTS:
                if words and words[-1].isdigit():
                    words.pop()
                skip = True
            elif tok in _SEPARATORS or tok in ("(", ")"):
                break
            else:
                words.append(tok)
        return tuple(words)
    return None


_CMD_HEAD_RE = re.compile(r"(?<![\w./-])(?:git|gh)(?=\s)")
_ENV_RETARGET_RE = re.compile(r"(?:^|[\s;&|(\"'])(?:GH_REPO|GIT_DIR)=")


def _selector_urls(cut: str) -> list[str] | None:
    """Repos of the PR URLs in unparsed merge text that gh would read as the
    selector. A URL that is a flag's value (``--body URL``, ``-sb URL``) or sits
    after a possible shell comment is text, not the target. ``None`` when the
    text does not parse and names a URL: it cannot be placed."""
    words = _selector_words(cut)
    if words is None:
        return None if _PULL_URL_RE.search(cut) else []
    found: list[str] = []
    take_next = False
    for word in words:
        if word.startswith("#"):
            break
        if take_next:
            take_next = False
            continue
        bare = word.strip("\"'")
        opt, eq, _ = bare.partition("=")
        if opt in _GH_FLAGS_WITH_VALUE:
            take_next = not eq
        elif re.fullmatch(r"-[A-Za-z]{2,}", bare):
            take_next = _short_group_repo(bare)[1] == "value"
        elif m := _PULL_URL_RE.match(bare):
            found.append(m.group(1))
    return found


def _unparsed_merge_repo(
    segment: str, plain: str, extractor: Callable[[str, Path | None], str | None]
) -> str:
    """The repo of a ``gh pr merge`` the shell walk did not parse (wrapped in
    ``ssh``, ``script -c`` and the like), read from the two command cuts.

    Structural rule, not a pile of cut patches: a PR URL selector names the
    repo; otherwise exactly one explicit ``-R``/``--repo`` that both cuts read
    the same. Anything else (none, two, or the cuts disagree) is unresolved.
    Never the current directory or the workspace remote: the text cannot say
    which directory the wrapped command runs in."""
    results = []
    for cut in dict.fromkeys((segment, plain)):
        # A word starting with ``#`` may be a comment to the remote shell, so
        # a repo flag after it is text, not an argument.
        comment = re.search(r"(?:^|\s)#", cut)
        if comment and re.search(
            r"(?:^|\s)(?:--repo|-R)(?:\s|=|(?=[A-Za-z0-9_]))", cut[comment.end() :]
        ):
            return _UNRESOLVED.format("--repo after a possible shell comment")
        found = extractor(cut, None)
        if found is not None and found.startswith("<unresolved"):
            # A malformed single repo may be debris from a wrapper's closing
            # quote: recover the prefix before it. Two repos, or a flag in
            # unparseable text, are conflicting evidence and stay unresolved.
            reason = found[len("<unresolved: ") :]
            if cut is plain and not reason.startswith(
                ("--repo names", "--repo in unparseable")
            ):
                found = _repo_before_quote_debris(plain, extractor, None) or found
            if found.startswith("<unresolved"):
                return found
        results.append(found)
    cut_urls = [_selector_urls(cut) for cut in dict.fromkeys((segment, plain))]
    if any(found_urls is None for found_urls in cut_urls):
        return _UNRESOLVED.format("pull URL in unparseable merge text")
    urls = {
        u.lower(): u for found_urls in cut_urls for u in found_urls or ()
    }  # lowercased -> as written
    if len(urls) > 1:
        return _UNRESOLVED.format(f"merge names pull URLs {sorted(urls)}")
    if urls:
        ((url_repo, written),) = urls.items()
        flagged = {r.lower() for r in results if r is not None}
        if flagged - {url_repo}:
            return _UNRESOLVED.format(f"pull URL {url_repo} with --repo {flagged}")
        return written
    if results and results[0] is not None and all(r == results[0] for r in results):
        return results[0]
    return _UNRESOLVED.format(f"wrapped merge without one agreed --repo: {results}")


def _segment_and_words(
    text: str, ambient: str = ""
) -> tuple[str, tuple[str, ...] | None]:
    """The command segment at the start of ``text`` and its words: cut at an
    unquoted separator if that parses, else at the first separator. ``ambient``
    is the quote that is open where ``text`` starts (``_quote_walk`` of what
    precedes it)."""
    segment = text[: _quote_walk(text, ambient)[0]]
    words = _first_command_words(segment)
    if words is None:
        segment = _SEGMENT_END_RE.split(text, maxsplit=1)[0]
        words = _first_command_words(segment)
    return segment, words


# Each entry: (pattern_re, scope_key, extractor_fn); a leading expansion (``gh $X stack merge``) may hide a subcommand
_SCOPE_CHECKS: list[tuple[str, str, Any]] = [
    (merge_scan.MERGE_FALLBACK_PATTERN, "merge_repos", _extract_gh_repo),
    (
        r"git\s+(?:\S+\s+)*?push\b"
        # The force flag must be a word of this same command: not a ``-f``
        # inside a branch name (``my-feature``) or in a later command.
        r"(?=(?:(?![;|\n]|&&).)*?(?<=[\s'\"`(])"
        r"(?:--force(?:-[A-Za-z]+)*(?:[=\s;&|)'\"`]|$)|-[A-Za-z]*f[A-Za-z]*(?:[\s;&|)'\"`]|$)))",
        "force_push_repos",
        _extract_git_push_repo,
    ),
    (r"gh\s+repo\s+delete\b", "repo_delete", _extract_gh_repo),
    (r"gh\s+release\s+delete\b", "release_delete", _extract_gh_repo),
]


# --------------------------------------------------------------------------- #
# Config loading                                                               #
# --------------------------------------------------------------------------- #

_DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "violation_action": "warn",
    "scopes": {
        "merge_repos": [],
        "force_push_repos": [],
        "force_push_protected_refs": [],
        "repo_delete": [],
        "release_delete": [],
    },
}


@dataclass(frozen=True)
class ScopeDecision:
    """Scope-check result plus the action read from the same config."""

    violation: str | None
    action: str


def _scope_manifest_path() -> Path | None:
    """Return the scope manifest path to use, or None if scope-checking is disabled."""
    import os

    env = os.environ.get("GPTME_SCOPE_MANIFEST")
    if env:
        return Path(env)
    default = Path.home() / ".config" / "gptme" / "scope.yaml"
    if default.exists():
        return default
    return None


def _load_scope_config() -> dict[str, Any]:
    """Load scope manifest, falling back to conservative defaults on any error."""
    path = _scope_manifest_path()
    if path is None:
        return copy.deepcopy(_DEFAULT_CONFIG)
    try:
        import yaml  # type: ignore[import-untyped]

        text = path.read_text(encoding="utf-8")
        loaded = yaml.safe_load(text) or {}
        cfg = _DEFAULT_CONFIG.copy()
        cfg.update(loaded)
        # Merge nested scopes dict so missing keys use defaults. An empty YAML
        # key (``scopes:`` or ``merge_repos:``) loads as None and means "none
        # allowed"; left as None it raised, and the gate fell back to no check.
        scopes = dict(_DEFAULT_CONFIG["scopes"])
        raw_scopes = loaded.get("scopes") or {}
        if not isinstance(raw_scopes, dict):
            # ``scopes: [a/b]`` names no scope key; keep the requested
            # violation_action with empty allowlists instead of falling back
            # to warn.
            logger.warning(
                "action-receipts scope-gate: %s: scopes must be a mapping, got %s",
                path,
                type(raw_scopes).__name__,
            )
            raw_scopes = {}
        for key, allowed in raw_scopes.items():
            if allowed is None:
                allowed = []
            elif isinstance(allowed, str):
                allowed = [allowed]
            scopes[key] = allowed
        cfg["scopes"] = scopes
        return cfg
    except Exception as exc:
        logger.warning(
            "action-receipts scope-gate: could not load %s — falling back to defaults (%s)",
            path,
            exc,
        )
        return copy.deepcopy(_DEFAULT_CONFIG)


# --------------------------------------------------------------------------- #
# Public API                                                                   #
# --------------------------------------------------------------------------- #


def check_scope(
    tool_name: str,
    target: str,
    workspace: Path | None,
    cwd: Path | None = None,
    session_id: str | None = None,
    remember: bool = False,
    denies: bool = True,
) -> str | None:
    """Check whether a tool action is within authorized scope.

    Returns a violation description if out-of-scope, None if permitted.
    Never raises — all errors are logged and fall back to 'no violation'.
    """
    try:
        cfg = _load_scope_config()
        return _check_scope_inner(
            tool_name, target, workspace, cfg, cwd, session_id, remember, denies
        )
    except Exception as exc:
        logger.warning("action-receipts scope-gate: unexpected error: %s", exc)
        return None


def check_scope_decision(
    tool_name: str,
    target: str,
    workspace: Path | None,
    cwd: Path | None = None,
    session_id: str | None = None,
    remember: bool = False,
    denies: bool = True,
) -> ScopeDecision:
    """Check scope and return the violation action from the same config read.

    ``session_id`` keys whether an earlier call mentioned ``GH_REPO``/``GIT_DIR``
    in the persistent shell, which retargets later calls. Pass ``remember=False``
    for a call that will not run (another hook denied it) and ``denies=False``
    when a block-mode violation cannot be denied (gptme < 0.37), so the call
    still runs and still counts.

    In block mode an unexpected error fails closed and denies the call. The
    walk parses every shell command, so it must not raise on ordinary input
    (e.g. ``cd ~nosuchuser`` resolves to an unresolved directory instead).
    """
    action = "warn"
    try:
        cfg = _load_scope_config()
        action = violation_action(cfg)
        violation = _check_scope_inner(
            tool_name, target, workspace, cfg, cwd, session_id, remember, denies
        )
        return ScopeDecision(violation=violation, action=action)
    except Exception as exc:
        logger.warning("action-receipts scope-gate: unexpected error: %s", exc)
        if action == "block":
            return ScopeDecision(
                violation=f"scope check failed ({exc}); blocked (fail closed)",
                action="block",
            )
        return ScopeDecision(violation=None, action="warn")


def _check_scope_inner(
    tool_name: str,
    target: str,
    workspace: Path | None,
    cfg: dict[str, Any],
    cwd: Path | None = None,
    session_id: str | None = None,
    remember: bool = False,
    denies: bool = True,
) -> str | None:
    """Inner scope check — may raise; callers should wrap in try/except.

    ``cwd`` is the shell's current directory when the call starts (it persists
    across calls); commands without an explicit repo are judged in it, after any
    directory change earlier in the same command. Falls back to ``workspace``.
    """
    # Only inspect shell/bash tool calls, and gptme's native ``gh`` tool, which
    # merges PRs itself (its target is rebuilt as a ``gh ...`` command line).
    if tool_name not in ("shell", "bash", "execute", "gh"):
        return None

    scopes: dict[str, list[str]] = cfg.get("scopes", {})
    base = cwd or workspace

    api_seen: Counter[str] = Counter()
    opaque: list[str] = []
    seen: Counter[tuple[str, ...]] = Counter()
    session = session_id or ""
    # gptme's native ``gh`` tool runs from gptme's own process, not the persistent
    # shell, so an earlier ``export GH_REPO=...`` cannot retarget it: it neither
    # reads nor adds to the shell session's taint.
    shell_call = tool_name != "gh"
    tainted: Collection[str] = (
        {*TAINTED_SESSIONS.get(session, ()), *call_unnamed_writes(target)}
        if shell_call
        else frozenset()
    )
    refs_token = _REFS_ENABLED.set(bool(scopes.get(_REFS_KEY)))
    try:
        walked = _sensitive_actions(
            target,
            base,
            api_seen=api_seen,
            opaque=opaque,
            seen=seen,
            tainted=tainted,
        )
    finally:
        _REFS_ENABLED.reset(refs_token)
    if walked is None:
        opaque.append("unparseable shell text")
    actions = walked or []
    if reason := _hidden_text(target):
        opaque.append(reason)
    # Text the walk did not attribute (unparsable, or e.g. behind sudo,
    # timeout or xargs) still gets the pattern check. Compare per occurrence:
    # each match that is the very command the walk attributed (same words) is
    # covered by it and consumed once; any other match, such as the same words
    # inside an ``awk`` program, is checked on its own command segment against
    # the base directory.
    for pattern, scope_key, extractor in _SCOPE_CHECKS:
        if scope_key == "merge_repos" and (skip := merge_scan.skip(target)) is not None:
            actions.extend(skip)
            continue
        for m in re.finditer(pattern, target, re.IGNORECASE):
            # The pattern's lazy prefix can start at an earlier ``git status``
            # of the same line; the command it names starts at the last
            # ``git``/``gh`` word before its keyword.
            starts = list(_CMD_HEAD_RE.finditer(target, m.start(), m.end()))
            start = starts[-1].start() if starts else m.start()
            _, ambient = _quote_walk(_strip_heredoc_bodies(target[:start]), cut=False)
            segment, words = _segment_and_words(target[start:], ambient)
            if words and words[0] == "gh-stack":
                words = ("gh", "stack", *words[1:])  # as the walk records it
            if words is not None and seen[words] > 0:
                seen[words] -= 1
                continue
            # ``rg "<command>" plugins/`` names the command, it does not
            # run it. Not when something hidden could run the text.
            if not opaque and _is_inert_text(target, start):
                continue
            # The quote walk can misplace the cut (an apostrophe in a comment
            # or heredoc reads as an open quote, so the real ``-R`` is cut
            # off). Cut at the first plain separator too.
            plain = _without_stray_quote(
                _SEGMENT_END_RE.split(target[start:], maxsplit=1)[0]
            )
            if scope_key == "merge_repos":
                lowered = [w.lower() for w in words or ()]
                pairs = set(zip(lowered, lowered[1:]))
                if "gh" in lowered and not pairs & {
                    ("pr", "merge"),
                    ("stack", "merge"),
                }:
                    continue  # the words spell no merge: ``--body`` text, ``grep 'pr merge'``
                # A merge the walk did not parse: never guess, never judge it
                # against the current directory. No argument names a stack's repo.
                if re.search(r"stack\s+merge$", m.group(0), re.IGNORECASE):
                    repo = _UNRESOLVED.format("wrapped stack merge")
                else:
                    repo = _unparsed_merge_repo(segment, plain, extractor)
                actions.append((scope_key, repo))
                continue
            repo = extractor(segment, None)  # an explicit repo or URL
            if plain != segment:
                plain_repo = extractor(plain, None)
                if plain_repo is not None and plain_repo.startswith("<unresolved"):
                    plain_repo = _repo_before_quote_debris(plain, extractor, repo)
                # A plain cut that lost the flag to a quoted separator
                # (``--body "a; b" -R x/y``) reads None: the quote-aware cut wins.
                if plain_repo is not None and plain_repo != repo:
                    repo = _UNRESOLVED.format(f"cuts disagree: {repo} vs {plain_repo}")
            if repo and "GIT_CONFIG" in tainted and scope_key == "force_push_repos":
                repo = _UNRESOLVED.format(TAINT_MARKER.format("GIT_CONFIG"))
            if repo is None:
                # Judging against ``base`` is only right if nothing moved
                # the shell first; after a cd the directory is unknown.
                # ``GH_REPO=``/``GIT_DIR=`` in text the walk did not read
                # retarget the command the same way.
                repo = (
                    _UNRESOLVED.format(segment.strip())
                    # ``GH_REPO`` only retargets ``gh``; a push reads ``GIT_DIR``.
                    if (
                        tainted
                        if scope_key != "force_push_repos"
                        else GIT_RETARGET.intersection(tainted)
                    )
                    or _DIR_CHANGE_RE.search(target)
                    or _ENV_RETARGET_RE.search(target)
                    else extractor(segment, base)
                )
            actions.append((scope_key, repo))
            if scope_key == "force_push_repos" and scopes.get(_REFS_KEY):
                actions.extend(
                    _fallback_ref_actions(words, segment, base, target, tainted)
                )

    if opaque:
        # Fail closed: in text the walk does not model, no directory, env or
        # explicit repo it read can be trusted, so every action is unresolved.
        reason = _UNRESOLVED.format(f"unmodelled shell: {opaque[0]}")
        actions = [(scope_key, reason) for scope_key, _ in actions]
        # Text the gate cannot read at all (a backtick, a heredoc fed to a
        # shell, unparseable text) can spell a merge in ways no word check
        # finds (``mer""ge``): a writing ``gh api`` call there is always one.
        # A keyword (``for``, ``if``) leaves the commands visible to the walk,
        # so there a writing call only counts if it says merge or reads a body
        # the gate cannot see; a thread reply in the loop is not a merge.
        unreadable = any(not r.startswith("shell keyword") for r in opaque)
        if _GH_API_WRITE_HINT_RE.search(target) and (
            unreadable
            or _MERGE_WORD_RE.search(target)
            or _HIDDEN_INPUT_RE.search(target)
        ):
            actions.append(("merge_repos", reason))

    violation = _first_violation(actions, scopes, cfg)
    # A call denied in block mode never reaches the persistent shell, so it must
    # not taint later calls. Only when the caller can deny: gptme < 0.37 logs the
    # violation and runs the call anyway.
    if (
        remember
        and shell_call
        and not (violation and denies and violation_action(cfg) == "block")
        and (names := inherited_env_mentions(target))
    ):
        TAINTED_SESSIONS.setdefault(session, set()).update(names)
    return violation


def _first_violation(
    actions: list[tuple[str, str | None]],
    scopes: dict[str, list[str]],
    cfg: dict[str, Any],
) -> str | None:
    protected: list[str] = scopes.get(_REFS_KEY) or []
    for scope_key, repo in actions:
        if scope_key == _REFS_KEY:
            if not protected:
                continue  # no protected refs configured: judged by repo only
            if repo is None:
                if violation_action(cfg) != "block":
                    continue
                repo = _UNRESOLVED.format("destination branch could not be resolved")
            if repo.startswith("<unresolved") or _is_authorized(repo, protected):
                return (
                    f"action 'force_push' on protected branch '{repo}' "
                    f"(force_push_protected_refs {protected!r})"
                )
            continue
        if repo is None:
            if violation_action(cfg) == "block":
                # Block mode fails closed: a sensitive command whose repo the
                # gate could not resolve (git lookup timed out, no remote) is
                # judged as unresolved, which only a ``*`` entry allows.
                repo = _UNRESOLVED.format("repo could not be resolved")
            else:
                logger.debug(
                    "action-receipts scope-gate: could not extract repo for %s — skipping check",
                    scope_key,
                )
                continue

        allowed: list[str] = scopes.get(scope_key, [])
        if not _is_authorized(repo, allowed):
            hint = taint_hint(scope_key, repo)
            return (
                f"action '{scope_key}' on '{repo}' not in allowlist {allowed!r}{hint}"
            )

    return None


def _fallback_ref_actions(
    words: tuple[str, ...] | None,
    segment: str,
    base: Path | None,
    target: str,
    tainted: Collection[str] = (),
) -> list[tuple[str, str | None]]:
    """Protected-branch actions for a force push the walk did not attribute."""
    if words is None or "git" not in words:
        return [(_REFS_KEY, _UNRESOLVED.format(f"unreadable push: {segment.strip()}"))]
    moved = (
        GIT_RETARGET.intersection(tainted)  # ``GH_REPO`` does not retarget git
        or _DIR_CHANGE_RE.search(target)
        or _ENV_RETARGET_RE.search(target)
    )
    where: Cwd = _UNRESOLVED.format("directory changed before push") if moved else base
    token = _REFS_ENABLED.set(True)
    try:
        return _git_ref_action(list(words[words.index("git") :]), where, {})
    finally:
        _REFS_ENABLED.reset(token)


def _is_authorized(repo: str, allowed: list[str]) -> bool:
    return any(fnmatch.fnmatch(repo, pattern) for pattern in allowed)


def violation_action(cfg: dict[str, Any] | None = None) -> str:
    """Return the configured violation action ('warn' or 'block').

    'warn'  — log a warning; tool execution proceeds (default).
    'block' — deny the call at TOOL_EXECUTE_PRE so the tool does not run
              (gptme 0.37+; older gptme only logs it).
    """
    if cfg is None:
        cfg = _load_scope_config()
    return str(cfg.get("violation_action") or "warn").strip().lower()

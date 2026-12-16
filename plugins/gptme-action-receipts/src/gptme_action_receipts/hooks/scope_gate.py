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

import copy
import fnmatch
import itertools
import logging
import os
import re
import shlex
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Timeout for subprocess repo-extraction calls (ms → s).
_EXTRACT_TIMEOUT = 2.0


# --------------------------------------------------------------------------- #
# Sensitive-action patterns                                                    #
# --------------------------------------------------------------------------- #

_REPO_PATTERN = r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+"


def _extract_gh_repo(command: str, workspace: Path | None) -> str | None:
    """Extract owner/repo from a gh command.

    Resolution order:
    1. ``--repo OWNER/REPO`` / ``--repo=OWNER/REPO`` flag (explicit)
    2. First positional ``OWNER/REPO`` argument (e.g. ``gh repo delete OWNER/REPO``)
    3. Workspace git remote origin fallback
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
    if workspace:
        try:
            result = subprocess.run(
                ["git", "-C", str(workspace), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=_EXTRACT_TIMEOUT,
            )
            if result.returncode == 0:
                return _parse_repo_from_url(result.stdout.strip())
        except Exception:
            pass
    return None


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
    options_with_values = {
        "--receive-pack",
        "--exec",
        "--push-option",
        "--repo",
        "-o",
    }
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            continue
        if token.startswith("-"):
            opt = token.split("=", 1)[0]
            if opt in options_with_values and "=" not in token:
                skip_next = True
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

_UNRESOLVED = "<unresolved: {}>"
_SEPARATORS = {";", "&&", "||", "|", "&", "|&", ";;", ";&"}
_REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>"}
_OPERATORS = _SEPARATORS | _REDIRECTS | {"(", ")"}
_OPERATORS_LONGEST = sorted(_OPERATORS, key=len, reverse=True)
_WRAPPERS = {"command", "builtin", "exec", "nohup", "time", "env"}
_RUN_THROUGH = {"git", "gh", "bash", "sh", "zsh"}  # found behind unknown prefixes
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
_INERT_GIT_SUBCOMMANDS = {"grep", "log", "show", "diff", "blame", "shortlog"}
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
_PULL_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/(" + _REPO_PATTERN + r")/pull/\d+"
)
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
    ("repo", "delete"): "repo_delete",
    ("release", "delete"): "release_delete",
}

Cwd = Path | str | None  # a directory, an _UNRESOLVED marker, or unknown


_CONTINUATION_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _split_operators(tok: str) -> list[str]:
    """shlex fuses adjacent operator characters (``);``, ``)&&``) into one
    token; split it into the operators the walk knows, longest first."""
    if not tok or any(c not in "();<>|&" for c in tok) or tok in _OPERATORS:
        return [tok]
    out: list[str] = []
    while tok:
        op = next((o for o in _OPERATORS_LONGEST if tok.startswith(o)), tok[0])
        out.append(op)
        tok = tok[len(op) :]
    return out


_NL = "\x00NL\x00"  # an unquoted newline between simple commands


def _strip_heredoc_bodies(command: str) -> str:
    """Drop the body (and terminator line) of each heredoc: it is data to its
    command, not shell, so a ``cd /`` in it must not move the walk. (A heredoc
    fed to a shell is reported by ``_hidden_text``.)"""
    heredocs: list[tuple[str, bool]] = []  # (delimiter, tab-stripped) awaiting a body
    kept: list[str] = []
    for line in command.split("\n"):
        if heredocs:
            delim, strip = heredocs[0]
            if (line.lstrip("\t") if strip else line) == delim:
                heredocs.pop(0)
            continue
        heredocs.extend(
            (m.group(3), bool(m.group(1))) for m in _HEREDOC_RE.finditer(line)
        )
        kept.append(line)
    return "\n".join(kept)


def _mark_newlines(command: str) -> str:
    """Replace each newline outside quotes with a sentinel word, so a quoted
    string (``--body "line one\\nline two"``) can span lines while a newline
    between commands still separates them."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if quote:
            if c == quote:
                quote = ""
            elif c == "\\" and quote == '"' and i + 1 < len(command):
                out.append(c)
                i += 1
                c = command[i]
        elif c in "'\"":
            quote = c
        elif c == "\\" and i + 1 < len(command):
            out.append(c)
            i += 1
            c = command[i]
        elif c == "\n":
            c = f" {_NL} "
        out.append(c)
        i += 1
    return "".join(out)


def _tokenize(command: str) -> list[str] | None:
    """Split shell text into words and operators; None if it does not parse."""
    # bash joins a backslash-newline into one line (``git push origin main \``
    # then ``--force``); per-line shlex raised on it and lost the flag.
    command = _mark_newlines(
        _strip_heredoc_bodies(_CONTINUATION_RE.sub(r"\1", command))
    )
    tokens: list[str] = []
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        # shlex ends a line at any ``#``, even mid-word (``echo a#b``),
        # where bash keeps a literal. Dropping the rest of the line would
        # hide a later ``cd``/``--repo``/push from the walk, so read ``#``
        # as an ordinary character: a real trailing comment only adds
        # words, it never hides a command.
        lex.commenters = ""
        in_comment = False
        for tok in lex:
            if tok == _NL:
                in_comment = False
                tokens.append(";")
            elif in_comment:
                continue
            # A word that starts with ``#`` begins a comment (``git push
            # --force # note``): bash drops the rest of the line, and the
            # comment's words must not be read as push arguments. A quoted
            # ``"# x"`` is cut the same way; the pattern fallback still
            # checks anything the walk then misses.
            elif tok.startswith("#"):
                in_comment = True
            else:
                tokens.extend(_split_operators(tok))
    except ValueError:  # unbalanced quotes
        return None
    tokens.append(";")
    return tokens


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


def _repo_option(args: list[str]) -> str | None:
    """The value of git push's ``--repo`` option, if given."""
    for i, arg in enumerate(args):
        if arg == "--repo" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--repo="):
            return arg[len("--repo=") :]
    return None


def _git_action(
    words: list[str], cwd: Cwd, env: dict[str, str]
) -> list[tuple[str, str | None]] | None:
    """One action per repo a force push reaches (a remote can have several
    push URLs); None if the command is not a force push."""
    where, git_dir = cwd, env.get("GIT_DIR")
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
    if not forced:
        return None
    key = "force_push_repos"
    if (repo := _parse_repo_from_url(remote)) and ("/" in remote or ":" in remote):
        return [(key, repo)]
    if url_override:  # ``-c remote.X.url=...`` changes where the remote points
        return [(key, _UNRESOLVED.format("git -c remote.*.url push"))]
    if isinstance(where, str):
        return [(key, where)]
    if git_dir:
        if any(c in git_dir for c in "$`"):
            return [(key, _UNRESOLVED.format(f"GIT_DIR={git_dir}"))]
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
    flag_repo, positionals, i = None, [], 1
    while i < len(words):
        word = words[i]
        opt, eq, value = word.partition("=")
        if opt in ("-R", "--repo"):
            if not eq and i + 1 < len(words):
                value, i = words[i + 1], i + 1
            flag_repo = value
        elif word.startswith("-R") and len(word) > 2:
            flag_repo = word[2:]
        elif opt in _GH_FLAGS_WITH_VALUE:
            i += 0 if eq else 1  # its value is not a PR selector
        elif not word.startswith("-"):
            positionals.append(word)
        i += 1
    scope_key = _GH_SCOPES.get(tuple(positionals[:2]))  # type: ignore[arg-type]
    if scope_key is None:
        return None
    selector = positionals[2] if len(positionals) > 2 else ""
    # The shell fills these in before gh runs, so the text names no repo
    # (a PR URL held in a variable, passed as "$U").
    for value in (selector, flag_repo or ""):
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
    if isinstance(cwd, str):
        return scope_key, cwd
    return scope_key, _gh_default_repo(cwd) if cwd is not None else None


# Variables the shell inherits from gptme's own environment that retarget
# ``gh``/``git`` without appearing in the command text.
_INHERITED_ENV = ("GH_REPO", "GIT_DIR")


def _sensitive_actions(
    command: str,
    cwd: Cwd,
    depth: int = 0,
    api_seen: Counter[str] | None = None,
    exported: dict[str, str] | None = None,
    opaque: list[str] | None = None,
    seen: Counter[tuple[str, ...]] | None = None,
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
    """
    tokens = _tokenize(command)
    if tokens is None:
        return None
    actions: list[tuple[str, str | None]] = []
    if exported is None:  # outermost command: start from the inherited environment
        exported = {k: os.environ[k] for k in _INHERITED_ENV if os.environ.get(k)}
    else:  # ``bash -c``/``eval``: start from the caller's exports
        exported = dict(exported)
    stack: list[tuple[Cwd, dict[str, str]]] = []  # subshell scopes
    dirs: list[Cwd] = []  # pushd stack
    words: list[str] = []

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
                actions.extend(
                    _sensitive_actions(
                        inner, cwd, depth + 1, api_seen, dict(exported), opaque, seen
                    )
                    or []
                )
        while words and (words[0] in _WRAPPERS or _ASSIGN_RE.match(words[0])):
            # ``env -i``/``-u``/``-C`` change the environment or directory;
            # leave them as an unknown prefix below.
            if words[0] == "env" and len(words) > 1 and words[1].startswith("-"):
                break
            if m := _ASSIGN_RE.match(words[0]):
                env[m.group(1)] = m.group(2)
            words = words[1:]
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
                        env = {}
                    elif kind == "user":
                        env = {}  # sudo resets the environment, not the directory
                    words = words[i:]
                    break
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
                actions.extend(
                    _sensitive_actions(
                        args[idx + 1], where, depth + 1, api_seen, env, opaque, seen
                    )
                    or []
                )
        elif name == "eval" and depth < 3:
            if _runs_decoded_output(" ".join(args)):
                actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
            actions.extend(
                _sensitive_actions(
                    " ".join(args), where, depth + 1, api_seen, env, opaque, seen
                )
                or []
            )
        elif name.startswith(("$(", "`")) and _runs_decoded_output(name):
            # ``"$(... | base64 -d)"`` as the command word runs its output.
            actions.append(("merge_repos", _UNRESOLVED.format(_DECODED)))
        elif name == "git":
            if acts := _git_action(words, where, env):
                actions.extend(acts)
                if seen is not None:
                    seen[tuple(words)] += len(acts)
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
# End of one shell command: the fallback reads each pattern match up to here.
_DIR_CHANGE_RE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd|popd)\b|\s-C\s")
_SEGMENT_END_RE = re.compile(r"&&|\|\||[;|\n]|(?<![<>])&(?!>)")


def _quote_walk(text: str, ambient: str = "", cut: bool = True) -> tuple[int, str]:
    """Scan ``text`` for quotes: ``(index, open quote)``.

    With ``cut`` the scan stops at the first separator that is not inside
    quotes, so ``--body "a; b"`` and ``--subject "R&D"`` stay in one command. It
    also stops at the ``ambient`` quote character, the quote that wraps the
    text (``bash -c '...'``): its closing quote ends the wrapped command, and
    is not the opening of a new quoted string."""
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            if cut and ch == ambient:
                return i, ""
            quote = ch
        elif ch == "\\":
            i += 2
            continue
        elif cut and _SEGMENT_END_RE.match(text, i):
            return i, ""
        i += 1
    return len(text), quote


def _without_stray_quote(text: str) -> str:
    """``text`` up to the quote that never closes, if there is one: the closing
    quote of a wrapper (``ssh host "gh ... -R x/y"``) reads as an opener when the
    scan starts inside the wrapper."""
    quote, opened, i = "", 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote, opened = ch, i
        elif ch == "\\":
            i += 2
            continue
        i += 1
    return text[:opened] if quote else text


def _repo_before_quote_debris(
    plain: str, extractor: Callable[[str, Path | None], str | None], repo: str | None
) -> str:
    """Recover a command prefix before wrapper quote debris, preserving
    unresolved results rather than preferring an earlier allowlisted repo."""
    # The longest parseable prefix retains the complete command before the
    # wrapper's closing quote. An unresolved result there is evidence too:
    # never discard conflicting flags in favour of an earlier allowed prefix.
    for m in reversed(list(re.finditer(r"[\"']", plain))):
        prefix = plain[: m.start()]
        try:
            shlex.split(prefix)
        except ValueError:
            continue
        candidate = extractor(prefix, None)
        if candidate is not None:
            return candidate
    return extractor(plain, None) or ""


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
    urls = {
        m.group(1).lower()
        for cut in (segment, plain)
        for word in cut.split()
        if (m := _PULL_URL_RE.match(word.strip("\"'")))
    }
    if len(urls) > 1:
        return _UNRESOLVED.format(f"merge names pull URLs {sorted(urls)}")
    if urls:
        (url_repo,) = urls
        flagged = {r.lower() for r in results if r is not None}
        if flagged - {url_repo}:
            return _UNRESOLVED.format(f"pull URL {url_repo} with --repo {flagged}")
        return next(
            m.group(1)
            for cut in (segment, plain)
            for word in cut.split()
            if (m := _PULL_URL_RE.match(word.strip("\"'")))
        )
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


# Each entry: (pattern_re, scope_key, extractor_fn)
_SCOPE_CHECKS: list[tuple[str, str, Any]] = [
    (r"gh\s+(?:\S+\s+)*?pr\s+merge\b", "merge_repos", _extract_gh_repo),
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
) -> str | None:
    """Check whether a tool action is within authorized scope.

    Returns a violation description if out-of-scope, None if permitted.
    Never raises — all errors are logged and fall back to 'no violation'.
    """
    try:
        cfg = _load_scope_config()
        return _check_scope_inner(tool_name, target, workspace, cfg, cwd)
    except Exception as exc:
        logger.warning("action-receipts scope-gate: unexpected error: %s", exc)
        return None


def check_scope_decision(
    tool_name: str,
    target: str,
    workspace: Path | None,
    cwd: Path | None = None,
) -> ScopeDecision:
    """Check scope and return the violation action from the same config read.

    In block mode an unexpected error fails closed and denies the call. The
    walk parses every shell command, so it must not raise on ordinary input
    (e.g. ``cd ~nosuchuser`` resolves to an unresolved directory instead).
    """
    action = "warn"
    try:
        cfg = _load_scope_config()
        action = violation_action(cfg)
        violation = _check_scope_inner(tool_name, target, workspace, cfg, cwd)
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
    walked = _sensitive_actions(
        target, base, api_seen=api_seen, opaque=opaque, seen=seen
    )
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
        for m in re.finditer(pattern, target, re.IGNORECASE):
            # The pattern's lazy prefix can start at an earlier ``git status``
            # of the same line; the command it names starts at the last
            # ``git``/``gh`` word before its keyword.
            starts = list(_CMD_HEAD_RE.finditer(target, m.start(), m.end()))
            start = starts[-1].start() if starts else m.start()
            _, ambient = _quote_walk(_strip_heredoc_bodies(target[:start]), cut=False)
            segment, words = _segment_and_words(target[start:], ambient)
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
                # A merge the walk did not parse: never guess, never judge it
                # against the current directory.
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
            if repo is None:
                # Judging against ``base`` is only right if nothing moved
                # the shell first; after a cd the directory is unknown.
                # ``GH_REPO=``/``GIT_DIR=`` in text the walk did not read
                # retarget the command the same way.
                repo = (
                    _UNRESOLVED.format(segment.strip())
                    if _DIR_CHANGE_RE.search(target) or _ENV_RETARGET_RE.search(target)
                    else extractor(segment, base)
                )
            actions.append((scope_key, repo))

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

    for scope_key, repo in actions:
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
            return f"action '{scope_key}' on '{repo}' not in allowlist {allowed!r}"

    return None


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

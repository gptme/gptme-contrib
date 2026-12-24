#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny git commands that lose other sessions' work.

When several agent sessions share one checkout, a few common git commands can
silently stash, revert, unstage or sweep up *other* sessions' uncommitted
changes. Lessons and docs say not to run them; this hook makes the rule hold.

Three scopes:

* **Shared checkouts** (opt-in per repo with ``git config safety.sharedCheckout
  true``; ``scripts/git/setup-shared-checkout.sh`` sets it): deny whole-tree
  operations (stash writes other than ``create``/``apply <sha>``, ``reset
  --hard``, a ``reset`` without paths, ``--autostash``, forced ``clean``,
  ``checkout``/``restore`` of ``.``, forced ``checkout``/``switch``).
* **Any repo**: deny broad staging (``add``/``stage`` with ``-A``/``-u``/``.``,
  ``commit -a``, ``commit .``).
  It sweeps up whatever else is in the tree (another session's edits,
  generated files, stray secrets), and naming the paths costs nothing. Two
  exceptions: a repo with no commits yet (the initial import), and a repo that
  opts out with ``git config safety.allowBroadStaging true``.
* **Any repo with linked worktrees**: deny writes to the stash stack, because
  all worktrees of a repo share one ``refs/stash`` and "stash, check, pop" can
  pop a sibling's entry. ``stash list|show|create`` and ``stash apply <sha>``
  stay allowed.

The command is tokenized like a shell would (quotes, escapes, comments,
redirections and heredoc bodies handled), split at ``;``,
``&&``, ``||``, ``|``, ``&`` and parentheses, and every ``git`` invocation is
parsed (global options, subcommand, arguments), so quoting, option clusters
and separators without spaces don't change the outcome. ``cd``/``pushd`` are
followed; a directory the guard can't determine (``cd "$DIR"``) fails closed
for destructive commands, and so does a command that doesn't tokenize.

It is a guard against common mistakes, not a sandbox: anything that hides git
behind another program (``bash -c``, ``xargs``, aliases) is out of scope.

The matcher (:func:`detect`) is a pure function of the command and the
directory it runs in, so other runtimes (e.g. a gptme tool-confirm plugin) can
reuse it. Adapted from Bob's ``shared-worktree-git-guard.py``
(ErikBjare/bob), without Bob-specific canaries or a fixed workspace root.

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/shared-checkout-git-guard.py"}]}]}}
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

# Stands for a directory the guard cannot determine from the command text
# (``cd "$DIR"``, ``git -C "$(...)"``). Destructive commands there are denied.
UNKNOWN_DIR = Path("<unresolvable>")

# Paths that mean "the whole tree" to add/checkout/restore/reset.
_WHOLE_TREE = {".", "./", ":/", ":", "*"}
_SEPARATOR_CHARS = set(";&|()")
# Leading words that run the rest of the command as a program, and shell
# keywords that can precede a command (`if true; then git ...; fi`).
_WRAPPERS = {
    "command", "builtin", "exec", "time", "nohup", "env", "sudo", "doas",
    "timeout", "nice", "ionice", "stdbuf", "chrt", "taskset",
}  # fmt: skip
_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}


def _git_dir_marker(start: Path) -> Path | None:
    """The ``.git`` entry (dir or worktree file) of the repo containing *start*."""
    for directory in (start, *start.parents):
        dot_git = directory / ".git"
        if dot_git.exists():
            return dot_git
    return None


def _repo_relposix(base: Path | None) -> str | None:
    """Posix path of *base* relative to its repo root (``""`` at the root).

    ``None`` if the repository cannot be determined.
    """
    if base is None or base == UNKNOWN_DIR:
        return None
    marker = _git_dir_marker(base)
    if marker is None:
        return None
    try:
        rel = base.resolve().relative_to(marker.parent.resolve())
    except (ValueError, OSError):
        return None
    return "" if rel == Path(".") else rel.as_posix()


def _pathspec_prefix(
    cwd: Path | None,
    work_tree: Path | None = None,
    git_dir_set: bool = False,
) -> str | None:
    """Git's ``--show-prefix`` (no trailing slash), or ``None`` if unknown.

    Pathspecs are relative to *cwd* (after ``-C``) against the work tree.
    ``--git-dir`` is not a prefix. With ``GIT_DIR`` and no ``GIT_WORK_TREE``,
    Git defaults the work tree to cwd, so the prefix is empty.
    """
    if cwd is None or cwd == UNKNOWN_DIR:
        return None
    if work_tree is not None:
        if work_tree == UNKNOWN_DIR:
            return None
        try:
            rel = cwd.resolve().relative_to(work_tree.resolve())
        except ValueError:
            return ""  # cwd is outside the work tree: Git's prefix is empty
        except OSError:
            return None
        return "" if rel == Path(".") else rel.as_posix()
    if git_dir_set:
        return ""
    return _repo_relposix(cwd)


def _existing(path: Path) -> Path:
    """*path*, or its nearest existing parent (a `cd` target not created yet)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def shares_stash_stack(cwd: Path) -> bool:
    """True when *cwd* is in a repo whose ``refs/stash`` other worktrees share."""
    dot_git = _git_dir_marker(cwd)
    if dot_git is None:
        return False
    try:
        if dot_git.is_file():  # a linked worktree
            return "/worktrees/" in dot_git.read_text(errors="replace")
        linked = dot_git / "worktrees"
        return linked.is_dir() and any(linked.iterdir())
    except OSError:
        return True  # can't tell: fail closed


def is_shared_checkout(cwd: Path) -> bool:
    """True when the repo at *cwd* opted in with ``safety.sharedCheckout``."""
    if _git_dir_marker(cwd) is None:
        return False
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(_existing(cwd)),
                "config",
                "--bool",
                "safety.sharedCheckout",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True  # inside a repo but can't read its config: fail closed
    if result.returncode == 1:  # the key is unset
        return False
    return result.returncode != 0 or result.stdout.strip() == "true"


def broad_staging_guarded(cwd: Path) -> bool:
    """True when broad staging at *cwd* should be denied.

    That is any repo, except one with no commits yet (``git init && git add .``
    is the initial import) or one that set ``safety.allowBroadStaging true``.
    """
    if _git_dir_marker(cwd) is None:
        return False
    where = str(_existing(cwd))
    try:
        opt_out = subprocess.run(
            ["git", "-C", where, "config", "--bool", "safety.allowBroadStaging"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        # Any commit reachable from any ref (HEAD included)? A corrupt or
        # dangling ref makes this fail, which must not read as "no commits".
        commits = subprocess.run(
            ["git", "-C", where, "rev-list", "-n", "1", "--all"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True  # inside a repo but can't ask git: fail closed
    if opt_out.returncode == 0 and opt_out.stdout.strip() == "true":
        return False
    no_commits = commits.returncode == 0 and not commits.stdout.strip()
    return not no_commits


def autostash_enabled(cwd: Path, subcommand: str) -> bool:
    """Whether a plain ``pull``/``rebase``/``merge`` at *cwd* would autostash.

    Reads the effective config (any scope). Errors count as enabled.
    """
    keys = {
        "rebase": ["rebase.autoStash"],
        "merge": ["merge.autoStash"],
        "pull": ["rebase.autoStash", "merge.autoStash"],
    }.get(subcommand, [])
    for key in keys:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(_existing(cwd)),
                    "config",
                    "--type=bool",
                    "--get",
                    key,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return True
        if result.returncode not in (0, 1) or result.stdout.strip() == "true":
            return True
    return False


_HEREDOC_RE = re.compile(r"""(['"]?)([^\s;&|()<>'"]+)\1""")
_OPERATORS = ("&&", "||", ";;", "|&", ";", "&", "|", "(", ")")


def _substitution_end(command: str, start: int) -> int | None:
    """Index just past the command substitution starting at *start*.

    *start* is at a backtick or at the ``$`` of ``$(``. Returns None when it
    is not closed.
    """
    n = len(command)
    if command[start] == "`":
        j = start + 1
        while j < n:
            if command[j] == "\\":
                j += 2
            elif command[j] == "`":
                return j + 1
            else:
                j += 1
        return None
    depth, j = 0, start + 1
    heredocs: list[tuple[str, bool]] = []  # bodies start after this line
    while j < n:
        c = command[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n" and heredocs:
            # Skip each body: a commit message's ")" must not end the
            # substitution early.
            j += 1
            for delimiter, strip_tabs in heredocs:
                while j < n:
                    newline = command.find("\n", j)
                    end = n if newline < 0 else newline
                    line = command[j:end]
                    j = end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
            heredocs.clear()
            continue
        if command.startswith("<<", j) and not command.startswith("<<<", j):
            k = j + 2
            strip_tabs = k < n and command[k] == "-"
            k += strip_tabs
            while k < n and command[k] in " \t":
                k += 1
            m = _HEREDOC_RE.match(command, k)
            if m is None:
                return None
            heredocs.append((m.group(2), strip_tabs))
            j = m.end()
            continue
        if c == "'":
            close = command.find("'", j + 1)
            if close < 0:
                return None
            j = close + 1
            continue
        if c == '"':
            j += 1
            while j < n and command[j] != '"':
                j += 2 if command[j] == "\\" else 1
            if j >= n:
                return None
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _tokens(command: str) -> list[str] | None:
    """Split *command* into words and operators, roughly like a POSIX shell.

    Quotes and backslashes are removed, ``#`` comments dropped, newlines
    become ``;``, redirections (and their targets) are left out of the words,
    and heredoc bodies are skipped, so text inside a commit message or a
    heredoc is never mistaken for a command. A command substitution
    (``$(...)`` or backticks) stays inside its word, which then cannot be
    resolved, and its own command is added as a subshell before the command
    that contains it. Returns None for unbalanced quotes.
    """
    tokens: list[str] = []
    word: list[str] = []
    in_word = False
    drop_next_word = False
    heredocs: list[tuple[str, bool]] = []
    i, n = 0, len(command)
    cmd_start = 0  # where the current command's tokens begin

    def substitute(start: int) -> int | None:
        """Queue the substitution at *start* as a subshell; return its end."""
        nonlocal cmd_start
        end = _substitution_end(command, start)
        if end is None:
            return None
        inner_start = start + 1 if command[start] == "`" else start + 2
        inner = _tokens(command[inner_start : end - 1])
        if inner is None:
            return None
        subshell = ["(", *inner, ")", "&&"]
        tokens[cmd_start:cmd_start] = subshell
        cmd_start += len(subshell)
        return end

    def end_word() -> None:
        nonlocal in_word, drop_next_word
        if in_word:
            if drop_next_word:
                drop_next_word = False
            else:
                tokens.append("".join(word))
        word.clear()
        in_word = False

    while i < n:
        c = command[i]
        if c == "\\" and i + 1 < n:
            if command[i + 1] != "\n":  # \<newline> continues the line
                word.append(command[i + 1])
                in_word = True
            i += 2
        elif c == "'":
            close = command.find("'", i + 1)
            if close < 0:
                return None
            word.append(command[i + 1 : close])
            in_word = True
            i = close + 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and command[j] != '"':
                if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`\n':
                    buf.append(command[j + 1])
                    j += 2
                elif command[j] == "`" or command.startswith("$(", j):
                    end = substitute(j)
                    if end is None:
                        return None
                    buf.append(command[j:end])
                    j = end
                else:
                    buf.append(command[j])
                    j += 1
            if j >= n:
                return None
            word.append("".join(buf))
            in_word = True
            i = j + 1
        elif c == "`" or command.startswith("$(", i):
            end = substitute(i)
            if end is None:
                return None
            word.append(command[i:end])
            in_word = True
            i = end
        elif c == "#" and not in_word:
            newline = command.find("\n", i)
            i = n if newline < 0 else newline
        elif c == "\n":
            end_word()
            tokens.append(";")
            cmd_start = len(tokens)
            i += 1
            for delimiter, strip_tabs in heredocs:  # skip each body in turn
                while i < n:
                    newline = command.find("\n", i)
                    end = n if newline < 0 else newline
                    line = command[i:end]
                    i = end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
            heredocs.clear()
        elif c in " \t":
            end_word()
            i += 1
        elif command.startswith("<<", i) and not command.startswith("<<<", i):
            end_word()
            i += 2
            strip_tabs = i < n and command[i] == "-"
            i += strip_tabs
            while i < n and command[i] in " \t":
                i += 1
            m = _HEREDOC_RE.match(command, i)
            if m is None:
                return None
            heredocs.append((m.group(2), strip_tabs))
            i = m.end()
        elif c in "<>" or command.startswith("&>", i):
            # A redirection: drop a pending fd number and the target word.
            if in_word and "".join(word).isdigit():
                word.clear()
                in_word = False
            end_word()
            i += 1
            while i < n and command[i] in "<>&":
                i += 1
            drop_next_word = True
        elif c in ";&|()":
            end_word()
            op = next(o for o in _OPERATORS if command.startswith(o, i))
            tokens.append(op)
            cmd_start = len(tokens)
            i += len(op)
        else:
            word.append(c)
            in_word = True
            i += 1
    end_word()
    return tokens


def _is_separator(token: str) -> bool:
    return bool(token) and set(token) <= _SEPARATOR_CHARS


def _split_commands(tokens: list[str]) -> list[tuple[str, list[str], str]]:
    """``(kind, argv, separator after it)`` items.

    ``kind`` is ``"cmd"`` for a simple command, or ``"("`` / ``")"`` for the
    bounds of a subshell (or command substitution), whose ``cd`` doesn't leak.
    """
    items: list[tuple[str, list[str], str]] = []
    argv: list[str] = []
    for token in tokens:
        if token in ("(", ")"):
            if argv:
                items.append(("cmd", argv, ""))
                argv = []
            items.append((token, [], ""))
        elif _is_separator(token):
            if argv:
                items.append(("cmd", argv, token))
                argv = []
            # A newline (`;`) after `&&`, `||`, `|` or `&` is only a line
            # break: the operator still joins or backgrounds the command.
            elif items and items[-1][0] == "cmd" and token != ";":
                items[-1] = ("cmd", items[-1][1], token)
        else:
            argv.append(token)
    if argv:
        items.append(("cmd", argv, ""))
    return items


# Words after which a later `cd` may be conditional, repeated or never run.
_COMPOUND_WORDS = frozenset(
    {"if", "then", "elif", "else", "for", "while", "until", "case", "do", "select"}
    | {"{", "!", "function"}
)


def _exits_on_failed_cd(
    items: list[tuple[str, list[str], str]], index: int
) -> str | None:
    """For ``cd X || exit [n]`` at *index*, the separator after the ``exit``.

    None when it isn't that shape, or when the ``cd`` may be skipped or run in
    a subshell, so that later commands could still be in the old directory.
    """
    _, argv, separator = items[index]
    if separator != "||" or argv[0] not in ("cd", "pushd"):
        return None
    if index:
        kind, _, before = items[index - 1]
        # After `)` the operator is not kept, so it may have been `||`.
        if kind == ")" or before in ("||", "|", "|&"):
            return None
    if index + 1 >= len(items):
        return None
    kind, next_argv, after = items[index + 1]
    if kind != "cmd" or next_argv[0] != "exit" or len(next_argv) > 2:
        return None
    # `| …` or `&` puts the `exit` in a subshell, which doesn't stop this shell.
    if after in ("|", "|&", "&"):
        return None
    return after


def _strip_wrappers(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """The command without leading assignments, keywords and wrappers.

    Also returns the ``NAME=value`` assignments passed over (``GIT_DIR=...
    git``, ``env GIT_DIR=... git``). A wrapper's own options and arguments
    (``timeout 10``, ``nice -n 5``, ``env -u NAME``) end where the wrapped
    command starts, so after a wrapper this jumps to the next ``git`` word.
    """
    env: dict[str, str] = {}
    i = 0
    while i < len(argv):
        word = argv[i]
        assignment = _ASSIGNMENT_RE.match(word)
        if assignment:
            env[assignment.group(1)] = assignment.group(2)
            i += 1
        elif word in _KEYWORDS:
            i += 1
        elif word in _WRAPPERS:
            rest = argv[i + 1 :]
            git_at = next(
                (k for k, tok in enumerate(rest) if os.path.basename(tok) == "git"),
                None,
            )
            if git_at is None:
                i += 1
                while i < len(argv) and argv[i].startswith("-"):
                    i += 1
            else:
                for tok in rest[:git_at]:
                    assignment = _ASSIGNMENT_RE.match(tok)
                    if assignment:
                        env[assignment.group(1)] = assignment.group(2)
                i += 1 + git_at
        else:
            break
    return argv[i:], env


def _unresolvable(text: str) -> bool:
    return "$" in text or "`" in text


def _resolve(path: str, base: Path) -> Path:
    if _unresolvable(path) or path == "-":
        return UNKNOWN_DIR
    candidate = Path(os.path.expanduser(path))
    if not candidate.is_absolute():
        if base == UNKNOWN_DIR:
            return UNKNOWN_DIR
        candidate = base / candidate
    try:
        return candidate.resolve()
    except OSError:
        return candidate


def _git_invocation(
    argv: list[str],
    dirs: list[Path],
    env: Mapping[str, str] | None = None,
    seen: set[Path] | None = None,
) -> tuple[list[Path], str | None, list[str], tuple[str, ...], tuple[str, ...]]:
    """Target directories, subcommand, args, ``-c`` settings, pathspec prefixes.

    Each known directory a ``-C`` chain passes through is added to *seen*.
    Pathspecs are relative to cwd after ``-C``, not to ``--git-dir``.
    One prefix per candidate cwd (a fallible ``cd`` keeps several). An
    unknown cwd or work tree contributes the empty prefix (cwd may be the
    work-tree root) and, when known, the repo-relative prefix.
    """
    c_paths: list[str] = []
    configs: list[str] = []
    # GIT_DIR / GIT_WORK_TREE act like --git-dir / --work-tree (which win).
    git_dir = (env or {}).get("GIT_DIR")
    work_tree = (env or {}).get("GIT_WORK_TREE")
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-C", "-c") or arg in (
            "--git-dir",
            "--work-tree",
            "--namespace",
            "--config-env",
            "--super-prefix",
        ):
            value = argv[i + 1] if i + 1 < len(argv) else ""
            if arg == "-C":
                c_paths.append(value)
            elif arg == "-c":
                configs.append(value)
            elif arg == "--git-dir":
                git_dir = value
            elif arg == "--work-tree":
                work_tree = value
            i += 2
            continue
        if arg.startswith("--git-dir="):
            git_dir = arg.split("=", 1)[1]
        elif arg.startswith("--work-tree="):
            work_tree = arg.split("=", 1)[1]
        elif not arg.startswith("-"):
            break
        i += 1
    sub = argv[i] if i < len(argv) else None
    args = argv[i + 1 :]
    targets: list[Path] = []
    prefixes: list[str] = []
    git_dir_set = git_dir is not None
    for base in dirs:
        repo = base
        for c_path in c_paths:  # -C options chain, as in git
            repo = _resolve(c_path, repo)
            if seen is not None and repo != UNKNOWN_DIR:
                seen.add(repo)
        # --git-dir picks the repository (the predicates find a repo from
        # inside its .git too); --work-tree only adds the tree it touches.
        # Pathspecs stay relative to cwd after -C against the work tree.
        resolved_wt = _resolve(work_tree, repo) if work_tree is not None else None
        prefix = _pathspec_prefix(repo, work_tree=resolved_wt, git_dir_set=git_dir_set)
        if prefix is None:
            # Unknown cwd / work tree: the add may run at the work-tree
            # root (empty prefix) or at the known repo-relative cwd.
            prefixes.append("")
            inferred = _repo_relposix(repo)
            if inferred:
                prefixes.append(inferred)
        else:
            prefixes.append(prefix)
        if git_dir is not None:
            targets.append(_resolve(git_dir, repo))
        else:
            targets.append(repo)
        if work_tree is not None:
            targets.append(_resolve(work_tree, repo))
    return targets, sub, args, tuple(configs), tuple(dict.fromkeys(prefixes))


def _split_args(
    args: list[str],
    short_with_value: str = "",
    long_with_value: tuple = (),
    short_attached_value: str = "",
    ordered_short_flags: str = "",
) -> tuple[list[str], list[str], str]:
    """``(long flags, positionals incl. after --, short option letters)``.

    ``short_with_value`` letters take a value (the rest of the cluster or the
    next token); ``short_attached_value`` letters take an optional value only
    in the same cluster (``commit -S<key>``, ``-u<mode>``). Letters in
    ``ordered_short_flags`` also enter the long-flag list in parse order.
    """
    longs: list[str] = []
    positionals: list[str] = []
    shorts = ""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            positionals.extend(args[i + 1 :])
            break
        if arg.startswith("--"):
            longs.append(arg.split("=", 1)[0])
            if arg in long_with_value:
                i += 1  # the value is the next token
        elif arg.startswith("-") and arg != "-":
            for j, letter in enumerate(arg[1:], start=1):
                if letter in short_attached_value:
                    shorts += letter
                    break  # the rest of the cluster (if any) is the value
                if letter in short_with_value:
                    if j == len(arg) - 1:
                        i += 1  # the value is the next token
                    break  # the rest of the cluster is the value
                shorts += letter
                if letter in ordered_short_flags:
                    longs.append(f"-{letter}")
        else:
            positionals.append(arg)
        i += 1
    return longs, positionals, shorts


def _whole_tree(
    paths: list[str],
    base: Path | None = None,
    cwd_prefix: str | None = None,
) -> bool:
    """Whether a pathspec covers the whole tree: `.`, `:/`, ..., or (from
    *base*) a path that resolves to the repository root or above it."""
    if any(path in _WHOLE_TREE for path in paths):
        return True

    # With no positive pathspec, Git starts from the implicit whole tree.
    def excluded(path: str) -> bool:
        if path.startswith((":!", ":^", ":/!", ":/^")):
            return True
        if path.startswith(":("):
            signature, sep, _pattern = path[2:].partition(")")
            return bool(sep) and "exclude" in signature.split(",")
        return False

    if paths and all(excluded(path) for path in paths):
        return True
    if cwd_prefix is None:
        cwd_prefix = _repo_relposix(base)
    for path in paths:
        pattern = path
        magic: set[str] = set()
        top = False
        if path.startswith(":("):
            signature, sep, pattern = path[2:].partition(")")
            if not sep:
                continue
            magic = set(signature.split(","))
            # Exclusions narrow the selection; literal '*' is a filename.
            # Attribute predicates and unknown magic may also narrow it.
            if magic - {"top", "glob", "icase", "literal"}:
                continue
            top = "top" in magic
        elif path.startswith(":/"):
            pattern = path[2:]
            top = True
        # Git prefix_path + normalize_path_copy: collapse '.' / '..' and
        # resolve against the cwd prefix. `:(top)` / `:/` skip the prefix.
        if not top and cwd_prefix:
            pattern = posixpath.join(cwd_prefix, pattern) if pattern else cwd_prefix
        pattern = posixpath.normpath(pattern)
        # normpath('') and normpath('./') both become '.'. Empty still means
        # the whole tree (`:/`, `:(top)`, `:/./`).
        if pattern == ".":
            pattern = ""
        if cwd_prefix is not None and (pattern == ".." or pattern.startswith("../")):
            return True
        # Ordinary wildcards cross '/', but '**/*' still requires a slash.
        # Only glob magic makes its leading '**/' match zero directories.
        if "glob" in magic:
            # Repeated recursive components still allow zero directories.
            components = pattern.split("/")
            broad_pattern = pattern == "**" or (
                len(components) > 1
                and all(part == "**" for part in components[:-1])
                and components[-1] in {"*", "**"}
            )
        else:
            broad_pattern = pattern in {"*", "**"}
        if pattern == "" or ("literal" not in magic and broad_pattern):
            return True
    dot_git = (
        _git_dir_marker(base) if base is not None and base != UNKNOWN_DIR else None
    )
    if dot_git is None or base is None:
        return False
    root = dot_git.parent
    for path in paths:
        if _unresolvable(path) or path.startswith(":"):
            continue
        resolved = _resolve(path, base)
        if resolved != UNKNOWN_DIR and (resolved == root or resolved in root.parents):
            return True
    return False


# Rules that apply in every repo (see broad_staging_guarded), not only in
# shared checkouts.
_BROAD_STAGING_ADD = "git add -A / -u / . (broad staging)"
_BROAD_STAGING_COMMIT = "git commit -a (broad staging)"
_BROAD_STAGING_COMMIT_PATHS = "git commit . (broad staging)"
_BROAD_STAGING = {
    _BROAD_STAGING_ADD,
    _BROAD_STAGING_COMMIT,
    _BROAD_STAGING_COMMIT_PATHS,
}


_AUTOSTASH_CONFIG_RE = re.compile(
    r"^(?:rebase|merge)\.autostash(?:=(?:true|yes|on|1))?$", re.IGNORECASE
)


def _classify(
    sub: str | None,
    args: list[str],
    configs: tuple[str, ...] = (),
    base: Path | None = None,
    cwd_prefix: str | None = None,
) -> tuple[str | None, bool]:
    """``(shared-checkout rule it breaks, whether it writes the stash stack)``."""
    if sub == "stash":
        op = args[0] if args else "push"
        if op in ("list", "show", "create"):
            return None, False
        if op == "apply":
            _l, refs, _s = _split_args(args[1:])
            # A specific object is fine; no ref, stash@{n} or n is an index
            # into the stack a sibling worktree can shift.
            if refs and not refs[0].startswith("stash@") and not refs[0].isdigit():
                return None, False
        return "git stash", True
    if sub == "reset":
        longs, positionals, shorts = _split_args(args)
        if "--hard" in longs:
            return "git reset --hard", False
        if "--soft" in longs or "--patch" in longs or "p" in shorts:
            return None, False
        if "--" in args:
            # Before `--`: at most a commit. After it: the paths (maybe none,
            # as in `reset HEAD --`, which resets the whole index).
            paths = args[args.index("--") + 1 :]
        else:
            paths = positionals[1:]
        if _whole_tree(paths, base, cwd_prefix):
            return "git reset -- . (whole index)", False
        if paths:
            return None, False
        # No paths: rewrites the whole index (and moves the branch with a
        # commit). One bare argument may be a commit or a path; only git
        # knows, so it is treated as a commit. Paths use `reset -- <path>`.
        return "git reset (whole index)", False
    if sub == "clean":
        longs, _p, shorts = _split_args(args, "e", ("--exclude",))
        forced = "--force" in longs or "f" in shorts
        dry = "--dry-run" in longs or "n" in shorts
        return ("git clean -f" if forced and not dry else None), False
    if sub == "checkout":
        longs, positionals, shorts = _split_args(
            args, "bB", ("--orphan", "--conflict", "--pathspec-from-file")
        )
        if "--force" in longs or "f" in shorts:
            return "git checkout/switch -f", False
        explicit = "--" in args
        paths = positionals if explicit else positionals
        if _whole_tree(paths, base, cwd_prefix):
            return "git checkout .", False
        return None, False
    if sub == "switch":
        longs, _p, shorts = _split_args(args, "cC", ("--orphan", "--conflict"))
        if {"--force", "--discard-changes"} & set(longs) or "f" in shorts:
            return "git checkout/switch -f", False
        return None, False
    if sub == "restore":
        _l, positionals, _s = _split_args(
            args, "s", ("--source", "--pathspec-from-file")
        )
        return (
            "git restore ." if _whole_tree(positionals, base, cwd_prefix) else None
        ), False
    if sub in ("add", "stage"):  # `git stage` is a built-in synonym for add
        longs, paths, shorts = _split_args(
            args, "", ("--chmod", "--pathspec-from-file")
        )
        if "--dry-run" in longs or "n" in shorts:
            return None, False
        if (("--all" in longs or "A" in shorts) and not paths) or _whole_tree(
            paths, base, cwd_prefix
        ):
            return _BROAD_STAGING_ADD, False
        if ("--update" in longs or "u" in shorts) and not paths:
            return _BROAD_STAGING_ADD, False
        return None, False
    if sub == "commit":
        longs, paths, shorts = _split_args(
            args,
            "mFcCt",
            (
                "--message",
                "--file",
                "--author",
                "--date",
                "--reuse-message",
                "--reedit-message",
                "--fixup",
                "--squash",
                "--template",
                "--cleanup",
                "--trailer",
                "--pathspec-from-file",
            ),
            short_attached_value="Su",
            ordered_short_flags="z",
        )
        # `commit -n` is --no-verify. Status formats imply a dry run, but
        # their negations reset the format; honor the last format option.
        dry_run = False
        status_format = False
        null_terminated = False
        for flag in longs:
            # Git accepts abbreviated negations. Never retain a preview
            # exemption when an unrecognized --no-* may have disabled it.
            if flag.startswith("--no-"):
                negatives = {
                    "--no-dry-run",
                    "--no-short",
                    "--no-porcelain",
                    "--no-long",
                    "--no-null",
                }
                matches = [option for option in negatives if option.startswith(flag)]
                # An ambiguous abbreviation may negate a preview option; a
                # --no-* matching none of them (--no-verify) cannot.
                if len(matches) == 1:
                    flag = matches[0]
                elif len(matches) > 1:
                    dry_run = status_format = null_terminated = False
            if flag in {"--dry-run", "--no-dry-run"}:
                dry_run = flag == "--dry-run"
            elif flag in {"--short", "--porcelain", "--long"}:
                status_format = True
            elif flag in {"--no-short", "--no-porcelain", "--no-long"}:
                status_format = False
            elif flag in {"-z", "--null", "--no-null"}:
                null_terminated = flag != "--no-null"
        if dry_run or status_format or null_terminated:
            return None, False
        if "--all" in longs or "a" in shorts:
            return _BROAD_STAGING_COMMIT, False
        # `commit <pathspec>` commits the working-tree state of every tracked
        # file it matches, so `.` sweeps the tree just like `-a`.
        if _whole_tree(paths, base, cwd_prefix):
            return _BROAD_STAGING_COMMIT_PATHS, False
        return None, False
    if sub in ("pull", "rebase", "merge"):
        longs, _p, _s = _split_args(args)
        autostash = "--autostash" in longs or any(
            _AUTOSTASH_CONFIG_RE.match(c) for c in configs
        )
        if autostash and "--no-autostash" not in longs:
            return "git pull/rebase/merge --autostash", False
        return None, False
    return None, False


def _shared_reason(rule: str, target: Path) -> str:
    return (
        f"Blocked `{rule}` in a shared checkout ({target}): other sessions' "
        "uncommitted work lives in this tree, and this command can stash, "
        "revert, unstage or sweep it up. Commit your own explicit paths "
        "(`git add <paths>` / `git-safe-commit <paths>`), unstage paths with "
        "`git reset -- <paths>`, pull with `git pull --ff-only` / "
        "`git-safe-pull`, and do experiments that need reset/clean in a "
        "separate worktree."
    )


def _staging_reason(rule: str, target: Path) -> str:
    return (
        f"Blocked `{rule}` in {target}: it stages everything in the tree, "
        "including other sessions' edits, generated files and anything "
        "secret that isn't ignored. Stage the paths you changed "
        "(`git add <paths>`, `git commit <paths>`)."
    )


def _stack_reason(target: Path) -> str:
    return (
        f"Blocked `git stash` in a repo with linked worktrees ({target}): all "
        "worktrees share one stash stack, so a sibling's stash between your "
        "push and pop makes you pop THEIR entry. For a baseline use `git show "
        "origin/master:PATH` or a separate worktree; to set work aside use "
        "`sha=$(git stash create)` then `git stash apply $sha`, or a temporary "
        "commit."
    )


def _unknown_reason(rule: str) -> str:
    return (
        f"Blocked `{rule}`: it runs in a directory given by a shell variable or "
        "substitution, so the guard cannot tell which repository it targets "
        "or whether the rule applies there (fail closed). Use a literal path (`cd /path/to/repo && ...` "
        "or `git -C /path/to/repo ...`)."
    )


_DESTRUCTIVE_WORDS = re.compile(
    r"\bgit\b.*\b(stash|reset|clean|checkout|switch|restore|add|stage|commit|pull|rebase|merge)\b",
    re.DOTALL,
)


def detect(
    command: str,
    cwd: Path,
    *,
    shared_checkout: Callable[[Path], bool] = is_shared_checkout,
    stash_stack_shared: Callable[[Path], bool] = shares_stash_stack,
    autostash: Callable[[Path, str], bool] = autostash_enabled,
    broad_staging: Callable[[Path], bool] = broad_staging_guarded,
) -> str | None:
    """Return why *command* (run in *cwd*) must be denied, or None.

    The predicates are injectable for tests and other runtimes.
    """
    tokens = _tokens(command)
    if tokens is None:
        # Only where the guard applies: unmarked repos keep their contract.
        guarded = shared_checkout(cwd) or stash_stack_shared(cwd)
        if guarded and _DESTRUCTIVE_WORDS.search(command):
            return (
                "Blocked: the command could not be tokenized (unbalanced "
                "quotes?), so the guard cannot check its git invocations."
            )
        return None
    dirs: list[Path] = [cwd]
    # Directories to fall back to if a `cd X && ...` chain is broken by a
    # later `;`, `||`, `|` or `&` (the rest then runs where the cd failed).
    fallback: list[Path] = []
    scopes: list[tuple[list[Path], list[Path]]] = []
    exported: dict[str, str] = {}  # `export GIT_DIR=...` for later commands
    dir_stack: list[list[Path]] = []  # pushd/popd
    # Every known directory the command passes through: an unresolvable
    # path reached from any of them may be inside it.
    seen: set[Path] = {cwd}
    # Repos created by `git init` earlier in this command (only when the init
    # ran in a single known directory): their initial import may stage broadly.
    fresh: set[Path] = set()
    items = _split_commands(tokens)
    compound = False  # a compound command has started somewhere before
    for index, (kind, argv, separator) in enumerate(items):
        compound = compound or bool(argv and argv[0] in _COMPOUND_WORDS)
        if kind == "(":  # a subshell: its cd's end with it
            scopes.append((list(dirs), list(fallback)))
            continue
        if kind == ")":
            if scopes:
                dirs, fallback = scopes.pop()
            continue
        after_exit: str | None = None  # set for `cd X || exit`
        if argv and not compound:
            after_exit = _exits_on_failed_cd(items, index)
        argv, env = _strip_wrappers(argv)
        if argv and argv[0] == "export":
            for word in argv[1:]:
                assignment = _ASSIGNMENT_RE.match(word)
                if assignment:
                    exported[assignment.group(1)] = assignment.group(2)
            argv = []
        if argv:
            word = argv[0]
            if word == "pushd":
                dir_stack.append(list(dirs))
            if word in ("cd", "pushd"):
                rest = [a for a in argv[1:] if not a.startswith("-") or a == "-"]
                cd_target = rest[0] if rest else "~"
                new = list(dict.fromkeys(_resolve(cd_target, d) for d in dirs))
                seen.update(d for d in new if d != UNKNOWN_DIR)
                if separator == "&&" or after_exit == "&&":
                    fallback = list(dict.fromkeys(fallback + dirs))
                    dirs = new
                elif after_exit is not None:
                    dirs = new  # the failed `cd` leaves the shell
                else:
                    dirs = list(dict.fromkeys(new + dirs))
            elif word == "popd":
                dirs = dir_stack.pop() if dir_stack else dirs + [UNKNOWN_DIR]
            elif os.path.basename(word) == "git":
                targets, sub, args, configs, prefixes = _git_invocation(
                    argv, dirs, {**exported, **env}, seen
                )
                base = next((t for t in targets if t != UNKNOWN_DIR), None)
                if sub == "init" and len(targets) == 1 and base is not None:
                    init_longs, init_dirs, init_shorts = _split_args(
                        args,
                        "b",
                        (
                            "--initial-branch",
                            "--template",
                            "--separate-git-dir",
                            "--object-format",
                            "--ref-format",
                        ),
                    )
                    created = _resolve(init_dirs[0], base) if init_dirs else base
                    # Re-running init in an existing repo is a harmless no-op,
                    # so only a directory without a `.git` yet becomes fresh.
                    # An existing directory inside a guarded repo doesn't
                    # either: the init may never run (`git rev-parse ||
                    # git init`), and then the add goes to the outer repo.
                    if (
                        created != UNKNOWN_DIR
                        and "--help" not in init_longs
                        and "h" not in init_shorts
                        and not os.path.lexists(created / ".git")
                        and not (
                            created.is_dir()
                            and (shared_checkout(created) or broad_staging(created))
                        )
                    ):
                        fresh.add(created)
                # `base` is the first known target (repo or work tree) so
                # the git-dir-marker fallback still finds the root when cwd
                # is outside the repository. Prefixes are per candidate cwd;
                # --git-dir is never a prefix.
                rule: str | None = None
                stack_write = False
                for prefix in prefixes or ("",):
                    candidate, writes = _classify(sub, args, configs, base, prefix)
                    stack_write = stack_write or writes
                    if candidate:
                        rule = candidate
                        break
                if rule in _BROAD_STAGING and targets and set(targets) <= fresh:
                    rule = None
                if (
                    rule is None
                    and sub in ("pull", "rebase", "merge")
                    and "--no-autostash" not in args
                    and UNKNOWN_DIR not in targets
                ):
                    # Autostash can also be on in config (any scope).
                    for target in targets:
                        if shared_checkout(target) and autostash(target, sub):
                            return _shared_reason(
                                f"git {sub} (autostash enabled in config)", target
                            )
                if rule or stack_write:
                    name = rule or "git stash"
                    staging = rule in _BROAD_STAGING
                    if UNKNOWN_DIR in targets:
                        # Fail closed where the guard applies (from any
                        # directory it was reached from); an unmarked repo
                        # keeps its contract (`cd "$X"` idioms work).
                        if any(
                            shared_checkout(d)
                            or stash_stack_shared(d)
                            or (staging and broad_staging(d))
                            for d in sorted(seen)
                        ):
                            return _unknown_reason(name)
                        targets = [t for t in targets if t != UNKNOWN_DIR]
                    if rule:
                        for target in targets:
                            if shared_checkout(target):
                                return _shared_reason(rule, target)
                            if staging and broad_staging(target):
                                return _staging_reason(rule, target)
                    if stack_write:
                        for target in targets:
                            if stash_stack_shared(target):
                                return _stack_reason(target)
        if separator and separator != "&&" and after_exit is None and fallback:
            dirs = list(dict.fromkeys(dirs + fallback))
            fallback = []
    return None


def evaluate_hook(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Evaluate one Claude Code PreToolUse payload."""
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or "git" not in command:
        return None
    try:
        cwd = Path(str(payload.get("cwd") or os.getcwd())).resolve()
    except OSError:
        return None
    reason = detect(command, cwd)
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
        if isinstance(payload, dict):
            result = evaluate_hook(payload)
            if result is not None:
                json.dump(result, sys.stdout)
    except Exception:
        # A broken hook must never make the Bash tool unusable.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny searches that read far more than they need to.

``find / -name x`` reads every directory on the machine to answer a question
that a narrower lookup answers in a second. It usually outlives the tool call,
moves to the background and keeps loading the disk after the agent has moved on.

Denied when the search starts at ``/``, ``/Users``, ``/home`` or a home folder
(also as ``.`` after ``cd ~``, inside ``ssh host '...'`` and ``bash -c '...'``):

* ``find``, ``fd``, ``tree`` and ``rg`` without a depth limit of 3 or less
* ``grep -r`` and ``ls -R``
* ``du``, unless it runs under ``timeout`` with 30 seconds or less: finding out
  what fills a disk is a real need, and it has no index to ask. Over ``ssh`` the
  ``timeout`` has to be in the remote command: a local one leaves it running

Also denied: ``grep -r`` from the top of a large git repository. It reads
virtualenvs, submodules, ``.git`` and ignored logs too. In a repository with
112,000 files ``git grep`` and ``rg`` took under a second where it took 23.

Allowed: the same commands on any folder below that. It guards against a habit,
not a determined bypass, and fails open on anything it cannot parse.

The matcher, :func:`detect`, only looks at the command and at the size of a
repository's index, so other runtimes can reuse it.

Wire it in ``~/.claude/settings.json``::

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
      "command": "python3 /path/to/gptme-contrib/scripts/claude-code-hooks/wide-search-guard.py"}]}]}}
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import sys
from typing import Any

MAX_DEPTH = 3
MAX_DU_SECONDS = 30
BIG_INDEX = 2_000_000  # bytes of .git/index, about 20,000 files
_BROAD = frozenset({"/", "/System/Volumes/Data", "/Users", "/home", "/root"})
_HOME_RE = re.compile(r"/(?:Users|home)/[^/]+")
_REMOTE_HOME = "/home/~"  # stands for the unknown home folder behind ssh

REASON = (
    "Blocked: `{cmd}` walks {root}, which takes minutes and loads the disk. Use a lookup that knows where to look:\n"
    "- file in a repo: `git ls-files '*name*'`, `git grep pattern`\n"
    "- file elsewhere: name the one to three folders it is likely in, e.g. `fd name ~/code ~/Downloads`, "
    f"or list the top levels first (`find ~ -maxdepth 2`; up to {MAX_DEPTH} is allowed)\n"
    "- program or package file: `command -v`, `brew list`, `dpkg -L`, `pip show -f`\n"
    "- anything by name on Linux: `plocate name`, if installed\n"
    f"- disk use: `df -h`, `du` on a named folder, or `timeout {MAX_DU_SECONDS} du ...` (over ssh: `ssh host 'timeout ...'`)\n"
    "- other hard links to a file: nothing indexes them; check likely folders, or do without\n"
    "If none of these fit, first ask whether the answer is needed; then ask the user where to look. "
    "Do not retry the same search in another form."
)

REPO_REASON = (
    "Blocked: `{cmd}` reads everything under {root}, a large repository, with its virtualenvs, submodules, .git and "
    "ignored logs. These take about a second:\n"
    "- tracked files: `git grep -n pattern`, or `git grep -n pattern -- '*.py' docs`\n"
    "- new files too: `rg pattern .` (name the `.`: without a path rg may read stdin)\n"
    "- ignored files such as logs: name the file or folder"
)

# Options that take a separate argument, per program.
_VALUES: dict[str, frozenset[str]] = {
    "grep": frozenset(
        "-e -f -m -A -B -C -d -D --regexp --file --directories --max-count --include --exclude --exclude-dir "
        "--after-context --before-context --context".split()
    ),
    "rg": frozenset(
        "-e -f -g -t -T -m -A -B -C -j -M -d -r -E --regexp --file --glob --iglob --type --type-not "
        "--max-count --after-context --before-context --context --threads --max-columns --max-depth "
        "--replace --encoding --sort --sortr --max-filesize --ignore-file".split()
    ),
    "fd": frozenset(
        "-t -e -E -S -d -c -j -o --type --extension --exclude --size --max-depth --min-depth "
        "--exact-depth --color --threads --owner --max-results --changed-within --changed-before "
        "--ignore-file --search-path --base-directory --format".split()
    ),
    "du": frozenset(
        "-d -t -B -I --max-depth --threshold --block-size --exclude".split()
    ),
    "ls": frozenset("-I -w -T --ignore --width".split()),
    "tree": frozenset("-L -I -P -o --filelimit".split()),
    "ssh": frozenset(
        "-b -c -D -E -e -F -I -i -J -L -l -m -O -o -p -Q -R -S -W -w".split()
    ),
}
_DEPTH = {
    "rg": ("-d", "--max-depth"),
    "fd": ("-d", "--max-depth", "--exact-depth"),
    "tree": ("-L",),
}
_NAMES = {
    "gfind": "find",
    "fdfind": "fd",
    "gdu": "du",
    "gls": "ls",
    "egrep": "grep",
    "fgrep": "grep",
    "ggrep": "grep",
}
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
# Programs that run the rest as a command: options with an argument, positionals before it.
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "sudo": (frozenset({"-u", "-g", "-h", "-p", "--user", "--group"}), 0),
    "env": (frozenset({"-u", "--unset"}), 0),
    "timeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "gtimeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "ionice": (frozenset({"-c", "-n", "--class", "--classdata"}), 0),
    "caffeinate": (frozenset({"-t", "-w"}), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e"}), 0),
    "time": (frozenset({"-f", "-o"}), 0),
    "nohup": (frozenset(), 0),
    "command": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
}
_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "{"})
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_BREAKS = ";&|()"  # what ends a simple command
_REDIRECT_RE = re.compile(r"^\d*(?:<<<|<>|>>?|<)")
_HEREDOC_RE = re.compile(
    r"^(?P<before>.*)(?<!<)<<(?!<)-?\s*\\?(?P<q>['\"]?)(?P<end>[\w.+/-]+)(?P=q)"
    r"(?P<after>.*)\n(?P<body>(?:.*\n)*?)\s*(?P=end)$",
    re.M,
)
_BODY = "<<\x02"  # with its number: where a heredoc body was
_QUOTED = (
    "\x03"  # marks quoted text that would otherwise read as an operator or redirection
)
_INNER_RE = re.compile(
    r"\$\x04(\d+)\x04"
)  # with its number: where a $(...), `...` or <(...) was
_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _close(text: str, i: int, end: str) -> int:
    """Where the ``"..."`` or ``(...)`` that *i* is inside of ends. ValueError if it doesn't."""
    while text[i : i + 1] != end:
        if i >= len(text):
            raise ValueError("not closed")
        if text[i] == "\\":
            i += 2
        elif text[i] == "'" and end == ")":
            i = text.index("'", i + 1) + 1
        elif text[i] == '"':
            i = _close(text, i + 1, '"') + 1
        elif text.startswith("$(", i) or (text[i] == "(" and end == ")"):
            i = _close(text, text.index("(", i) + 1, ")") + 1
        else:
            i += 1
    return i


def _plain(text: str, bodies: list[str]) -> str:
    """*text* so that ``shlex`` can split it into commands.

    Line ends become ``;`` and comments go. Quoted text that would read as an
    operator or redirection is marked. What is in ``$(...)``, backticks and ``<(...)`` moves to *bodies*.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        c, start = text[i], i
        i += 1
        if c == "\\":
            i += 1
            quoted = text[start + 1 : i]
            out.append(
                f"'{_QUOTED}{quoted}'" if quoted in set("<>" + _BREAKS) else c + quoted
            )
        elif c in "\"'":
            i = (_close(text, i, c) if c == '"' else text.index(c, i)) + 1
            quoted = text[start + 1 : i - 1]
            at = 0
            while c == '"' and at < len(quoted):
                if quoted[at] == "\\":
                    at += 2
                    continue
                if quoted.startswith("$(", at):
                    begin, end = at + 2, _close(quoted, at + 2, ")")
                elif quoted[at] == "`":
                    begin, end = at + 1, _close(quoted, at + 1, "`")
                else:
                    at += 1
                    continue
                bodies.append(quoted[begin:end])
                inner = f"$\x04{len(bodies) - 1}\x04"
                quoted = quoted[:at] + inner + quoted[end + 1 :]
                at += len(inner)
            mark = _REDIRECT_RE.match(quoted) or set(quoted) <= set(_BREAKS)
            out.append(f"{c}{_QUOTED if mark else ''}{quoted}{c}")
        elif c == "#" and (not start or text[start - 1] in " \t\n;&|("):
            i = text.find("\n", i) if "\n" in text[i:] else len(text)
        elif c == "\n":  # after a | or && the command goes on
            ended = not "".join(out[-20:]).rstrip().endswith(("|", "&&"))
            out.append(" ; " if ended else " ")
        elif c == "&" and (
            text[i : i + 1] == ">" or text[start - 1 : start] in tuple("<>")
        ):
            pass  # part of a redirection: 2>&1, &>file
        elif c == "|" and text[start - 1 : start] == ">":
            pass  # >|file
        elif c == "`" or (c in "<>$" and text[i : i + 1] == "("):
            i += c != "`"
            end = _close(text, i, "`" if c == "`" else ")")
            bodies.append(text[i:end])
            out.append(f"$\x04{len(bodies) - 1}\x04")
            i = end + 1
        else:
            out.append(c)
    return "".join(out)


def _simple_commands(
    command: str, bodies: list[str]
) -> list[tuple[tuple[int, ...], bool, list[str]]]:
    """(subshell, reads a pipe, words) of each simple command.

    A subshell is the numbers of the parentheses around it, outermost first.
    Heredoc bodies go to *bodies*, with their number left in the words. The list
    is shared with nested commands, since a quoted script can hold a heredoc.
    Raises ValueError on unbalanced quotes.
    """

    def take(m: re.Match[str]) -> str:
        bodies.append(m["body"])
        return f"{m['before']} {_BODY}{len(bodies) - 1} {m['after']}"

    text = _HEREDOC_RE.sub(take, command).replace("\\\n", " ")
    lexer = shlex.shlex(_plain(text, bodies), posix=True, punctuation_chars=_BREAKS)
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[tuple[tuple[int, ...], bool, list[str]]] = []
    words: list[str] = []
    shell: tuple[int, ...] = ()
    piped, opened = False, 0
    for token in lexer:
        if not token or set(token) - set(_BREAKS):
            words.append(token)
            continue
        if words:
            commands.append((shell, piped, words))
        words, piped = [], token.endswith(("|", "|&")) and not token.endswith("||")
        for ch in token:
            if ch == "(":
                opened += 1
                shell += (opened,)
            elif ch == ")":
                shell = shell[:-1]
    if words:
        commands.append((shell, piped, words))
    return commands


def _unwrap(words: list[str]) -> tuple[list[str], float | None]:
    """The command behind keywords, assignments and wrappers, and its ``timeout`` in seconds."""
    args, limit = list(words), None
    while args:
        head = posixpath.basename(args[0])
        if args[0] in _KEYWORDS or _ASSIGNMENT_RE.match(args[0]):
            args.pop(0)
            continue
        if head not in _WRAPPERS:
            break
        if head == "command" and re.match(r"-p?[vV]", "".join(args[1:2])):
            return [], limit  # only says where a program is
        with_value, positionals = _WRAPPERS[head]
        args.pop(0)
        while args and args[0].startswith("-"):
            option = args.pop(0)
            if head == "env" and option.startswith(("-C", "--chdir")):
                return [], limit  # runs in another folder: not judged
            if option in with_value and args:
                args.pop(0)
        for _ in range(min(positionals, len(args))):
            m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", args.pop(0))
            # 0 means no limit
            limit = float(m[1]) * _SECONDS[m[2]] or None if m else None
    return args, limit


def _without_redirects(args: list[str]) -> list[str]:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif m := _REDIRECT_RE.match(a):
            skip = m.end() == len(a)
        else:
            out.append(a.replace(_QUOTED, ""))
    return out


def _resolve(path: str, cwd: str | None, home: str) -> str | None:
    """Absolute folder a path argument starts from, or None when it isn't known."""
    path = re.sub(r"^(?:~|\$HOME|\$\{HOME\})(?=/|$)", home, path)
    path = re.sub(r"(?:^|(?<=/))\*{1,2}$", "", path) or (
        "/" if path.startswith("/") else "."
    )
    if "$" in path or "`" in path or (not path.startswith("/") and cwd is None):
        return None
    return "/" + posixpath.normpath(posixpath.join(cwd or "/", path)).lstrip("/")


def _is_broad(path: str | None, home: str) -> bool:
    return path is not None and (
        path in _BROAD or path == home or bool(_HOME_RE.fullmatch(path))
    )


def _options(prog: str, args: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Positional arguments, and options with their values ("" when they take none)."""
    positional: list[str] = []
    options: list[tuple[str, str]] = []
    takes = _VALUES[prog]
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            positional += args[i:]
            break
        if prog == "fd" and a in ("-x", "-X", "--exec", "--exec-batch"):
            break  # the rest is the command to run
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if not eq and name in takes and i < len(args):
                value = args[i]
                i += 1
            options.append((name, value))
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:], start=1):
                if f"-{ch}" in takes:
                    value = a[j + 1 :]
                    if not value and i < len(args):
                        value = args[i]
                        i += 1
                    options.append((f"-{ch}", value))
                    break
                options.append((f"-{ch}", ""))
        else:
            positional.append(a)
    return positional, options


def _shallow(values: list[str]) -> bool:
    return any(v.isdigit() and int(v) <= MAX_DEPTH for v in values)


def _roots(prog: str, args: list[str], piped: bool) -> list[str]:
    """Where an unlimited recursive search starts; empty when it is not one."""
    if prog == "find":
        while args and re.fullmatch(r"-(?:[HLPEXxds]+|O\d?)", args[0]):
            args = args[1:]
        end = next(
            (i for i, a in enumerate(args) if a[0:1] in ("-", "(", "!")), len(args)
        )
        depth = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-maxdepth"]
        return [] if _shallow(depth) else args[:end] or ["."]

    positional, options = _options(prog, args)
    names = {name for name, _ in options}
    if _shallow([v for name, v in options if name in _DEPTH.get(prog, ())]):
        return []
    if prog == "ls":
        return (positional or ["."]) if names & {"-R", "--recursive"} else []
    if prog in ("du", "tree"):
        return positional or ["."]
    if prog == "fd":
        named = [
            v for name, v in options if name in ("--search-path", "--base-directory")
        ]
        return named or positional[1:] or ["."]
    if prog == "grep" and not (
        names & {"-r", "-R", "--recursive", "--dereference-recursive"}
        or {("-d", "recurse"), ("--directories", "recurse")} & set(options)
    ):
        return []
    if not names & {"-e", "-f", "--regexp", "--file", "--files"}:
        positional = positional[1:]  # the pattern
    if prog == "rg" and piped and not positional:
        return []  # searches the pipe
    return positional or ["."]


def _name(path: str | None) -> str:
    if path in ("/", "/System/Volumes/Data"):
        return "the whole disk"
    return "every home folder" if path in ("/Users", "/home") else "the home folder"


def _is_big_repo(path: str | None) -> bool:
    """True for the top folder of a git repository or worktree with a large index."""
    if path is None:
        return False
    git = os.path.join(path, ".git")
    try:
        if os.path.isfile(git):  # a linked worktree or submodule
            with open(git, encoding="utf-8") as f:
                git = os.path.join(path, f.read(4096).partition("gitdir:")[2].strip())
        return os.path.getsize(os.path.join(git, "index")) >= BIG_INDEX
    except (OSError, UnicodeDecodeError):
        return False


def _reads_script(args: list[str]) -> bool:
    """True for a shell whose commands come from its input, not from ``-c`` or a file."""
    if not args or posixpath.basename(args[0]) not in _SHELLS:
        return False
    options = [a for a in args[1:] if a.startswith("-")]
    if any(re.fullmatch(r"-[a-z]*c", a) for a in options):
        return False
    return len(options) == len(args) - 1 or "-s" in options


def _find_wide(
    command: str,
    cwd: str | None,
    home: str,
    bodies: list[str],
    outer: float | None = None,
    level: int = 0,
) -> str | None:
    """Why the first search that is too wide is denied.

    *outer* is the ``timeout`` in seconds around the shell that runs *command*.
    """
    if level > 3:
        return None
    try:
        commands = _simple_commands(command, bodies)
    except ValueError:
        return None  # unbalanced quotes: not ours to judge
    fed: str | None = None  # the heredoc body that reaches this command
    folders: dict[tuple[int, ...], str | None] = {
        (): cwd
    }  # a cd in a subshell ends with it
    for shell, piped, words in commands:
        cwd = next(
            folders[shell[:n]]
            for n in range(len(shell), -1, -1)
            if shell[:n] in folders
        )
        for word in words:  # what $(...) and the like run
            for n in _INNER_RE.findall(word):
                inner = bodies[int(n)]
                if hit := _find_wide(inner, cwd, home, bodies, outer, level + 1):
                    return hit
        own = [bodies[int(w[len(_BODY) :])] for w in words if w.startswith(_BODY)]
        fed = own[-1] if own else fed if piped else None
        piped = piped or any(re.match(r"0?<", w) for w in words)
        args, limit = _unwrap(_without_redirects(words))
        limit = min((x for x in (limit, outer) if x is not None), default=None)
        if not args:
            continue
        head = posixpath.basename(args[0])
        prog, rest = _NAMES.get(head, head), args[1:]
        if prog == "popd":
            folders[shell] = None
        elif prog in ("cd", "pushd"):
            where = [a for a in rest if not a.startswith("-") or a == "-"]
            cwd = (
                None
                if where == ["-"]
                else _resolve(where[0] if where else "~", cwd, home)
            )
            folders[shell] = cwd
        elif prog in _SHELLS:
            at = next(
                (i for i, a in enumerate(rest) if re.fullmatch(r"-[a-z]*c", a)), None
            )
            script = fed if _reads_script(args) else None
            if at is not None:
                script = _INNER_RE.sub("$_", "".join(rest[at + 1 : at + 2]))
            if script and (
                hit := _find_wide(script, cwd, home, bodies, limit, level + 1)
            ):
                return hit
        elif prog == "ssh":
            i = 0
            while i < len(rest) and rest[i].startswith("-"):
                i += 2 if rest[i] in _VALUES["ssh"] else 1
            remote = _INNER_RE.sub("$_", " ".join(rest[i + 1 :]))  # those ran here
            run, _ = _unwrap(remote.split())
            if fed and (not run or _reads_script(run)):
                remote = fed  # the heredoc is the script, not data
            # A timeout around ssh ends ssh, not what it started on the other host.
            if hit := _find_wide(
                remote, _REMOTE_HOME, _REMOTE_HOME, bodies, None, level + 1
            ):
                return hit
        elif {"--version", "--help"} & set(rest):
            continue
        elif prog == "find" or prog in _VALUES:
            if prog == "du" and limit is not None and limit <= MAX_DU_SECONDS:
                continue
            for root in _roots(prog, rest, piped):
                path = _resolve(root, cwd, home)
                cmd = _INNER_RE.sub("$(...)", " ".join(args))[:80]
                if _is_broad(path, home):
                    return REASON.format(cmd=cmd, root=_name(path))
                if prog == "grep" and home != _REMOTE_HOME and _is_big_repo(path):
                    return REPO_REASON.format(cmd=cmd, root=path)
    return None


def detect(command: str, cwd: str | None = None, home: str | None = None) -> str | None:
    """Return a deny reason if *command* searches the disk, a home folder or a large repository."""
    home = posixpath.normpath(home or os.path.expanduser("~"))
    return _find_wide(command, cwd, home, [])


def check(payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return None
    cwd = payload.get("cwd")
    reason = detect(command, cwd if isinstance(cwd, str) else None)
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
        result = check(payload) if isinstance(payload, dict) else None
    except Exception:
        return 0  # never break the Bash tool
    if result is not None:
        json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())

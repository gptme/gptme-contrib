"""Count parent-side agent launch attempts that disable trajectory persistence.

Reads parent session tool calls (shell, watch, SSH, and common wrappers) to
measure identifiable agent launches with persistence-disabling flags such as
``codex exec --ephemeral`` and ``claude --no-session-persistence``.

Measuring only: nothing here blocks launches or feeds a reward/bandit.
"""

from __future__ import annotations

import os
import re
import shlex
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from gptme_sessions.transcript import NormalizedMessage

try:
    import tree_sitter_bash
    from tree_sitter import Language, Parser

    _PARSER: Any = Parser(Language(tree_sitter_bash.language()))
except Exception:  # not installed, or a wheel that does not load
    _PARSER = None


def parser_available() -> bool:
    """False when tree-sitter-bash is missing, so that no launch can be counted."""
    return _PARSER is not None


# Shell / command execution tool names across harnesses (lowercased).
_SHELL_TOOLS = frozenset(
    {
        "bash",
        "shell",
        "run_command",
        "exec_command",
        "shell_command",
        "terminal",
        "run_shell_command",
        "sh",
        "zsh",
        "cmd",
        "command",
    }
)

# gptme's native `watch` tool takes "<verb> <command> [--opt value]" as its
# content. Only these verbs run a command; list/cancel/wait/timer/tmux do not.
_WATCH_COMMAND_VERBS = frozenset({"run", "until", "stream"})
_WATCH_OPTS = frozenset({"every", "timeout", "pattern", "stable"})

# Verified persistence-disabling flags per target agent CLI.
# Only flags verified against the target CLI's own help/docs belong here.
_PERSISTENCE_DISABLED_FLAGS: dict[str, frozenset[str]] = {
    "codex": frozenset({"--ephemeral"}),
    "claude": frozenset({"--no-session-persistence"}),
    "gptme": frozenset(),
}

# Non-launch subcommands per target agent CLI (e.g. help, login, status, logs).
_NON_LAUNCH_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "codex": frozenset({"help", "login", "logout", "mcp", "completion", "features"}),
    "claude": frozenset(
        {
            "help",
            "doctor",
            "config",
            "mcp",
            "update",
            "install",
            "setup-token",
            "auth",
            "attach",
            "logs",
            "stop",
            "kill",
            "rm",
            "respawn",
        }
    ),
    "gptme": frozenset({"help", "search", "snapshot", "sessions", "tools", "models"}),
}

# Options that take the next token as their value, so it is not a subcommand
# (`codex -C help exec ...` runs `exec` in a directory named `help`).
_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "codex": frozenset(
        {"-c", "--config", "-m", "--model", "-p", "--profile", "-C", "--cd", "-s", "--sandbox"}
        | {"-a", "--ask-for-approval", "-i", "--image", "--add-dir", "--color", "--local-provider"}
    ),
    "claude": frozenset(
        {"--model", "--add-dir", "--allowedTools", "--disallowedTools", "--permission-mode"}
        | {"--mcp-config", "--settings", "--system-prompt", "--append-system-prompt"}
        | {"--output-format", "--input-format", "--max-turns", "--session-id", "--fallback-model"}
        | {"-r", "--resume"}
    ),
}

_OPTIONAL_VALUE = frozenset({"-r", "--resume"})

_HELP_OR_VERSION = frozenset({"-h", "--help", "-V", "--version", "-v"})
# gptme's -v is --verbose, a real launch; only the others use it for --version.
_HELP_OR_VERSION_BY_TARGET = {"gptme": _HELP_OR_VERSION - {"-v"}}

# npm package names whose basename differs from the CLI target.
_PACKAGE_ALIASES = {"claude-code": "claude"}

# Simple prefix wrappers that take no positional command-string argument.
_SIMPLE_WRAPPERS = frozenset({"time", "command", "exec", "nohup", "setsid"})

# SSH options that consume a separate argument token.
_SSH_ARG_OPTS = frozenset(
    {
        "-B",
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC_OPERATOR = re.compile(r"<<(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|<>()'\"\\])+)")
_HEREDOC_FILE = "__heredoc_{}__"
_SHELL_WORD = r"(?:'[^']*'|\"(?:[^\"\\]|\\.)*\"|\\.|[^\s;&|<>()'\"\\])+"
_REDIRECT_OR_WORD = re.compile(
    rf"(\d*)(&>>?|<<<|<>|<&|>&|>>|>\||<|>)[ \t]*({_SHELL_WORD})|{_SHELL_WORD}", re.DOTALL
)
# Commands that leave the stdin they share with a later command alone.
_IGNORES_STDIN = frozenset({"cd", "set", "export", "true", ":", "echo", "umask", "mkdir"})
_BAD_EXIT = re.compile(r"(?i)(?:(?:command |process )?exit(?:ed with)? code:? )[1-9]\d*\.?")
_BAD_JOB = re.compile(r"(?m)^\*\*Job #\d+\*\* - Finished \(exit code: [1-9]\d*\)")
# gptme's watch tool returns "Armed watch wN (kind): ..." when the probe is
# scheduled. That is not execution. Execution evidence is a later
# "Watch wN fired:" / "Watch wN (kind) fired:" system message.
_ARMED_WATCH = re.compile(r"(?i)^Armed watch (\S+)")
_FIRED_WATCH = re.compile(r"(?i)^Watch (\S+)(?:\s+\([^)]+\))? fired:")
_MAX_EVIDENCE = 50
_MAX_UNWRAP_DEPTH = 6


# The shell runs what is inside these only sometimes, or not once.
_BRANCHES = frozenset(
    {"if_statement", "while_statement", "for_statement", "c_style_for_statement", "case_statement"}
)
# Except these parts, which it always runs at least once: a condition, the words
# of a ``for`` or ``case``, the start of a C-style ``for``.
_ALWAYS_RUN = frozenset({"condition", "value", "initializer"})


@dataclass(frozen=True)
class _Heredoc:
    body: str
    literal: bool  # quoted delimiter: nothing in the body is expanded


@dataclass(frozen=True)
class _ParsedLaunch:
    target: str
    subcommand: str | None
    flags: tuple[str, ...]
    via: tuple[str, ...]
    # Sits behind &&, || or a then/else/do keyword: the parent call's result
    # cannot tell whether this launch ran.
    conditional: bool = False


def _command_text(m: NormalizedMessage) -> str:
    i = m.tool_input
    if isinstance(i, dict):
        for k in ("command", "cmd", "CommandLine", "code", "script", "input", "raw"):
            v = i.get(k)
            if isinstance(v, str):
                return v.replace("\\n", "\n").replace('\\"', '"') if k == "raw" else v
            if isinstance(v, list):
                return shlex.join(map(str, v))
        return ""
    return i if isinstance(i, str) else ""


def _watch_command(m: NormalizedMessage) -> str:
    """The command a native gptme `watch run|until|stream` call executes, else "".

    `watch cancel/list/wait/timer/tmux` and quoted examples return "".
    """
    i = m.tool_input
    if isinstance(i, dict):
        raw = next((i[k] for k in ("content", "args", "command") if isinstance(i.get(k), str)), "")
    else:
        raw = i if isinstance(i, str) else ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return ""
    if not tokens or tokens[0] not in _WATCH_COMMAND_VERBS:
        return ""
    rest: list[str] = []
    k = 1
    while k < len(tokens):
        t = tokens[k]
        if t.startswith("--") and t[2:].split("=", 1)[0] in _WATCH_OPTS:
            k += 1 if "=" in t else 2
            continue
        rest.append(t)
        k += 1
    # Quoted operators stay quoted: gptme's watch runner rejects a bare `&&`, so
    # `run cd /tmp && codex ...` never launches anything and must not count.
    return rest[0] if len(rest) == 1 else shlex.join(rest)


def _shell_script(args: list[str], stdin: str | None) -> tuple[str | None, bool]:
    """The script a shell runs with ``args``, and whether it is a ``-c`` string.

    Without ``-c`` or a script file the shell reads ``stdin``. None means that it
    runs nothing we can see.
    """
    command = from_stdin = False
    i = 0
    while i < len(args) and args[i][:1] in ("-", "+") and args[i]:
        option = args[i]
        i += 1
        if option in ("-", "--"):
            break
        if option.startswith("--"):
            if option in ("--help", "--version"):
                return None, False
            i += option in ("--rcfile", "--init-file")
            continue
        i += option.count("o") + option.count("O")  # each takes an option name
        if option[0] == "-":
            if "n" in option or "D" in option:
                return None, False  # only checks or prints the script
            command = command or "c" in option
            from_stdin = from_stdin or "s" in option
    operands = args[i:]
    if command:
        return (operands[0] if operands else None), True
    if from_stdin or not operands or operands[0] in ("/dev/stdin", "/dev/fd/0"):
        return stdin, False
    return None, False


def _ssh_command(args: list[str]) -> tuple[list[str], bool]:
    """The remote command of ``ssh args``, and whether it gets our stdin."""
    reads_stdin = runs = True
    host = False
    i = 0
    while i < len(args):
        option = args[i]
        if not option.startswith("-") or option == "-":
            if host:
                break
            host = True  # ssh also accepts options after the destination
            i += 1
            continue
        i += 1
        if option == "--":
            i += not host
            break
        for k, flag in enumerate(option[1:], 2):
            if flag in "nf":
                reads_stdin = False
            if flag in "NVGQOW":
                runs = False
            if f"-{flag}" in _SSH_ARG_OPTS:
                value = option[k:]
                if not value:
                    value = args[i] if i < len(args) else ""
                    i += 1
                if flag == "o" and re.fullmatch(r"(?i)StdinNull[ =]+yes", value.strip()):
                    reads_stdin = False
                break
    return (args[i:] if runs else []), reads_stdin


_NEGATED_COMPOUND = re.compile(r"(?<![^\s;&|(])!\s+(?=(?:\{|\(|if|for|while|until|case)(?:\s|\())")


def _cut_heredocs(cmd: str) -> tuple[str, dict[str, _Heredoc], set[int]]:
    """Replace each heredoc by a plain ``< name`` and return the bodies by name.

    Also cuts the ``!`` before a group and returns the byte offsets of those groups.

    The grammar misreads some heredocs (``cat <<EOF; codex ...``), while the
    shell's own rule is short: bodies follow the line with the operators, in
    order, each up to a line that is its delimiter.
    """
    out: list[str] = []
    bodies: dict[str, _Heredoc] = {}
    pending: list[tuple[str, str, bool, bool]] = []
    negated: set[int] = set()
    quote = ""
    outer: list[str] = []  # the quote around each open parenthesis
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"':
                out.append(cmd[i : i + 2])
                i += 2
                continue
            if quote == '"' and cmd.startswith("$(", i):
                outer.append(quote)
                quote = ""
                out.append("$(")
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch == "\\":
            out.append(cmd[i : i + 2])
            i += 2
            continue
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            outer.append("")
        elif ch == ")":
            quote = outer.pop() if outer else ""
        elif m := _NEGATED_COMPOUND.match(cmd, i):
            # The grammar reads ``! { a; }`` as a command named ``{``.
            negated.add(len("".join(out).encode(errors="replace")))
            i = m.end()
            continue
        elif ch == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|()"):
            end = cmd.find("\n", i)
            i = len(cmd) if end < 0 else end
            continue
        elif cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif m := _HEREDOC_OPERATOR.match(cmd, i):
            word = m.group(2)
            delimiter = re.sub(r"['\"\\]", "", word)
            tabs = r"\t*" if m.group(1) else ""
            # Without its closing line it is no heredoc (``$((1<<2))``).
            if re.search(rf"\n{tabs}{re.escape(delimiter)}(?:\n|\Z)", cmd[m.end() :]):
                name = _HEREDOC_FILE.format(len(bodies) + len(pending))
                pending.append((name, delimiter, bool(m.group(1)), delimiter != word))
                out.append(f"< {name} ")
                i = m.end()
                continue
        out.append(ch)
        i += 1
        if ch == "\n" and not quote:
            for name, delimiter, strip_tabs, literal in pending:
                body: list[str] = []
                while i < len(cmd):
                    end = cmd.find("\n", i)
                    end = len(cmd) if end < 0 else end
                    line = cmd[i:end]
                    i = end + 1
                    if strip_tabs:
                        line = line.lstrip("\t")
                    if line == delimiter:
                        break
                    body.append(line)
                bodies[name] = _Heredoc("\n".join(body), literal)
            pending.clear()
    return "".join(out), bodies, negated


def _reports_failure(body: str) -> bool:
    lines = body.strip().splitlines()
    return bool(
        lines
        and (
            any(_BAD_EXIT.fullmatch(line.strip()) for line in (lines[0], lines[-1]))
            or _BAD_JOB.search(body[:1500])
        )
    )


def _armed_watch_id(body: str) -> str | None:
    m = _ARMED_WATCH.match(body.strip())
    return m.group(1) if m else None


def _fired_watch_ids(messages: list[NormalizedMessage]) -> set[str]:
    ids: set[str] = set()
    for m in messages:
        if m.role not in ("system", "tool_result"):
            continue
        body = str(m.tool_result or m.content or "")
        fm = _FIRED_WATCH.match(body.strip())
        if fm:
            ids.add(fm.group(1))
    return ids


def _result_confirms_execution(body: str, is_error: bool) -> bool:
    """True when a paired result is evidence the launch actually ran.

    An Armed watch result only means the probe was scheduled. Missing,
    errored, or failure-exit results are attempts.
    """
    if is_error or _reports_failure(body) or _armed_watch_id(body) is not None:
        return False
    return True


def _tokenize(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=False)
    except ValueError:
        # Unbalanced quotes: fall back to whitespace split so we don't crash.
        return segment.split()


def _basename(token: str) -> str:
    return os.path.basename(token)


def _word(node: Any) -> str:
    """One argument as the command receives it.

    A substitution outside single quotes becomes ``_``: this shell runs it, so a
    ``bash -c`` that gets the argument only sees the output.
    """
    if node.type == "command_substitution":
        return "_"
    text = _text(node)
    for sub in _substitutions(node):
        text = text.replace(_text(sub), "_", 1)
    return " ".join(_tokenize(text))


def _substitutions(node: Any) -> list[Any]:
    """The outermost command substitutions that the shell expands in ``node``."""
    found: list[Any] = []
    if node.type in ("string", "concatenation"):
        for child in node.named_children:
            if child.type == "command_substitution":
                found.append(child)
            elif child.type in ("string", "concatenation"):
                found.extend(_substitutions(child))
    return found


def _text(node: Any) -> str:
    return str(node.text.decode(errors="replace"))


# Whether the command being unwrapped decides the call's exit status. A nested
# `bash -c 'false && codex'; echo ok` must not read a skipped launch as run.
_OUTER_DECIDES: ContextVar[bool] = ContextVar("_OUTER_DECIDES", default=True)


class _Walk:
    """Collect the launches in one command string from its syntax tree.

    ``conditional`` says that the shell may have skipped a node, which the call's
    exit status cannot reveal (``true || codex exec``). ``decides`` says that the
    node's exit status is the call's: in a plain ``a && b`` chain at the end, a
    successful exit means that every operand ran.
    """

    def __init__(self, cmd: str, via: tuple[str, ...], depth: int, stdin: str | None) -> None:
        self.via = via
        self.depth = depth
        self.found: list[_ParsedLaunch] = []
        self.stdin = stdin  # what the next command reads, None when not known
        self.redirected: dict[int, int] = {}  # node id -> end of its redirects
        source, self.heredocs, self.negated = _cut_heredocs(cmd)
        self.source = source.encode(errors="replace")
        root = _PARSER.parse(self.source).root_node
        self.visit(root, False, _OUTER_DECIDES.get())

    def add(self, launches: list[_ParsedLaunch], conditional: bool) -> None:
        for launch in launches:
            self.found.append(replace(launch, conditional=True) if conditional else launch)

    def visit(self, node: Any, conditional: bool, decides: bool) -> None:
        kind = node.type
        if kind in ("comment", "function_definition"):
            return  # a definition only stores its body
        children = node.children
        if kind == "program":
            commands = [c for c in node.named_children if c.type != "comment"]
            for child in commands:
                last = decides and child == commands[-1] and _text(node)[-1:] != "&"
                self.visit(child, conditional, last)
        elif kind in ("subshell", "compound_statement"):
            # A group's status is its last command's; after ``!`` its success
            # means that this command failed.
            decides = decides and node.start_byte not in self.negated
            commands = [c for c in node.named_children if c.type != "comment"]
            inherited = self.stdin
            self.stdin, own = self.stdin_of(node)
            for child in commands:
                self.visit(child, conditional, decides and child == commands[-1])
            if own:
                self.stdin = inherited
        elif kind == "list":
            left, operator, right = children[0], children[1].type, children[-1]
            either = operator == "||"
            self.visit(left, conditional, decides and not either)
            self.visit(right, conditional or either or not decides, decides and not either)
        elif kind == "redirected_statement":
            # The parser hangs a redirect on the whole list; the shell gives it
            # to the last command only.
            body = node.child_by_field_name("body")
            redirects = [c for c in node.named_children if c != body]
            command, skipped = _last_command(body, conditional, decides)
            if body is not None:
                self.redirected[command.id] = node.end_byte
                self.visit(body, conditional, decides)
            for redirect in redirects:
                self.redirect(redirect, skipped)
        else:
            if kind == "command":
                words = [
                    c
                    for c in node.named_children
                    if c.type != "variable_assignment"
                    and not c.type.endswith("_redirect")
                    and not self.is_descriptor(c)
                ]
                tokens = [_word(c) for c in words]
                stdin, own = self.stdin_of(node)
                self.add(self.unwrap(tokens, decides, stdin), conditional)
                if not own and tokens and _basename(tokens[0]) not in _IGNORES_STDIN:
                    self.stdin = None
            branches = kind in _BRANCHES
            for i, child in enumerate(children):
                if child.type.endswith("_redirect"):
                    self.redirect(child, conditional)
                else:
                    skipped = branches and node.field_name_for_child(i) not in _ALWAYS_RUN
                    self.visit(child, conditional or skipped, False)
                if kind == "pipeline":
                    self.stdin = None  # the next command reads the pipe

    def unwrap(self, tokens: list[str], decides: bool, stdin: str | None) -> list[_ParsedLaunch]:
        reset = _OUTER_DECIDES.set(_OUTER_DECIDES.get() and decides)
        try:
            return _extract_from_tokens(tokens, self.via, self.depth, stdin)
        finally:
            _OUTER_DECIDES.reset(reset)

    def redirect(self, node: Any, conditional: bool) -> None:
        """Count the substitutions that this shell runs to build a redirect."""
        name = next((t for c in node.named_children if (t := _text(c)) in self.heredocs), None)
        if name is None:
            self.visit(node, conditional, False)
        elif not self.heredocs[name].literal:
            for command_text in _expand_heredoc(self.heredocs[name].body)[1]:
                self.nested(command_text, conditional, False)

    def is_descriptor(self, node: Any) -> bool:
        """The grammar reads the ``0`` of ``bash 0<<EOF`` as an argument."""
        return _text(node).isdecimal() and self.source[node.end_byte :][:1] in (b"<", b">")

    def stdin_of(self, node: Any) -> tuple[str | None, bool]:
        """The text ``node`` reads on descriptor 0 (None: unknown), and if a redirect set it.

        Applies the redirects in order, as the shell does. They are read from the
        source because the grammar misplaces descriptors (``< a 0<&-``).
        """
        start = node.start_byte if node.type == "command" else node.end_byte
        end = self.redirected.get(node.id, node.end_byte)
        source = _mask_substitutions(self.source, node, start, end)
        fds: dict[int, str | None] = {0: self.stdin}
        own = False
        for m in _REDIRECT_OR_WORD.finditer(source):
            operator, word = m[2], m[3]
            if not operator:
                continue
            fd = int(m[1] or (0 if operator[0] == "<" else 1))
            own = own or fd == 0
            if operator == "<" and word in self.heredocs:
                heredoc = self.heredocs[word]
                fds[fd] = heredoc.body if heredoc.literal else _expand_heredoc(heredoc.body)[0]
            elif operator == "<<<":
                fds[fd] = " ".join(_tokenize(word))
            elif operator in ("<&", ">&") and (copied := re.fullmatch(r"(\d+)(-?)", word)):
                other = int(copied[1])
                fds[fd] = fds.get(other)
                if copied[2] and other != fd:
                    fds[other] = None
            else:
                fds[fd] = None  # closed, or a file we cannot see
        return fds[0], own

    def nested(self, text: str, conditional: bool, decides: bool) -> None:
        reset = _OUTER_DECIDES.set(_OUTER_DECIDES.get() and decides)
        try:
            found = _extract_from_command(text, self.via, self.depth + 1)
        finally:
            _OUTER_DECIDES.reset(reset)
        self.add(found, conditional)


def _mask_substitutions(source: bytes, node: Any, start: int, end: int) -> str:
    """``source[start:end]`` with each substitution in it replaced by ``_``."""
    root = node.parent if node.end_byte < end and node.parent is not None else node
    while root.end_byte < end and root.parent is not None:
        root = root.parent
    kept: list[bytes] = []
    at = start
    stack = [root]
    while stack:
        child = stack.pop()
        if child.end_byte <= at or child.start_byte >= end:
            continue
        if child.type in ("command_substitution", "process_substitution"):
            kept += [source[at : child.start_byte], b"_"]
            at = child.end_byte
        else:
            stack.extend(reversed(child.children))
    kept.append(source[at:end])
    return b"".join(kept).decode(errors="replace")


def _expand_heredoc(body: str) -> tuple[str, list[str]]:
    """What an unquoted heredoc hands on, and the commands run to produce it.

    A substitution becomes ``_`` in the text. The shell expands the body as in
    double quotes, where a ``"`` is plain text, so another plain character of
    the same length takes its place while parsing.
    """
    raw = body.encode(errors="replace")
    prefix = b': "'
    root = _PARSER.parse(prefix + raw.replace(b'"', b"'") + b'"').root_node
    kept: list[bytes] = []
    commands: list[str] = []
    at = 0
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type != "command_substitution":
            stack.extend(reversed(node.children))
            continue
        start, end = node.start_byte - len(prefix), node.end_byte - len(prefix)
        opening = 1 if raw[start : start + 1] == b"`" else 2
        commands.append(raw[start + opening : end - 1].decode(errors="replace"))
        kept += [_unescape_heredoc(raw[at:start]), b"_"]
        at = end
    kept.append(_unescape_heredoc(raw[at:]))
    return b"".join(kept).decode(errors="replace"), commands


def _unescape_heredoc(text: bytes) -> bytes:
    return re.sub(rb"\\([$`\\]|\n)", lambda m: m[1].strip(b"\n"), text)


def _last_command(node: Any, conditional: bool, decides: bool) -> tuple[Any, bool]:
    """The command that gets a trailing redirect, and whether it may be skipped."""
    while node is not None and node.type in ("list", "pipeline", "negated_command"):
        if node.type == "list":
            either = node.children[1].type == "||"
            conditional = conditional or either or not decides
            decides = decides and not either
        node = node.children[-1]
    return node, conditional


def _extract_from_command(
    cmd: str, via: tuple[str, ...], depth: int = 0, stdin: str | None = None
) -> list[_ParsedLaunch]:
    if depth > _MAX_UNWRAP_DEPTH or not cmd.strip():
        return []
    return _Walk(cmd, via, depth, stdin).found


def _extract_from_tokens(
    tokens: list[str], via: tuple[str, ...], depth: int, stdin: str | None = None
) -> list[_ParsedLaunch]:
    """The launches of one command; ``stdin`` is the text it reads, if known."""
    if depth > _MAX_UNWRAP_DEPTH or not tokens:
        return []

    i = 0
    cur_via = list(via)
    while i < len(tokens):
        tok = tokens[i]
        if _ENV_ASSIGN.match(tok):
            i += 1
            continue

        base = _basename(tok)

        if base in _SIMPLE_WRAPPERS:
            i += 1
            continue

        if base == "env":
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
                if tokens[i] in ("-u", "--unset", "-C", "--chdir") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "sudo":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-u", "-g", "-C", "-h", "-p") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "nice":
            i += 1
            if i < len(tokens) and tokens[i] in ("-n", "--adjustment"):
                i += 2
            elif i < len(tokens) and re.fullmatch(r"-\d+", tokens[i]):
                i += 1
            continue

        if base == "ionice":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-c", "-n", "-p") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "timeout":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-k", "-s", "--kill-after", "--signal") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            if i < len(tokens):
                i += 1  # duration argument
            continue

        if base == "stdbuf":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-i", "-o", "-e") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "xvfb-run":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-n", "-f", "-e", "-s", "-w") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "uv" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            i += 2
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in (
                    "--package",
                    "--directory",
                    "--project",
                    "--python",
                    "--with",
                    "-p",
                    "-w",
                ) and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        if base == "npx":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-p", "--package") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
            continue

        # Wrappers that carry a nested command string or argv.
        if base == "watch":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                if tokens[i] in ("-n", "--interval", "-d", "--differences") and i + 1 < len(tokens):
                    if tokens[i] in ("-n", "--interval"):
                        i += 2
                    else:
                        i += 1
                else:
                    i += 1
            rem = tokens[i:]
            if rem and rem[0] in _WATCH_COMMAND_VERBS:
                rem = rem[1:]
            elif rem and rem[0] in ("cancel", "list", "wait", "timer", "tmux"):
                return []
            next_via = (*cur_via, "watch")
            if len(rem) == 1:
                return _extract_from_command(rem[0], next_via, depth + 1)
            return _extract_from_tokens(rem, next_via, depth + 1)

        if base == "ssh":
            remote, reads_stdin = _ssh_command(tokens[i + 1 :])
            # ssh joins its arguments for the remote shell.
            return _extract_from_command(
                " ".join(remote), (*cur_via, "ssh"), depth + 1, stdin if reads_stdin else None
            )

        if base in ("bash", "sh", "zsh", "dash"):
            script, is_command = _shell_script(tokens[i + 1 :], stdin)
            if script is None:
                return []
            if is_command:
                return _extract_from_command(script, (*cur_via, f"{base}-c"), depth + 1, stdin)
            return _extract_from_command(script, tuple(cur_via), depth + 1)

        if base == "systemd-run":
            i += 1
            while i < len(tokens):
                if tokens[i] == "--":
                    i += 1
                    break
                if tokens[i].startswith("-"):
                    if tokens[i] in (
                        "-p",
                        "-u",
                        "--unit",
                        "--property",
                        "--working-directory",
                    ) and i + 1 < len(tokens):
                        i += 2
                    else:
                        i += 1
                    continue
                break
            return _extract_from_tokens(tokens[i:], (*cur_via, "systemd-run"), depth + 1)

        if base == "tmux" and i + 1 < len(tokens) and tokens[i + 1] in ("new-session", "new"):
            j = i + 2
            while j < len(tokens) and tokens[j].startswith("-"):
                if tokens[j] in ("-s", "-n", "-c", "-t", "-x", "-y", "-e") and j + 1 < len(tokens):
                    j += 2
                else:
                    j += 1
            rem = tokens[j:]
            if not rem:
                return []
            next_via = (*cur_via, "tmux")
            if len(rem) == 1:
                return _extract_from_command(rem[0], next_via, depth + 1)
            return _extract_from_tokens(rem, next_via, depth + 1)

        # python3 -m gptme ...
        if re.fullmatch(r"python3?(?:\.\d+)?", base):
            j = i + 1
            while j < len(tokens) and tokens[j].startswith("-") and tokens[j] != "-m":
                j += 1
            if j + 1 < len(tokens) and tokens[j] == "-m" and tokens[j + 1] == "gptme":
                return _classify_target("gptme", tokens[j + 2 :], (*cur_via, "python-m"))
            return []

        # Direct target agent CLI (also an npx package spec such as
        # @anthropic-ai/claude-code@latest).
        pkg = re.sub(r"(?<=.)@[^/@]+$", "", base)
        target = _PACKAGE_ALIASES.get(pkg, pkg)
        if target in _PERSISTENCE_DISABLED_FLAGS:
            return _classify_target(target, tokens[i + 1 :], tuple(cur_via))

        # Any other executable (grep, rg, echo, gh, git, pytest, etc.): not an agent launch.
        return []

    return []


def _without_option_values(target: str, args: list[str]) -> list[str]:
    """The arguments before ``--``, without the values of known options."""
    kept: list[str] = []
    option = ""
    for tok in args:
        if tok == "--":
            break
        # `claude --resume` also works without a value.
        is_value = option and not (option in _OPTIONAL_VALUE and tok.startswith("-"))
        option = ""
        if is_value:
            continue
        kept.append(tok)
        if tok in _VALUE_OPTIONS.get(target, ()):
            option = tok
    return kept


def _classify_target(target: str, args: list[str], via: tuple[str, ...]) -> list[_ParsedLaunch]:
    args = _without_option_values(target, args)
    # Help or version invocations are never agent launches.
    help_tokens = _HELP_OR_VERSION_BY_TARGET.get(target, _HELP_OR_VERSION)
    if not help_tokens.isdisjoint(args):
        return []

    # Find first positional subcommand (if any).
    subcommand: str | None = None
    # `claude -p help`: after -p/--print the positional is the prompt.
    prompt_mode = False
    for tok in args:
        if target == "claude" and tok in ("-p", "--print"):
            prompt_mode = True
        if not tok.startswith("-"):
            subcommand = None if prompt_mode else tok
            break

    if subcommand in _NON_LAUNCH_SUBCOMMANDS.get(target, ()):
        return []

    # Match verified persistence-disabling flags as exact option tokens.
    matched_flags = _PERSISTENCE_DISABLED_FLAGS[target].intersection(args)

    # Keep only known launch subcommands (e.g. "exec") in redacted evidence,
    # never arbitrary positional prompts.
    safe_subcommand = subcommand if (target == "codex" and subcommand == "exec") else None
    safe_via = via if via else ("direct",)
    return [
        _ParsedLaunch(
            target=target,
            subcommand=safe_subcommand,
            flags=tuple(sorted(matched_flags)),
            via=safe_via,
        )
    ]


def ephemeral_launches(messages: list[NormalizedMessage], harness: str) -> dict[str, Any] | None:
    """Count observable and persistence-disabled agent launches from parent tool calls.

    Separates attempts from confirmed execution (paired non-error ``tool_result``
    that is not an Armed-watch receipt; a later ``Watch … fired`` event counts),
    distinguishes the launching ``harness`` from the launched ``target``,
    deduplicates repeated observations of a single launch, and returns redacted
    audit evidence without raw argv or private prompts.

    Returns None (unknown, not zero) when tree-sitter-bash is not installed.
    """
    if _PARSER is None:
        return None
    fired_ids = _fired_watch_ids(messages)
    # Map tool_call_id -> confirmed execution bool from paired tool_result.
    results: dict[str, bool] = {}
    armed_by_call: dict[str, str] = {}
    for m in messages:
        if m.role == "tool_result" and m.tool_call_id:
            body = str(m.tool_result or m.content or "")
            armed_id = _armed_watch_id(body)
            if armed_id:
                armed_by_call[m.tool_call_id] = armed_id
            results[m.tool_call_id] = _result_confirms_execution(body, m.is_error)

    seen_call_ids: set[str] = set()
    call_index = 0
    observable_launches = 0
    confirmed_launches = 0
    ephemeral_count = 0
    ephemeral_confirmed = 0
    targets: dict[str, int] = {}
    observable_targets: dict[str, int] = {}
    evidence: list[dict[str, Any]] = []

    for m in messages:
        if m.role != "assistant" or not m.tool_name:
            continue
        call_index += 1
        tool = m.tool_name.lower()
        if tool != "watch" and tool not in _SHELL_TOOLS:
            continue
        if m.tool_call_id:
            if m.tool_call_id in seen_call_ids:
                continue
            seen_call_ids.add(m.tool_call_id)

        cmd = _watch_command(m) if tool == "watch" else _command_text(m)
        if not cmd:
            continue
        launches = _extract_from_command(cmd, via=())
        if not launches:
            continue

        call_confirmed = results.get(m.tool_call_id or "", False)
        if not call_confirmed and m.tool_call_id:
            watch_id = armed_by_call.get(m.tool_call_id)
            if watch_id and watch_id in fired_ids:
                call_confirmed = True
        for launch in launches:
            # A conditional launch is observable but never confirmed: the call's
            # result says the shell succeeded, not that this branch ran.
            confirmed = call_confirmed and not launch.conditional
            observable_launches += 1
            observable_targets[launch.target] = observable_targets.get(launch.target, 0) + 1
            if confirmed:
                confirmed_launches += 1
            if launch.flags:
                ephemeral_count += 1
                targets[launch.target] = targets.get(launch.target, 0) + 1
                if confirmed:
                    ephemeral_confirmed += 1
                if len(evidence) < _MAX_EVIDENCE:
                    evidence.append(
                        {
                            "target": launch.target,
                            "subcommand": launch.subcommand,
                            "flags": list(launch.flags),
                            "via": list(launch.via),
                            "tool": m.tool_name,
                            "confirmed": confirmed,
                            "conditional": launch.conditional,
                            "call_index": call_index,
                        }
                    )

    return {
        "count": ephemeral_count,
        "confirmed": ephemeral_confirmed,
        "observable_launches": observable_launches,
        "confirmed_launches": confirmed_launches,
        "launching_harness": harness,
        "targets": targets,
        "observable_targets": observable_targets,
        "evidence": evidence,
    }

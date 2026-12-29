"""Parse Bash command strings for file-write and commit detection.

Uses tree-sitter-bash when available for reliable heredoc, redirect, and
git-command detection. Falls back to regex if the parser is not installed.

Public API
----------
bash_heredoc_write_paths(cmd) -> list[str]
    Paths written via heredoc in a Bash command (cat/tee with <<).

non_scratch_heredoc_write_paths(cmd) -> list[str]
    bash_heredoc_write_paths minus device/proc and /tmp scratch (but /tmp/worktrees/).

heredoc_write_offset(cmd, path) -> int
    Offset of the redirect that writes ``path``, or -1.

shell_cwd_at(cmd, cwd, end=None) -> str | None
    Directory the shell is in at offset ``end`` of cmd, after applying its cds.

has_git_commit_command(cmd) -> bool
    True when cmd contains a git commit or git-safe-commit invocation.

has_git_push_command(cmd) -> bool
    True when cmd contains a git push invocation.
"""

from __future__ import annotations

import ast
import os.path
import re
import shlex
from typing import Any

from .gh_api_args import _gh_api_endpoint as _gh_api_endpoint
from .gh_api_args import _gh_api_parse as _gh_api_parse
from .gh_api_args import _gh_api_writes as _gh_api_writes

# ---------------------------------------------------------------------------
# Optional tree-sitter-bash parser
# ---------------------------------------------------------------------------

try:
    import tree_sitter_bash as _tsb
    from tree_sitter import Language as _Language
    from tree_sitter import Parser as _Parser

    _BASH_LANG = _Language(_tsb.language())
    _PARSER = _Parser(_BASH_LANG)
    _TREE_SITTER_AVAILABLE = True
except Exception:  # ImportError or any wheel-load failure
    _TREE_SITTER_AVAILABLE = False


# ---------------------------------------------------------------------------
# Tree-sitter helpers
# ---------------------------------------------------------------------------


def _ts_find_all(node: Any, *types: str) -> list:
    """Depth-first collect all nodes whose .type is in *types."""
    results: list = []
    if node.type in types:
        results.append(node)
    for child in node.children:
        results.extend(_ts_find_all(child, *types))
    return results


def _ts_path_text(node: Any) -> str | None:
    """Extract the string value from a path node (word/string/raw_string/concatenation)."""
    if node is None:
        return None
    node_type = node.type
    # Double-quoted strings: the node type is 'string' and the path is in the
    # 'string_content' child, not the node text (which includes the quotes).
    if node_type == "string":
        for child in node.children:
            if child.type == "string_content":
                return str(child.text.decode(errors="replace"))
        return None
    # Concatenation: e.g. /journal/$(date +%Y-%m-%d)/session.md is represented
    # as concatenation of word("/journal/") + command_substitution + word("/session.md").
    # Reconstruct by joining child text; preserve $(…) and ${VAR} literally so the
    # caller can resolve date expansions or glob parameter expansions. Dropping a
    # ${VAR} child would mangle the path (e.g. "/journal/${DATE}/x.md" ->
    # "/journal//x.md"), and the mangled string no longer matches the caller's
    # "${" glob branch, silently losing the journal write.
    if node_type == "concatenation":
        parts: list[str] = []
        for child in node.children:
            if child.type in ("word", "raw_string"):
                parts.append(child.text.decode(errors="replace").strip("'\""))
            elif child.type in ("command_substitution", "expansion", "variable_expansion"):
                parts.append(child.text.decode(errors="replace"))
        return "".join(parts) if parts else None
    return str(node.text.decode(errors="replace").strip("'\""))


def _ts_file_redirect_path(fr_node: Any) -> str | None:
    """Return the destination path of a file_redirect node (> or >>), or None."""
    children = list(fr_node.children)
    has_write_op = any(c.type in (">", ">>") for c in children)
    if not has_write_op:
        return None
    # A file-descriptor redirect (`2> err.log`) targets stderr, not stdout, so
    # its path is not a heredoc *write* even when the statement also writes a
    # heredoc to stdin. Only plain `>`/`>>` count.
    if any(c.type == "file_descriptor" for c in children):
        return None
    for c in children:
        if c.type in (
            "word",
            "raw_string",
            "string",
            "concatenation",
            "command_substitution",
            "expansion",
            "variable_expansion",
        ):
            return _ts_path_text(c)
    return None


def _ts_heredoc_write_paths(cmd: str) -> list[str]:
    """Tree-sitter implementation: paths written via heredoc."""
    tree = _PARSER.parse(cmd.encode())
    root = tree.root_node

    paths: list[str] = []

    for stmt in _ts_find_all(root, "redirected_statement"):
        # Only process statements that contain a heredoc redirect.
        all_heredocs = _ts_find_all(stmt, "heredoc_redirect")
        if not all_heredocs:
            continue

        # 1. file_redirect children anywhere inside this statement (including
        #    nested inside heredoc_redirect for `cat <<'EOF' > file` syntax).
        for fr in _ts_find_all(stmt, "file_redirect"):
            path = _ts_file_redirect_path(fr)
            if path and path not in paths:
                paths.append(path)

        # 2. tee command: first non-flag word argument is the output file.
        for cmd_node in _ts_find_all(stmt, "command"):
            name_nodes = [c for c in cmd_node.children if c.type == "command_name"]
            if not name_nodes:
                continue
            if name_nodes[0].text.decode() != "tee":
                continue
            for arg in cmd_node.children:
                if arg.type not in ("word", "raw_string", "string"):
                    continue
                if arg is cmd_node.children[0]:
                    continue  # skip command_name child (shouldn't happen, but safe)
                text = _ts_path_text(arg)
                if text and not text.startswith("-") and text not in paths:
                    paths.append(text)
                    break

    return paths


# Node types that are command arguments (bare, quoted, or expanded).
_TS_ARG_TYPES = frozenset(
    {
        "word",
        "string",
        "raw_string",
        "concatenation",
        "simple_expansion",
        "expansion",
        "command_substitution",
        "number",
    }
)

# git global options that consume the following token as their value.
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})


def _ts_command_words(cmd_node: Any) -> list[str]:
    """Arguments of a command node as written, quotes included."""
    return [
        str(c.text.decode(errors="replace")) for c in cmd_node.children if c.type in _TS_ARG_TYPES
    ]


def _ts_git_subcommand(cmd_node: Any) -> tuple[str | None, list[str]]:
    """Return git's subcommand (the first positional argument) and what follows it.

    Anchoring on the subcommand avoids false positives that a bare
    ``"commit" in args`` check produces: ``git log commit`` or
    ``git log --grep commit`` contain the word ``commit`` but are not commit
    invocations. This mirrors the regex fallback's ``git [-C path] commit``
    anchoring while also tolerating value-taking options such as
    ``git -c user.name=x commit``.
    """
    # Every argument counts, not just bare words: a quoted option value
    # (`git -C "a b" commit`) is a string node, and dropping it made `-C`
    # consume the subcommand as its value.
    words = _ts_command_words(cmd_node)
    i = 0
    while i < len(words):
        word = words[i]
        if word.startswith("-"):
            # Skip the option, and its value too for value-taking options.
            i += 2 if word in _GIT_VALUE_OPTS else 1
            continue
        return word, words[i + 1 :]
    return None, []


# Options of git commit/push whose value is the next word, so that
# ``git commit -m --help`` is still a commit.
_COMMIT_VALUE_OPTS = frozenset(
    {"-m", "--message", "-F", "--file", "-t", "--template", "-C", "-c", "--author", "--date"}
)
_PUSH_VALUE_OPTS = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})


def _literal_words(words: list[str]) -> list[str]:
    """The words as the command receives them: tree-sitter keeps quotes and escapes."""
    literal = []
    for word in words:
        try:
            parts = shlex.split(word)
        except ValueError:
            parts = []
        literal.append(parts[0] if len(parts) == 1 else word)
    return literal


def _lands_nothing(words: list[str], push: bool = False) -> bool:
    """Whether commit/push arguments only preview or explain: a dry run or help.

    ``-n`` is ``--dry-run`` for ``git push`` but ``--no-verify`` for ``git commit``.
    """
    words = _literal_words(words)
    stops = {"--dry-run", "--help"} | (set() if push else {"--short", "--porcelain", "--long"})
    value_opts = _PUSH_VALUE_OPTS if push else _COMMIT_VALUE_OPTS
    i = 0
    while i < len(words) and words[i] != "--":
        word = words[i]
        # Git takes a unique prefix too: --dry is --dry-run.
        if len(word) >= 5 and any(stop.startswith(word) for stop in stops):
            return True
        if word.startswith("-") and not word.startswith("--"):
            for j, flag in enumerate(word[1:], start=1):
                if flag == "h" or (push and flag == "n"):
                    return True
                if "-" + flag in value_opts:
                    # A trailing value flag consumes the next word; otherwise
                    # the rest of the cluster is its attached value, not flags.
                    i += j == len(word) - 1
                    break
                if not push and flag == "S":  # optional attached signing key
                    break
        elif word in value_opts:
            i += 1
        i += 1
    return False


def _ts_commands(cmd: str) -> list:
    """Tree-sitter: the commands cmd runs, not misled by its heredocs.

    The grammar reads the script of ``bash <<'EOF'`` as text. It also ends a
    heredoc at a line that only starts with the delimiter (``<<E`` at "Every"):
    the rest of the body then counts as commands and can hide those after it.
    ``_strip_heredoc_bodies`` drops bodies and keeps a shell's script as ``$(...)``.
    """
    raw = cmd.encode()
    root = _PARSER.parse(raw).root_node
    commands = _ts_find_all(root, "command")
    if "<<" not in cmd:
        return commands
    ended_early = any(
        raw[end.end_byte : end.end_byte + 1] not in (b"", b"\n")
        for end in _ts_find_all(root, "heredoc_end")
    )
    stripped = _PARSER.parse(_strip_heredoc_bodies(cmd).encode()).root_node
    without_bodies = _ts_find_all(stripped, "command")
    if ended_early or len(without_bodies) > len(commands):
        return without_bodies
    return commands


def _ts_has_git_commit(cmd: str) -> bool:
    """Tree-sitter: True when cmd contains a git commit or git-safe-commit."""
    for cmd_node in _ts_commands(cmd):
        name_nodes = [c for c in cmd_node.children if c.type == "command_name"]
        if not name_nodes:
            continue
        name = name_nodes[0].text.decode()
        if name == "git-safe-commit":
            if not _lands_nothing(_ts_command_words(cmd_node)):
                return True
        elif name == "git":
            subcommand, rest = _ts_git_subcommand(cmd_node)
            if subcommand == "commit" and not _lands_nothing(rest):
                return True
    return False


def _ts_git_pushes(cmd: str) -> list[list[str]]:
    """Tree-sitter: the arguments of each real ``git push`` in cmd."""
    pushes = []
    for cmd_node in _ts_commands(cmd):
        name_nodes = [c for c in cmd_node.children if c.type == "command_name"]
        if not name_nodes:
            continue
        name = name_nodes[0].text.decode()
        if name != "git":
            continue
        subcommand, rest = _ts_git_subcommand(cmd_node)
        if subcommand == "push" and not _lands_nothing(rest, push=True):
            pushes.append(rest)
    return pushes


_PR_PREVIEW = {"--dry-run", "--help", "-h"}


def _ts_has_gh_pr_create(cmd: str) -> bool:
    """Tree-sitter: True when cmd runs ``gh pr create`` for real."""
    for cmd_node in _ts_commands(cmd):
        if _segment_runs_pr_create(cmd_node.text.decode(errors="replace")):
            return True
    return False


# ---------------------------------------------------------------------------
# Regex fallbacks (used when tree-sitter is unavailable)
# ---------------------------------------------------------------------------

# cat > file <<, cat >> file <<, tee file <<, tee -a file <<
# Also handles `cat <<'EOF' > file` ordering.
# Group 1: optional quote, Group 2: path (no quotes/redirects/pipes).
# The cat patterns use two forms: one for paths without spaces (fast path),
# and one using .*? up to a terminator for paths that may include shell
# expansions like $(date +%Y-%m-%d) which contain spaces.
_HEREDOC_WRITE_RES = (
    # cat >> path << or cat > path <<  (unquoted paths without spaces)
    re.compile(r"\bcat[ \t]*>>?[ \t]*(['\"]?)([^\s'\"<>|;&]+)\1[ \t]*<<"),
    # cat > "quoted path with spaces" << (double or single quoted paths)
    re.compile(r'\bcat[ \t]*>>?[ \t]*(["\'])([^"\']*?)\1[ \t]*<<'),
    # cat >> "path with $(date) expansion" << (paths ending with known ext)
    re.compile(r"\bcat[ \t]*>>?[ \t]*(.*?\.(?:md|txt|py|sh|json|yaml|toml))[ \t]+<<"),
    # cat << 'EOF' >> path  (heredoc then redirect)
    re.compile(r"\bcat[ \t]+<<-?[ \t]*['\"]?\w+['\"]?[ \t]*>>?[ \t]*(['\"]?)([^\s'\"<>|;&]+)\1"),
    re.compile(r"\bcat[ \t]+<<-?[ \t]*['\"]?\w+['\"]?[ \t]*>>?[ \t]*(['\"])([^\n]*?)\1"),
    re.compile(r"\btee[ \t]+(?:-a[ \t]+)?(['\"]?)([^\s'\"<>|;&-][^\s'\"<>|;&]*)\1[ \t]*<<"),
    re.compile(r"\btee[ \t]+(?:-a[ \t]+)?(['\"])([^\n]*?)\1[ \t]*<<"),
)

# Optional git global options before the subcommand. Value-taking options
# (-C <path>, -c <name>=<val>, --git-dir <dir>, ...) consume their following
# token; other options are bare flags. Anchoring on the subcommand keeps
# `git log commit` / `git log --grep push` from matching as commit/push.
_GIT_VALUE_OPTS_RE = r"(?:-C|-c|--git-dir|--work-tree|--namespace|--exec-path)"
_GIT_OPTS = rf"(?:\s+{_GIT_VALUE_OPTS_RE}\s+\S+|\s+-{{1,2}}[A-Za-z][\w-]*(?:=\S+)?)*"
_COMMIT_CMD_RE = re.compile(rf"\bgit{_GIT_OPTS}\s+commit\b|\bgit-safe-commit\b")
_PUSH_CMD_RE = re.compile(rf"\bgit{_GIT_OPTS}\s+push\b")
# Command-position variant for the no-tree-sitter fallback: `grep "git commit"` is no commit.
# Command position = line start, after a separator/grouping char, or after a
# compound keyword; env assignments and common wrappers may precede the command.
_CMD_WRAPPERS = r"(?:(?:sudo|time|nice|env|command|exec)\s+|timeout\s+(?:-\S+\s+)*\d\S*\s+)*"
# Compound keywords count only at command position themselves (`echo then
# git commit` is an argument). Match against _mask_quoted(cmd) so separators
# and keywords inside quoted arguments are not command position.
_CMD_POS = (
    r"(?:^|[;&|(\n{!])\s*(?:(?:if|while|until|then|do|else|elif)\s+)*"
    r"""(?:\w+=(?:"[^"]*"|'[^']*'|[^\s"'])*\s+)*""" + _CMD_WRAPPERS
)
_COMMIT_AT_CMD_POS_RE = re.compile(_CMD_POS + rf"(?:git{_GIT_OPTS}\s+commit\b|git-safe-commit\b)")


def _comment_end(cmd: str, i: int, in_backticks: bool) -> int:
    """Index where the comment starting at ``cmd[i]`` ends: the newline or the end.

    Bash finds the closing backtick of `` `...` `` before it reads the body, so
    inside backticks an unescaped one ends the comment too.
    """
    while i < len(cmd) and cmd[i] != "\n":
        if in_backticks:
            if cmd[i] == "`":
                break
            if cmd[i] == "\\" and cmd[i + 1 : i + 2] not in ("", "\n"):
                i += 1
        i += 1
    return i


def _mask_quoted_with_status(cmd: str) -> tuple[str, bool]:
    """Like :func:`_mask_quoted`, also returning whether a quote stayed open.

    Shell ``#`` comments (at word start, outside quotes) are masked to the end
    of the line so apostrophes or quotes inside comments do not open a string.
    """
    out: list[str] = []
    quote: str | None = None
    # Last unquoted character as the shell sees it: an escaped space is part of a
    # word, and `\<newline>` is removed, so `a\<newline>#b` is one word.
    prev = "\n"
    # A substitution closes a word, unlike a subshell's closing operator.
    word_parens: list[bool] = []
    parameter_parens: list[int] = []
    # Inside `...`: the surrounding context, restored at the closing backtick.
    outside_backticks: tuple[list[bool], list[int]] | None = None
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote is None:
            # "{" does not start a word: `${#files[@]}` is a length, not a comment.
            in_parameter = bool(parameter_parens) and len(word_parens) <= parameter_parens[-1]
            if ch == "#" and prev in " \t\n;|&()" and not in_parameter:
                end = _comment_end(cmd, i, outside_backticks is not None)
                out.extend(ch + "x" * (end - i - 1))
                i = end
                continue
            out.append(ch)
            if ch == "`":
                if outside_backticks is None:
                    outside_backticks = (word_parens, parameter_parens)
                    word_parens, parameter_parens = [], []
                    prev = "\n"
                else:
                    word_parens, parameter_parens = outside_backticks
                    outside_backticks = None
                    prev = "x"
                i += 1
                continue
            if ch == "{" and prev == "$":
                # Spaces in ${x:- #} do not start a shell comment. A nested
                # command substitution can still contain real comments.
                parameter_parens.append(len(word_parens))
            elif ch == "}" and parameter_parens and in_parameter:
                parameter_parens.pop()
            if ch == "(" and (not in_parameter or prev in "$<>"):
                word_parens.append(prev in "$<>@!?+*")
            if ch == ")" and word_parens and not in_parameter and word_parens.pop():
                prev = "x"
            elif ch != "\\":
                prev = ch
            if ch == "\\" and i + 1 < len(cmd):
                # an escaped `;`/`|` is not a separator; `\<newline>` is a line
                # continuation, i.e. plain whitespace (neither separator nor argument).
                if cmd[i + 1] == "\n":
                    out[-1] = " "
                    out.append(" ")
                else:
                    out.append("x")
                    prev = "x"
                i += 1
            elif ch in "'\"":
                quote = ch
        elif ch == quote:
            out.append(ch)
            quote = None
        elif quote == '"' and cmd.startswith("$(", i):
            # `"$(git commit ...)"` runs the commit: keep the substitution
            # verbatim up to its matching `)` (unterminated: to the end).
            out.append("$")
            i += 1
            depth = 0
            while i < len(cmd):
                depth += (cmd[i] == "(") - (cmd[i] == ")")
                out.append(cmd[i])
                i += 1
                if depth == 0:
                    break
            continue
        else:
            if ch == "\\" and quote == '"' and i + 1 < len(cmd):
                out.append("x")
                i += 1
            out.append("x")
        i += 1
    return "".join(out), quote is not None


def _mask_quoted(cmd: str) -> str:
    """Replace the contents of quoted spans with ``x``, keeping the quotes.

    Length and unquoted text are preserved, so a ``;``, ``|`` or keyword inside
    ``"..."``/``'...'`` can no longer look like command position, and a quoted
    value with spaces becomes one ``\\S+`` token. Backslash-escaped characters are masked
    too (outside single quotes); an unterminated quote masks to the end. A
    ``$(...)`` inside double quotes is kept verbatim: it executes.
    """
    return _mask_quoted_with_status(cmd)[0]


# Commands that consume a here-document as data rather than executing it as a
# shell script. Any command not in this set (and not a syntax-only shell like
# ``bash -n``) keeps its body so unlisted execution forms never lose a write.
_DATA_HEREDOC_COMMANDS = frozenset(
    {
        "cat",
        "tee",
        "gh",
        "git",
        "echo",
        "printf",
        "wc",
        "sort",
        "grep",
        "rg",
        "jq",
        "head",
        "tail",
        "tr",
        "cut",
        "diff",
        "patch",
        "base64",
        "md5sum",
        "sha256sum",
    }
)

# Commands that only inspect or manage a written file without executing it.
_DATA_FILE_READERS = frozenset(
    {
        "cat",
        "wc",
        "head",
        "tail",
        "grep",
        "rg",
        "chmod",
        "git",
        "echo",
        "printf",
        "ls",
        "stat",
        "file",
        "diff",
        "sort",
        "uniq",
        "tr",
        "cut",
        "tee",
        "mv",
        "cp",
        "rm",
    }
)


def _is_syntax_only_shell(words: list[str]) -> bool:
    """True when *words* is a shell invoked with ``-n`` or ``-o noexec``."""
    if not words:
        return False
    name = words[0].rsplit("/", 1)[-1]
    if name not in _SHELLS:
        return False
    options: list[str] = []
    for word in words[1:]:
        if not word.startswith("-") or word == "--":
            break
        options.append(word)
    if any(not opt.startswith("--") and "n" in opt[1:] for opt in options):
        return True
    return any(words[i : i + 2] == ["-o", "noexec"] for i in range(len(words)))


def _unclosed_cmd_sub_index(masked: str) -> int | None:
    """Return the index of the innermost unclosed ``$(`` in *masked*, or None."""
    stack: list[int] = []
    i = 0
    while i < len(masked):
        if masked.startswith("$(", i):
            stack.append(i)
            i += 2
            continue
        if masked[i] == ")" and stack:
            stack.pop()
        i += 1
    return stack[-1] if stack else None


def _literal_python_body(body: str) -> bool:
    """Only a literal-only Python program is clearly data, never arbitrary code."""
    try:
        for statement in ast.parse(body).body:
            if isinstance(statement, ast.Assign):
                if not all(isinstance(target, ast.Name) for target in statement.targets):
                    return False
                value = statement.value
            elif isinstance(statement, ast.Expr):
                value = statement.value
            else:
                return False
            ast.literal_eval(value)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return False
    return True


def _all_segments_are_data(command: str, body: str | None = None) -> bool:
    """True when every non-empty segment in *command* is a known data command."""
    segments = [seg for seg in _split_shell_segments(command) if seg.strip()]
    if not segments:
        return False
    for segment in segments:
        words = _command_words(segment, keep_interpreter=True)
        if not words:
            # Before an open substitution, BODY= (or BODY=") only captures data.
            tokens = _shell_tokens(segment)
            if tokens and all(re.match(r"^\w+=", token) for token in tokens):
                continue
            return False
        name = words[0].rsplit("/", 1)[-1]
        if (
            name in ("python", "python3")
            and words[1:] in ([], ["-"])
            and body is not None
            and _literal_python_body(body)
        ):
            continue
        if name in _DATA_HEREDOC_COMMANDS:
            continue
        if _is_syntax_only_shell(words):
            continue
        return False
    return True


def _is_clearly_data_consumer(before: str, pipeline: str, body: str) -> bool:
    """True only when the command taking the heredoc is clearly a data consumer.

    Inverts the default: instead of trying to enumerate every way a shell can
    run a heredoc body, we drop a body only when every command in the pipeline
    (and any enclosing command substitution) is a known data reader/writer or a
    syntax-only shell. Unrecognized forms keep their body.
    """
    masked_before = _mask_quoted(before)
    if "`" in masked_before:
        return False
    sub_idx = _unclosed_cmd_sub_index(masked_before)
    if sub_idx is not None:
        outer = before[:sub_idx]
        inner = before[sub_idx + 2 :]
        return _all_segments_are_data(outer) and _all_segments_are_data(f"{inner} {pipeline}", body)
    return _all_segments_are_data(f"{before} {pipeline}", body)


def _drop_unrun_heredoc_bodies(cmd: str) -> str:
    """Drop the lines of here-documents that are clearly data, keeping ``<<EOF`` and ``EOF``.

    A comment or a script that is only being written can contain a line such as
    ``cat > notes.md <<X``, which writes nothing. Only bodies whose consumer is
    clearly a data command (and whose written path is not executed later) are
    dropped; everything else is kept so unlisted execution forms never lose a
    write.

    Unlike ``_strip_heredoc_bodies`` this looks inside double quotes, where
    ``--body "$(cat <<'EOF'`` has its body. A ``<<word`` in quotes or a
    comment, or without a closing line, is text.
    """
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        if "<<" not in line and not line.endswith("\\"):
            continue
        # Quoted text and comments are masked and continued lines joined, going by
        # all the lines so far.
        masked = _mask_quoted("\n".join(out))
        # A command goes on after a backslash at the line's end, and a body starts
        # after the whole command.
        while masked.endswith("\\") and i < len(lines):
            line = out[-1] = line[:-1] + lines[i]
            i += 1
            masked = _mask_quoted("\n".join(out))
        start = len(masked) - len(line)
        for m in _HEREDOC_OP_RE.finditer(line):
            if masked[start + m.start()] != "<" or line[: m.start()].endswith(
                "<"
            ):  # <<< is a here-string
                continue
            opened = masked[: start + m.start()]
            if opened.rfind("((") > opened.rfind("))"):  # a left shift: $((1<<2))
                continue
            word = next(g for g in (m.group(2), m.group(3), m.group(5)) if g is not None)
            end = i
            while end < len(lines):
                if (lines[end].lstrip("\t") if m.group(1) else lines[end]) == word:
                    break
                end += 1
            else:
                continue
            body = "\n".join(lines[i:end])
            before = _split_shell_segments("\n".join(out)[: start + m.start()])[-1]
            after = _HEREDOC_OP_RE.sub(" ", line[m.end() :])
            # A runnable shell in the pipeline may consume this body. Also keep
            # scripts written here and executed later in this command.
            pipeline_stop = re.search(r";|&&|\|\|", _mask_quoted(after))
            pipeline = after[: pipeline_stop.start() if pipeline_stop else len(after)]
            later = line[m.end() :] + "\n" + "\n".join(lines[end + 1 :])
            # Associate this body with its own command, not other writes on the
            # same line. Preserve quotes in the redirect's target.
            suffix = line[m.end() :]
            stop = re.search(r";|&&|\|\|", _mask_quoted(suffix))
            header = (
                _split_shell_segments(line[: m.start()])[-1]
                + m.group()
                + suffix[: stop.start() if stop else len(suffix)]
            )
            unquoted = m.group(5) is not None and not m.group(4)
            if not _is_clearly_data_consumer(before, pipeline, body) or _written_script_may_run(
                header, later
            ):
                if unquoted:
                    # An unquoted outer heredoc expands ``$(...)`` before the
                    # consumer runs, even inside inner quoted heredocs. Keep the
                    # body verbatim so nested substitutions are not stripped.
                    out.append(body)
                else:
                    out.append(_drop_unrun_heredoc_bodies(body))
            elif unquoted:
                out.extend(f"$({sub})" for sub in _command_substitutions(body, heredoc=True))
            out.append(lines[end])
            i = end + 1
    return "\n".join(out)


def _segment_mentions_path(segment: str, paths: set[str]) -> bool:
    """True if any token or redirect target in *segment* normalizes to *paths*."""
    # Preserve quoted/escaped path words, also inside opaque substitutions.
    parts = [segment]
    while parts:
        part = parts.pop()
        if any(os.path.normpath(word) in paths for word in _shell_tokens(part)):
            return True
        parts.extend(_command_substitutions(part))
    # Keep the conservative scan for other embedded mentions of simple paths.
    for tok in re.findall(r"[^\s<>&|;()'\"`]+", segment):
        if os.path.normpath(tok) in paths:
            return True
    return False


def _reader_copy_paths(segment: str, words: list[str]) -> set[str]:
    """Destinations of a cat/tee reading a known script (including redirects)."""
    if not words or words[0].rsplit("/", 1)[-1] not in ("cat", "tee"):
        return set()
    paths: set[str] = set()
    # Match stdout operators on masked text, but read their quoted targets
    # from the original segment at the same offsets.
    for redirect in re.finditer(r"(?<![<>\d])(?:1)?>>?(?![>&])", _mask_quoted(segment)):
        targets = _shell_tokens(segment[redirect.end() :])
        if targets:
            paths.add(os.path.normpath(targets[0]))
    if words[0].rsplit("/", 1)[-1] == "tee":
        paths.update(
            os.path.normpath(word)
            for i, word in enumerate(words[1:], 1)
            if not word.startswith("-")
            and word not in ("<", ">", ">>", "<<", "<<-")
            and words[i - 1] not in ("<", ">", ">>", "<<", "<<-")
        )
    return paths


def _written_script_may_run(header: str, later: str) -> bool:
    """Keep a written script's body unless later references are clearly read-only."""
    paths = {os.path.normpath(path) for path in _re_heredoc_write_paths(header)}
    # The body filter must also know destinations that the AST extractor sees
    # but the legacy regex misses (quoted words and alternate redirect order).
    for segment in _split_shell_segments(header):
        paths |= _reader_copy_paths(segment, _command_words(segment, keep_interpreter=True))
    if not paths:
        return False
    # Text in another here-document is not a later invocation of this script.
    later = _strip_heredoc_bodies(later)
    if not _segment_mentions_path(later, paths):
        return False
    if any(_written_script_may_run(header, sub) for sub in _command_substitutions(later)):
        return True
    fed: str | None = None  # What `cat FILE |` hands to the next command, also through tee
    for segment, separator in _split_shell_segments_with_separators(later):
        words = _command_words(segment, keep_interpreter=True)
        name = words[0].rsplit("/", 1)[-1] if words else ""
        piped, fed = fed, None
        if name == "cat" and separator == "|" and not _reader_copy_paths(segment, words):
            fed = next((word for word in words[1:] if os.path.normpath(word) in paths), None)
        if piped and os.path.normpath(piped) in paths:
            # A piped script is safe only if the consumer is a known reader or
            # syntax-only shell.
            name = words[0].rsplit("/", 1)[-1] if words else ""
            if name in _SHELLS:
                if _shell_reads_stdin(segment):
                    return True
            elif name not in _DATA_FILE_READERS:
                return True
            paths |= _reader_copy_paths(segment, words)
            if separator == "|" and (name == "tee" or (name == "cat" and words[1:] in ([], ["-"]))):
                fed = piped
        if not _segment_mentions_path(segment, paths):
            continue
        if not words:
            return True
        name = words[0].rsplit("/", 1)[-1]
        if name in _DATA_FILE_READERS:
            paths |= _reader_copy_paths(segment, words)
            sources = {os.path.normpath(word) for word in words[1:-1]} & paths
            if name in ("cp", "mv") and sources:  # The copy may run instead.
                paths.add(os.path.normpath(words[-1]))
                paths |= {
                    os.path.normpath(os.path.join(words[-1], os.path.basename(source)))
                    for source in sources
                }
            continue
        if _is_syntax_only_shell(words):
            continue
        if name in _SHELLS:
            script_words = _command_words(segment)
            options = words[1 : len(words) - len(script_words)]
            if script_words and any(
                opt.startswith("-") and not opt.startswith("--") and "c" in opt for opt in options
            ):
                if _written_script_may_run(header, script_words[0]):
                    return True
                continue
            # Shell with a different script operand (e.g. ``bash c.sh < a.sh``)
            # does not execute ``a.sh``; ``bash < a.sh`` reads stdin and does.
            if (
                not _shell_reads_stdin(segment)
                and script_words
                and os.path.normpath(script_words[0]) not in paths
            ):
                continue
            return True
        return True
    return False


def _re_heredoc_write_paths(cmd: str) -> list[str]:
    """Regex fallback: paths written via heredoc."""
    paths: list[str] = []
    for pattern in _HEREDOC_WRITE_RES:
        for m in pattern.finditer(cmd):
            # Patterns with 2 groups: group(1)=quote, group(2)=path.
            # Patterns with 1 group: group(1)=path directly.
            try:
                path = m.group(2).strip()
            except IndexError:
                path = m.group(1).strip()
            if path and path not in paths:
                paths.append(path)
    return paths


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _filter_paths(raw: list[str]) -> list[str]:
    """Drop device/proc paths; deduplicate. Callers apply any further exclusions."""
    out: list[str] = []
    for path in raw:
        if not path:
            continue
        if path.startswith("/dev/") or path.startswith("/proc/"):
            continue
        if path not in out:
            out.append(path)
    return out


def non_scratch_heredoc_write_paths(cmd: str) -> list[str]:
    """Return non-scratch file paths written via heredoc in a Bash command.

    Excludes /dev/* and /tmp scratch (except /tmp/worktrees/, where real
    feature work happens). Journal paths are returned too; callers route them.
    """
    found = [
        path
        for path in bash_heredoc_write_paths(cmd)
        if not path.startswith("/dev/")
        and not path.startswith("/proc/")
        and not (path.startswith("/tmp/") and not path.startswith("/tmp/worktrees/"))
    ]
    # Deterministic order independent of the extractor (tree-sitter vs regex):
    # order by first appearance in the command.
    return sorted(found, key=cmd.find)


def heredoc_write_offset(cmd: str, path: str) -> int:
    """Offset of the redirect that writes *path* in a heredoc command, or -1.

    The first verbatim occurrence of a path is not necessarily the redirect:
    ``echo journal/a.md > /dev/null; cd sub && cat > journal/a.md <<EOF``
    mentions it in an earlier statement that also redirects. Only an occurrence
    that is the redirect's *target* (immediately after ``>``/``>>``, or a
    ``tee`` argument) is the write, so a ``cd`` between the earlier mention and
    the write still applies.
    """
    start = 0
    while True:
        i = cmd.find(path, start)
        if i < 0:
            return -1
        prefix = cmd[:i]
        stmt_start = max(prefix.rfind(c) for c in ";&|\n") + 1
        stmt = prefix[stmt_start:]
        if re.search(r">\s*[\"']?$", prefix) or re.match(rf"\s*{_CMD_WRAPPERS}tee\b", stmt):
            return i
        start = i + len(path)


def bash_heredoc_write_paths(cmd: str) -> list[str]:
    """Return file paths written via heredoc (cat/tee + <<) in a Bash command.

    Uses tree-sitter-bash when available; falls back to regex otherwise.
    When tree-sitter is available, regex runs as a supplement to catch edge cases
    where unusual path syntax (e.g. escaped ``\\$(date)``) confuses the parser.
    Excludes /dev/* and /proc/*. All other paths are returned; callers apply
    further filtering (e.g. skip /tmp/ scratch, route /journal/ separately).
    """
    cmd = _drop_unrun_heredoc_bodies(cmd)
    if _TREE_SITTER_AVAILABLE:
        raw = _ts_heredoc_write_paths(cmd)
        # Supplement with regex: tree-sitter may truncate paths that contain
        # escaped ``\$(...)`` sequences (parsed as subshells, not path text).
        for p in _re_heredoc_write_paths(cmd):
            if p not in raw:
                raw.append(p)
    else:
        raw = _re_heredoc_write_paths(cmd)
    return _filter_paths(raw)


def has_git_commit_command(cmd: str) -> bool:
    """True when *cmd* contains a ``git commit`` or ``git-safe-commit`` call.

    A dry run or ``--help`` commits nothing and does not count.
    Uses tree-sitter-bash when available; falls back to regex otherwise.
    """
    if _TREE_SITTER_AVAILABLE:
        return _ts_has_git_commit(cmd)
    masked = _mask_quoted(cmd)
    return any(
        not _lands_nothing(_words_after(cmd, m.end()))
        for m in _COMMIT_AT_CMD_POS_RE.finditer(masked)
    )


def has_git_push_command(cmd: str) -> bool:
    """True when *cmd* contains a ``git push`` call.

    A dry run or ``--help`` pushes nothing and does not count.
    Uses tree-sitter-bash when available; falls back to regex otherwise.
    """
    return bool(_git_pushes(cmd))


def git_push_destination(cmd: str) -> str | None:
    """The remote or URL that the only ``git push`` in *cmd* names.

    Empty when it names none (git's default applies); None when it cannot be
    told: hidden by a variable, given as ``--repo``, with several pushes, or
    without tree-sitter (the regex fallback takes ``2>&1`` for an argument).
    """
    pushes = _ts_git_pushes(cmd) if _TREE_SITTER_AVAILABLE else []
    if len(pushes) != 1:
        return None
    flags, operands = _push_arguments(pushes[0])
    if any(flag.startswith("--repo") for flag in flags):
        return None
    if not operands:
        return ""
    return None if "$" in operands[0] or "`" in operands[0] else operands[0]


def _push_arguments(words: list[str]) -> tuple[list[str], list[str]]:
    """Split ``git push`` arguments into flags (without values) and operands.

    Clusters are taken apart: ``-qo ci.skip`` gives ``-q`` and ``-o``.
    """
    flags: list[str] = []
    operands: list[str] = []
    rest = iter(_literal_words(words))
    for word in rest:
        if word == "--":
            operands.extend(rest)
        elif not word.startswith("-"):
            operands.append(word)
        elif word.startswith("--"):
            flags.append(word.split("=", 1)[0])
            if word in _PUSH_VALUE_OPTS:
                next(rest, None)
        else:
            cluster, option, value = word[1:].partition("o")  # -o takes a value
            flags.extend(f"-{flag}" for flag in cluster + option)
            if option and not value:
                next(rest, None)
    return flags, operands


# Flags that leave a push a plain branch update. Any other flag (``--tags``,
# ``-d``, an abbreviation such as ``--del``) may push something else.
_PUSH_BRANCH_FLAGS = frozenset(
    {
        "--quiet",
        "--verbose",
        "--progress",
        "--no-progress",
        "--porcelain",
        "--force",
        "--force-with-lease",
        "--force-if-includes",
        "--set-upstream",
        "--verify",
        "--no-verify",
        "--thin",
        "--no-thin",
        "--atomic",
        "--no-atomic",
        "--signed",
        "--no-signed",
        "--no-follow-tags",
        "--ipv4",
        "--ipv6",
        *("-q", "-v", "-f", "-u", "-4", "-6"),
    }
)


def git_push_refspecs(cmd: str) -> list[str] | None:
    """The refspecs the only ``git push`` in *cmd* names after its destination.

    None when it cannot be told, or when the push is no plain branch update:
    tags, deletions, mirrors and ``refs/...`` targets (Gerrit's ``refs/for``)
    leave no ``refs/remotes`` reflog entry to pair with.
    """
    pushes = _ts_git_pushes(cmd) if _TREE_SITTER_AVAILABLE else []
    if len(pushes) != 1:
        return None
    flags, operands = _push_arguments(pushes[0])
    if not _PUSH_BRANCH_FLAGS.union(_PUSH_VALUE_OPTS).issuperset(flags):
        return None
    specs = operands[1:]  # the first operand is the destination
    for spec in specs:
        dst = spec.lstrip("+").split(":", 1)[-1]
        if not spec.lstrip("+").split(":", 1)[0] or (
            dst.startswith("refs/") and not dst.startswith("refs/heads/")
        ):
            return None  # `:branch` deletes it
    return specs


def _git_pushes(cmd: str) -> list[list[str]]:
    if _TREE_SITTER_AVAILABLE:
        return _ts_git_pushes(cmd)
    pushes = [_words_after(cmd, m.end()) for m in _PUSH_CMD_RE.finditer(_mask_quoted(cmd))]
    return [words for words in pushes if not _lands_nothing(words, push=True)]


def _words_after(cmd: str, start: int) -> list[str]:
    """Words from ``start`` to the end of that simple command (regex fallback)."""
    # The segment tokenizer strips comments before preview flags are examined.
    segment = _split_shell_segments(cmd[start:])[0]
    masked = re.split(r"[;&|\n)]", _mask_quoted(segment), maxsplit=1)[0]
    # Use masked spans to keep quoted spaces/operators inside one word, but
    # retain the spelling so preview checks can remove quotes and escapes.
    return [segment[m.start() : m.end()] for m in re.finditer(r"\S+", masked)]


def runs_pr_create(cmd: str) -> bool:
    """True when *cmd* runs ``gh pr create`` or ``safe-pr-create.sh`` anywhere.

    Unlike :func:`has_pr_create_command` it does not ask whether the output can
    be trusted to name the new PR, so later steps (``&& gh pr checks``) are fine.
    Uses tree-sitter-bash when available; falls back to regex otherwise.
    """
    if has_pr_create_command(cmd):
        return True
    if _TREE_SITTER_AVAILABLE:
        return _ts_has_gh_pr_create(cmd)
    stripped = _strip_heredoc_bodies(cmd)
    return any(
        _segment_runs_pr_create(segment) for segment in _split_shell_segments(stripped)
    ) or any(runs_pr_create(body) for body in _command_substitutions(stripped))


def _segment_runs_pr_create(segment: str) -> bool:
    # Reuse the shell tokenizer's wrapper/assignment handling in both modes.
    # Keep interpreters: `python gh pr create` is not a gh invocation.
    words = _command_words(segment, keep_interpreter=True)
    if not words:
        return False
    name = words[0].rsplit("/", 1)[-1]
    if name in _SHELLS:
        script = _command_words(segment)
        if not script:
            return False
        prefix = words[1 : len(words) - len(script)]
        if any(opt.startswith("-") and not opt.startswith("--") and "c" in opt for opt in prefix):
            return runs_pr_create(script[0])  # the literal script supplied to -c
        if script[0].rsplit("/", 1)[-1] != _PR_CREATE_WRAPPER:
            return False
        words, name = script, _PR_CREATE_WRAPPER
    if name == "gh" and words[1:3] == ["pr", "create"]:
        return _pr_create_lands(words[3:])
    if name == _PR_CREATE_WRAPPER:
        return _pr_create_lands(words[1:])
    return False


def _pr_create_lands(words: list[str]) -> bool:
    """Reject preview flags, but not preview-looking option values."""
    args = iter(words)
    value_opts = {
        "-a",
        "--assignee",
        "-B",
        "--base",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-H",
        "--head",
        "-l",
        "--label",
        "-m",
        "--milestone",
        "-p",
        "--project",
        "-r",
        "--reviewer",
        "-T",
        "--template",
        "-t",
        "--title",
        "-R",
        "--repo",
    }
    for arg in args:
        if arg == "--":
            break
        if arg in value_opts:
            next(args, None)
        elif arg in _PR_PREVIEW:
            return False
    return True


_GIT_C_RE = re.compile(r"""\bgit\s+-C\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s;&|]+))""")
_CD_RE = re.compile(r"""(?:^|[;&|(\n])\s*cd\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s;&|)]+))""")


def _first_group(m: re.Match[str]) -> str:
    return next(g for g in m.groups() if g is not None)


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
    closed = [(a, b) for a, b in _subshell_spans(cmd) if b < end]
    steps = [
        m
        for m in _CD_RE.finditer(cmd, 0, end)
        # The cd itself must sit inside the subshell: in ``cd $(pwd)`` the span
        # is only the cd's argument.
        if not any(a <= m.start() and m.end() <= b for a, b in closed)
    ]
    here = cwd
    unknown = False
    for m in steps:
        step = os.path.expanduser(_first_group(m))
        if m.group(2) is None and ("$" in step or "`" in step):
            here, unknown = None, True
            continue
        if unknown and not os.path.isabs(step):
            continue
        unknown = False
        here = (
            step if os.path.isabs(step) or not here else os.path.normpath(os.path.join(here, step))
        )
    return here


def command_repo_dir(cmd: str, cwd: str | None = None) -> str | None:
    """Directory a command's ``git commit``/``git push`` runs in.

    Starts at ``cwd`` and applies each ``cd <dir>`` before the git call, then
    the call's own ``git -C <dir>``, so relative steps resolve as the shell
    would. Returns a local directory (not a remote slug); callers resolve the
    remote if they need one.
    """
    git = _COMMIT_CMD_RE.search(cmd) or _PUSH_CMD_RE.search(cmd)
    end = git.end() if git else len(cmd)
    line_start = cmd.rfind("\n", 0, git.start()) + 1 if git else 0
    stmt_start = max(cmd.rfind(c, line_start, end) for c in ";&|") + 1
    explicit = _GIT_C_RE.search(cmd, max(stmt_start, line_start), end)
    here = shell_cwd_at(cmd, cwd, git.start() if git else end)
    if not explicit:
        return here
    step = os.path.expanduser(_first_group(explicit))
    if explicit.group(2) is None and ("$" in step or "`" in step):
        return None  # an unexpanded -C target (``git -C "$REPO"``) is unknown too
    if here is None and shell_cwd_at(cmd, "/", git.start() if git else end) is None:
        # An unknown ``cd`` (``cd $VAR``) left the directory unresolvable, so a
        # relative ``-C`` has no base; keep it unknown, not a bare relative path.
        # (Probing from a real base tells this apart from "no cwd supplied".)
        return step if os.path.isabs(step) else None
    return step if os.path.isabs(step) or not here else os.path.normpath(os.path.join(here, step))


# ---------------------------------------------------------------------------
# Shell tokenization, heredoc stripping, and gh api parsing
# ---------------------------------------------------------------------------

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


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
    return [segment for segment, _ in _split_shell_segments_with_separators(cmd)]


def _split_shell_segments_with_separators(cmd: str) -> list[tuple[str, str]]:
    """As above, also retaining the operator after each command segment."""
    segments: list[tuple[str, str]] = []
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
                separator = c
                if c in "|&" and cmd[i + 1 : i + 2] == c:
                    separator += c
                    i += 1
                segments.append(("".join(buf), separator))
                buf = []
        else:
            buf.append(c)
        i += 1
    segments.append(("".join(buf), ""))
    return segments


def _command_substitutions(cmd: str, *, heredoc: bool = False) -> list[str]:
    """Bodies of executed substitutions, without their source positions."""
    return [body for _, body in _command_substitution_positions(cmd, heredoc=heredoc)]


def _command_substitution_positions(cmd: str, *, heredoc: bool = False) -> list[tuple[int, str]]:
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
    bodies: list[tuple[int, str]] = []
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
                bodies.append((i, cmd[i + offset : body_end]))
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
            bodies.append((i, cmd[i + 2 : body_end]))
            i = end
            continue
        elif c == "`":
            end = _subst_end(cmd, i)
            body_end = end - 1 if cmd[end - 1 : end] == "`" else end
            bodies.append((i, cmd[i + 1 : body_end]))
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


def _is_redirect_amp(tokens: list[str], i: int) -> bool:
    """A lone ``&`` in ``2>&1``/``>&2`` (after ``>``/``<``) or ``&>file`` is not a background."""
    return tokens[i] == "&" and (
        tokens[i - 1].endswith((">", "<"))
        or (i + 1 < len(tokens) and tokens[i + 1].startswith(">"))
    )


_PR_CREATE_WRAPPER = "safe-pr-create.sh"
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# git subcommands that report refs and paths, never a line that is only a PR URL.
_GIT_NO_URL_LINE = frozenset(
    {"add", "branch", "checkout", "commit", "fetch", "push", "rebase", "rm", "status"}
)
# ...unless an option runs a command or prints text of the caller's choice.
_GIT_ARBITRARY_OUTPUT = ("--exec", "--format", "--receive-pack", "--upload-pack")
# Pipes that only trim the creation output (`... 2>&1 | tail -3`).
_OUTPUT_TRIMMERS = ("tail", "head", "cat")
_TRIMMER_VALUE_OPTS = {
    "head": frozenset({"-n", "--lines", "-c", "--bytes"}),
    "tail": frozenset({"-n", "--lines", "-c", "--bytes", "-s", "--sleep-interval", "--pid"}),
    "cat": frozenset(),
}
_CMD_BOUNDARIES = ("", ";", "&", "&&", "||", "|", ")")
# Output redirections (`2>/dev/null`, `>>log`, `2>`) leave the trimmer reading stdin.
_OUTPUT_REDIRECT = re.compile(r"^\d*>>?(.*)$")


def _trimmer_uses_stdin_only(trimmer: str, args: list[str]) -> bool:
    """True when an output trimmer reads only stdin (no file operands)."""
    # Any input redirection, even glued to another token, replaces stdin.
    if any("<" in arg for arg in args):
        return False
    value_opts = _TRIMMER_VALUE_OPTS.get(trimmer, frozenset())
    i = 0
    end_of_opts = False
    while i < len(args):
        arg = args[i]
        if end_of_opts:
            if arg != "-":
                return False
            i += 1
            continue
        if arg == "--":
            end_of_opts = True
            i += 1
            continue
        redirect = _OUTPUT_REDIRECT.match(arg)
        if redirect:
            # `2> file` carries its target in the next token.
            i += 1 if redirect.group(1) else 2
            continue
        if arg in value_opts:
            if i + 1 >= len(args):
                return False
            i += 2
            continue
        if arg == "-" or arg.startswith("-"):
            i += 1
            continue
        return False
    return True


def _join_lines(command: str) -> str:
    """Join backslash-newlines and drop comments, both only where bash does.

    shlex's own comment handling also eats the newline that ends the comment,
    which would turn the next command into arguments of the one before it.
    """
    out: list[str] = []
    quote = ""
    in_backticks = False
    i = 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            if command[i + 1 : i + 2] != "\n":
                out.append(command[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "`":
            in_backticks = not in_backticks
        elif ch == "#" and (
            not out or out[-1] in tuple(" \t\r\n;&|()<>") or (in_backticks and out[-1] == "`")
        ):
            i = _comment_end(command, i, in_backticks)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _raw_tokens(command: str) -> list[str]:
    """Tokens with quotes and backslashes kept, to tell a quoted ``'>f'`` from a redirect."""
    try:
        lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|()\n")
        lexer.commenters = ""
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return []


def _has_substitution(token: str) -> bool:
    """A substitution runs a command of its own, which can write to stderr."""
    return "$(" in token or "`" in token


def _is_arbitrary_output_option(arg: str) -> bool:
    """True for these options and every abbreviation git accepts (``--form=...``)."""
    name = arg.split("=", 1)[0]
    return len(name) > 2 and any(opt.startswith(name) for opt in _GIT_ARBITRARY_OUTPUT)


def _is_silent_step(step: list[str]) -> bool:
    """True when one simple command cannot print a line that is only a PR URL."""
    if any(
        token.strip("\n") in ("|", "&", "|&") and not _is_redirect_amp(step, i)
        for i, token in enumerate(step)
    ) or any(token in ("(", ")") or _paren_delta(token) for token in step):
        return False
    if any(_has_substitution(token) for token in step):
        return False
    while step and _ASSIGNMENT.match(step[0]):
        if step[0].startswith("GIT_"):
            return False  # GIT_SSH_COMMAND and others name a program to run
        step = step[1:]
    if not step or step == ["true"]:
        return True
    if step[0] == "cd":
        return len(step) == 2
    if step[0] != "git":
        return False
    args = step[1:]
    while len(args) > 2 and args[0] == "-C":
        args = args[2:]
    if args == ["remote", "-v"]:  # "name<TAB>url (fetch)"; get-url prints a bare URL
        return True
    if args[:1] == ["rebase"] and any(arg.startswith("-") for arg in args):
        return False  # -x/--exec, also clustered as -fx, runs a command
    return (
        bool(args)
        and args[0] in _GIT_NO_URL_LINE
        and not any(_is_arbitrary_output_option(arg) for arg in args[1:])
    )


def _only_silent_steps(prefix: list[str]) -> bool:
    """True when everything before the create is a silent step that lets it run.

    ``STEP || create`` is refused: the create runs only when STEP fails, so a
    successful command with no output would not show that it ran.
    """
    if not prefix:
        return True
    if prefix[-1].strip("\n") not in ("", ";", "&&"):
        return False
    step: list[str] = []
    for token in prefix:
        if token.strip("\n") in ("", ";", "&&", "||"):
            if not _is_silent_step(step):
                return False
            step = []
        else:
            step.append(token)
    return True


def has_pr_create_command(command: str) -> bool:
    """Conservatively recognize ``gh pr create`` or ``safe-pr-create.sh`` as the final command.

    Heredocs and mixed-command output cannot establish which command produced
    a URL. Prefer missing ambiguous evidence to crediting a read-only lookup.
    """
    command = _join_lines(command)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.commenters = ""
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    # A real heredoc is an unquoted `<<WORD` token; `--body "$(cat <<'EOF'...)"` is one quoted token.
    if any(token.startswith("<<") for token in tokens):
        return False
    # posix=True strips quotes, so `cat '>f'` (file operand) looks like `cat >f`
    # (redirect). Judge trimmer arguments on the quote-preserving tokens.
    # If the two lexers disagree on token boundaries, positions cannot be mapped:
    # fail closed (no trimmer is credited) rather than guess.
    raw = _raw_tokens(command)
    raw_ok = len(raw) == len(tokens)
    for pos in range(len(tokens)):
        if tokens[pos].rsplit("/", 1)[-1] == "gh" and tokens[pos + 1 : pos + 3] == ["pr", "create"]:
            index, width = pos, 3
        elif tokens[pos].rsplit("/", 1)[-1] == _PR_CREATE_WRAPPER:
            # ``bash /path/safe-pr-create.sh`` starts at the interpreter.
            index = pos - 1 if pos and tokens[pos - 1].rsplit("/", 1)[-1] in ("bash", "sh") else pos
            width = pos - index + 1
        else:
            continue
        # Only silent steps (cd, assignments, git add/commit/push) may precede
        # creation. Arbitrary prior commands can print existing PR URLs into the
        # same successful result.
        # ``NAME=value`` words before the command only set its environment.
        start = index
        while (
            start
            and _ASSIGNMENT.match(tokens[start - 1])
            and not _has_substitution(tokens[start - 1])
        ):
            start -= 1
        if not _only_silent_steps(tokens[:start]):
            # Silent command prefixes such as `env` and `timeout` are part of
            # this invocation, not earlier commands that could print a URL.
            boundary = index
            while boundary and tokens[boundary - 1].strip("\n") not in _CMD_BOUNDARIES:
                boundary -= 1
            invoked = _command_words(
                shlex.join(tokens[boundary : index + width]), keep_interpreter=True
            )
            if (
                not invoked
                or invoked[0].rsplit("/", 1)[-1] != "gh"
                or invoked[1:] != ["pr", "create"]
                or any(_has_substitution(token) for token in tokens[boundary:index])
                or not _only_silent_steps(tokens[:boundary])
            ):
                continue
        end = index + width
        while end < len(tokens) and (
            _is_redirect_amp(tokens, end) or tokens[end].strip("\n") not in _CMD_BOUNDARIES
        ):
            end += 1
        cmd_end, rest = end, tokens[end:]
        if rest[:1] == ["|"] and rest[1:2] and rest[1] in _OUTPUT_TRIMMERS:
            trimmer = rest[1]
            trimmer_end = end + 2
            while (
                trimmer_end < len(tokens) and tokens[trimmer_end].strip("\n") not in _CMD_BOUNDARIES
            ):
                trimmer_end += 1  # the trimmer's own arguments
            if raw_ok and _trimmer_uses_stdin_only(trimmer, raw[end + 2 : trimmer_end]):
                rest = tokens[trimmer_end:]
        if _pr_create_lands(tokens[index + width : cmd_end]) and all(
            not token.strip(";\n") for token in rest
        ):
            return True
    return False


def _paren_delta(tok: str) -> int:
    """Net ``(`` minus ``)`` of an unquoted punctuation token, else 0."""
    if tok and not tok.strip("();<>|&"):
        return tok.count("(") - tok.count(")")
    return 0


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


def _shell_reads_stdin(segment: str) -> bool:
    """Whether a shell invocation consumes stdin as an executable script.

    Document producers mentioning a shell (``cat bash``) are not interpreters;
    only direct invocations and the usual command wrappers are recognized.
    ``-c``, a script-file operand and noexec mode do not execute stdin.
    """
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


_HEREDOC_OP_RE = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([A-Za-z0-9_.@%+-]+))")


def _strip_heredoc_bodies(cmd: str, stdin: dict[str, str] | None = None) -> str:
    """Drop here-document bodies, which bash feeds as data, not commands.

    A body line such as ``gh api ... -f body=x`` inside ``cat > doc.md <<'EOF'``
    is text, not a command. With a quoted delimiter (``<<'EOF'``, ``<<"EOF"``,
    ``<<\\EOF``) the body is fully literal and is removed. With an unquoted
    delimiter bash still expands ``$(...)``/backticks in it, so only those
    substitutions are kept, one per line. ``<<-`` strips leading tabs before
    matching the terminator; ``<<<`` (here-string) is not a heredoc. Bodies
    supplied as a shell's stdin script are retained for recursive matching.

    With *stdin*, a dropped body is stored there and its ``<<EOF`` becomes the
    key, ``__REFS_STDIN_<n>__``, so the caller sees which command reads it.
    Heredocs on other descriptors use ``__REFS_FD_<n>__`` instead.
    """
    out: list[str] = []
    # delimiter, quoted, strip_tabs, header_start, operator index in out, reads stdin
    pending: list[tuple[str, bool, bool, int, int, bool]] = []
    quote: str | None = None
    in_backticks = False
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
        elif c == "`":
            in_backticks = not in_backticks
        elif c == "#" and (
            i == 0 or cmd[i - 1] in " \t\n;|&(" or (in_backticks and out[-1] == "`")
        ):
            end = _comment_end(cmd, i, in_backticks)
            out.append(cmd[i:end])
            i = end
            continue
        elif cmd.startswith("$((", i) or cmd.startswith("((", i):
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
                descriptor = re.search(r"(?:^|[\s;|&()])(\d+)$", cmd[:i])
                reads_stdin = descriptor is None or int(descriptor[1]) == 0
                pending.append(
                    (
                        bare if word is None else word,
                        quoted,
                        bool(m.group(1)),
                        start,
                        len(out),
                        reads_stdin,
                    )
                )
                out.append(" ")
                i = m.end()
                continue
        elif c == "\n" and pending:
            header = "".join(out)
            out.append(c)
            i += 1
            for word, quoted, strip_tabs, start, operator, reads_stdin in pending:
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
                if stdin is not None and not script:
                    marker = f"__REFS_{'STDIN' if reads_stdin else 'FD'}_{len(stdin)}__"
                    text = "\n".join(body)
                    # Restored bodies must be literal: unquoted heredocs allow
                    # expansions and escaped newlines that can change links.
                    dynamic = not quoted and any(ch in text for ch in ("$", "`", "\\"))
                    stdin[marker] = "" if dynamic else text
                    out[operator] = f" {marker} "
                if script:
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

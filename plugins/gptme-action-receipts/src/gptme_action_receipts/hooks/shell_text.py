"""Shell-text helpers for the scope gate: tokenizing a command line into words
and operators, and finding where one command ends.

Pure string functions (no gate state), split out of ``scope_gate`` to keep that
module under the file-size ratchet.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path

_SEPARATORS = {";", "&&", "||", "|", "&", "|&", ";;", ";&"}
_REDIRECTS = {">", ">>", "<", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>"}
_OPERATORS = _SEPARATORS | _REDIRECTS | {"(", ")"}
_OPERATORS_LONGEST = sorted(_OPERATORS, key=len, reverse=True)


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


_HASH = "\x00HASH\x00"  # a ``#`` that does not start a comment (shlex cannot say)


def _protect_hashes(command: str) -> str:
    """Hide every ``#`` that cannot start a shell comment behind a sentinel.

    Only an unquoted ``#`` at the start of a word begins a comment. shlex drops
    the quoting, so ``-t "#12 fix"`` reaches ``_tokenize`` as a word starting
    with ``#`` and the rest of the command (``-R evil/x``) would be dropped as
    a comment. A ``#`` that is quoted, escaped, or inside a word is replaced
    here and restored on the emitted word."""
    out: list[str] = []
    quote = ""
    word_start = True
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
            elif c == "#":
                c = _HASH
        elif c in "'\"":
            quote = c
            word_start = False
        elif c == "\\" and i + 1 < len(command):
            out.append(c)
            i += 1
            c = _HASH if command[i] == "#" else command[i]
            word_start = False
        elif c == "#" and not word_start:
            c = _HASH
        else:
            word_start = c.isspace() or c in ";&|<>()"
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
    command = _protect_hashes(command)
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
            # ``"# x"`` is a word, not a comment (see ``_protect_hashes``).
            elif tok.startswith("#"):
                in_comment = True
            else:
                tokens.extend(_split_operators(tok.replace(_HASH, "#")))
    except ValueError:  # unbalanced quotes
        return None
    tokens.append(";")
    return tokens


# End of one shell command: the fallback reads each pattern match up to here.
_DIR_CHANGE_RE = re.compile(r"(?:^|[\s;&|(])(?:cd|pushd|popd)\b|\s-C\s")
_SEGMENT_END_RE = re.compile(r"&&|\|\||[;|\n]|(?<![<>])&(?!>)")
_HEREDOC_OPEN_RE = re.compile(r"(?<!<)<<(?!<)")
_BACKTICK_RE = re.compile(r"`|[<>]\(")
_SHELL_SINK_RE = re.compile(
    r"\|&?\s*(?:\S+\s+)*?(?:bash|sh|zsh|dash|xargs|source|eval)\b|\b(?:source|eval)\b"
)
# Commands that read a heredoc as data: ``cat`` prints it, ``gh``/``git`` take it
# as a body or message (``--body-file - <<EOF``). Anything else may run it.
_HEREDOC_DATA_COMMANDS = {"cat", "gh", "git"}


# The only shell text the backtick exemption reads. Anything else, such as
# ``$(``, ``${``, ``$'``, ``(``, ``<`` or a stray backslash, can change
# how later quotes pair up, so it ends the exemption instead of being parsed.
_PLAIN_SHELL_RE = re.compile(
    r"""(?P<single>'[^']*')
    | "(?:[^"\\$`]|\\[\s\S]|\$(?=\w))*"
    | (?P<separator>&&|\|\||[;|\n])
    | [ \t]+ | \\\n
    | (?<![^\s;&|])(?<!\\\n)\#[^\n]*
    | \d?>>?(?:&\d|(?![&|(<>]))
    | (?:[\w./=:@,+%~^?*\[\]}-]|\{(?=[\w}])|\$(?=\w)|(?<=\w)\#)+
    """,
    re.VERBOSE,
)


# ``gh`` commands that treat their arguments as data. Others may run them:
# ``alias set --shell``, ``codespace ssh``, or an alias or extension.
_GH_DATA_COMMANDS = {"api", "issue", "pr", "release", "run", "search"}


def _single_quoted_gh_backtick_end(
    text: str,
    pos: int,
    assign_re: re.Pattern[str],
    wrappers: frozenset[str] | set[str],
) -> int | None:
    """End of the exempt single-quoted span containing the backtick at ``pos``,
    or None. Require a direct ``gh`` command, only plain shell text before the
    quoted word, no heredoc and no shell sink after it."""
    if text[pos] != "`" or _HEREDOC_OPEN_RE.search(text):
        return None
    cmd_start = i = 0
    while (m := _PLAIN_SHELL_RE.match(text, i)) and m.end() <= pos:
        i = m.end()
        if m["separator"]:
            cmd_start = i
    if not m or not m["single"] or _SHELL_SINK_RE.search(text[m.end() :]):
        return None
    # Include the complete quoted word so tokenization never sees an open
    # quote. In particular, whitespace in an assignment value is not a new
    # command word. The plain-shell scan above still bounds what we accept.
    try:
        words = shlex.split(_CONTINUATION_RE.sub("", text[cmd_start : m.end()]))
    except ValueError:
        return None
    while words and (assign_re.match(words[0]) or words[0] in wrappers):
        words.pop(0)
    if (
        len(words) > 1
        and os.path.basename(words[0]) == "gh"
        and words[1] in _GH_DATA_COMMANDS
    ):
        return m.end()
    return None


def _hidden_backtick(
    text: str, assign_re: re.Pattern[str], wrappers: frozenset[str] | set[str]
) -> str | None:
    """Find hidden substitutions, classifying each quoted backtick span once."""
    literal_end = 0
    for m in _BACKTICK_RE.finditer(text):
        if m.group(0) == "`":
            if m.start() < literal_end:
                continue
            end = _single_quoted_gh_backtick_end(text, m.start(), assign_re, wrappers)
            if end is not None:
                literal_end = end
                continue
        return f"{m.group(0)!r} (backtick or process substitution)"
    return None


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


_UNRESOLVED = "<unresolved: {}>"

# Single-letter flags of the scoped gh commands (``pr merge``, ``repo delete``,
# ``release delete``), for reading a combined group the way pflag does.
_GH_SHORT_BOOL = set("dmrsy")
_GH_SHORT_VALUE = set("btFA")


def _short_group_repo(word: str) -> tuple[str | None, str | None]:
    """Read a combined short-flag group (``-sR``, ``-sRx/y``, ``-sb``) like pflag.

    Returns ``(repo, take_next)``. A boolean letter continues; a value letter
    (``-t``, ``-b``) takes the rest of the word as its value (``-tRacme/w`` is a
    subject, not a repo) or, when nothing follows, the next word; ``R`` takes the
    rest of the word, or the next word when nothing follows. ``take_next`` is
    ``"repo"`` or ``"value"`` when the next word belongs to the group's last
    letter. An unknown letter is unresolved rather than guessed.
    """
    for i, ch in enumerate(word[1:], start=1):
        rest = word[i + 1 :]
        if ch == "R":
            if rest == "=":
                return _UNRESOLVED.format("empty attached repository"), None
            rest = rest.removeprefix("=")
            return (rest, None) if rest else (None, "repo")
        if ch in _GH_SHORT_VALUE:
            return None, None if rest else "value"
        if ch not in _GH_SHORT_BOOL:
            return _UNRESOLVED.format(f"short flag group {word}"), None
        if rest.startswith("="):
            # pflag consumes the entire remainder as this boolean's value.
            if rest[1:] in (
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
            ):
                return None, None
            return _UNRESOLVED.format(f"short flag group {word}"), None
    return None, None


def _selector_words(cut: str) -> list[str] | None:
    """The shell words of unparsed merge text, so a quoted multi-word value
    (``--body 'See https://...'``) is one word and its URL is not a selector.

    A wrapper's closing quote can leave the text unbalanced (the cut ends in
    ``'x y'" /dev/null``): drop one stray quote, last first, until it parses.
    ``None`` when no reading parses."""
    stray = [m.start() for m in re.finditer(r"[\"']", cut)]
    for text in (cut, *(cut[:i] + cut[i + 1 :] for i in reversed(stray))):
        try:
            return shlex.split(text)
        except ValueError:
            continue
    return None

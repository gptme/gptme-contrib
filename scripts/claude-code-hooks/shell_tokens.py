"""Bounded shell tokenizer for command-level hook guards.

Splits a command line into simple commands (sequences joined by ``;``,
newline, ``&&``, ``||``, ``|``) made of words. A word keeps its quoting
structure as typed fragments, so a guard can tell a literal ``'$(x)'`` from a
live ``"$(x)"`` that a shell would run:

* ``single``: text inside ``'...'`` (literal, may contain anything but ``'``)
* ``double``: text inside ``"..."`` (``$`` is marked as expanding)
* ``unquoted``: bare text (``$`` is marked as expanding)
* ``escaped``: one character after a backslash, outside single quotes

Nothing is executed or expanded. ``decoded`` values are the literal text with
quotes and escapes removed; ``expands`` and ``dynamic`` report whether the
shell would change the word at run time (variable reference, glob, tilde).

It is deliberately small. Anything outside the model raises
:class:`Unsupported` rather than being guessed at: command or process
substitution, ``${...}``, ANSI-C and locale quotes, backslash-newline,
unbalanced quotes, grouping and subshells, background ``&``, and redirections
or heredocs. This is not a full shell parser and does not interpret nested
programs (``bash -c``, ``eval``); callers decide what an unsupported result
means.

:func:`split_pipelines` exposes the same scan with its list structure: each
:class:`Pipeline` holds its ``|`` stages and the operator that follows it
(``&&``, ``||``, ``;``, newline, or ``""`` at the end). With
``redirects=True`` it also accepts plain file-descriptor redirections
(``>``, ``>>``, ``<``, ``N>``, ``N>&M``, ``&>``, ``&>>``) at the start of a
word, consumes their target, and omits them from the stage words. Heredocs,
here-strings, ``>|``, ``|&`` and process substitution stay unsupported, and a
missing operand (``a |``, ``&& b``) is refused rather than dropped.

``heredocs=True`` (only with ``redirects=True``) also accepts heredocs whose
delimiter is quoted (``<<'EOF'``, ``<<"EOF"``, ``<<\\EOF``, ``<<-'EOF'``). The
shell does not expand such a body, so it is literal data: the body is consumed
up to its delimiter line and reported in :attr:`Pipeline.stage_heredocs`, never
tokenized as commands. Unquoted delimiters (the body would be expanded), a
missing terminator, and a heredoc on a command with no words stay unsupported.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

FragmentKind = Literal["single", "double", "unquoted", "escaped"]

# Globs and brace lists that bash expands in unquoted text. ``{owner}`` alone is
# not a brace expansion, so braces only count with a comma or ``..`` inside.
_GLOB_RE = re.compile(r"[*?\[]|\{[^{}]*(?:,|\.\.)[^{}]*\}")


class Unsupported(ValueError):
    """Shell syntax outside the bounded tokenizer model."""


@dataclass(frozen=True)
class Fragment:
    kind: FragmentKind
    text: str
    # True for unquoted/double text holding an unescaped ``$`` (a parameter
    # reference the shell would expand). Single-quoted and escaped text never does.
    expands: bool = False


@dataclass(frozen=True)
class Word:
    fragments: tuple[Fragment, ...]

    @property
    def value(self) -> str:
        """Literal text with quotes and escapes removed (no expansion applied)."""
        return "".join(f.text for f in self.fragments)

    @property
    def expands(self) -> bool:
        """True if the shell would expand a parameter reference in this word."""
        return any(f.expands for f in self.fragments)

    @property
    def globs(self) -> bool:
        """True if unquoted text would be pathname- or brace-expanded."""
        unquoted = "".join(f.text for f in self.fragments if f.kind == "unquoted")
        return bool(_GLOB_RE.search(unquoted))

    @property
    def dynamic(self) -> bool:
        """True if the word's run-time value differs from its literal text."""
        # Bash also expands tildes after =/: in assignment-shaped arguments
        # such as gh api -f body=~. Conservatively refuse unquoted tildes
        # anywhere; single-quoted/escaped literals remain available.
        tilde = any("~" in f.text for f in self.fragments if f.kind == "unquoted")
        return self.expands or self.globs or tilde


Operator = Literal["|", "&&", "||", ";", "\n", ""]
_BINARY_OPS = frozenset({"|", "&&", "||"})


@dataclass(frozen=True)
class Pipeline:
    """Simple commands joined by ``|`` and the list operator that follows them."""

    stages: tuple[tuple[Word, ...], ...]
    separator: Operator
    has_redirections: bool = False
    # Literal heredoc bodies per stage (same order as ``stages``). Only filled
    # when scanning with ``heredocs=True``; empty tuples otherwise.
    stage_heredocs: tuple[tuple[str, ...], ...] = ()


def split_commands(command: str) -> list[tuple[Word, ...]]:
    """Split *command* into simple commands of words.

    Raises :class:`Unsupported` for syntax outside the model. Empty commands
    (for example from ``;;`` or a trailing separator) are dropped.
    """
    return [words for words, _ in _Scanner(command).run()]


def split_pipelines(
    command: str, *, redirects: bool = False, heredocs: bool = False
) -> list[Pipeline]:
    """Split *command* into pipelines, keeping the list operators between them.

    ``redirects=True`` accepts plain file-descriptor redirections (see the
    module docstring); they are consumed and not reported as words.
    ``heredocs=True`` additionally accepts quoted-delimiter heredocs.
    """
    if heredocs and not redirects:
        raise ValueError("heredocs=True requires redirects=True")
    pipelines: list[Pipeline] = []
    stages: list[tuple[Word, ...]] = []
    bodies: list[tuple[str, ...]] = []
    scanner = _Scanner(command, redirects=redirects, heredocs=heredocs)
    has_redirections = False
    for index, (words, op) in enumerate(scanner.run()):
        stages.append(words)
        bodies.append(
            tuple(doc.body for doc in scanner.command_heredocs.get(index, ()))
        )
        has_redirections |= index in scanner.redirected_commands
        if op != "|":
            pipelines.append(
                Pipeline(tuple(stages), op, has_redirections, tuple(bodies))
            )
            stages = []
            bodies = []
            has_redirections = False
    return pipelines


@dataclass
class _Heredoc:
    delimiter: str
    strip_tabs: bool
    body: str = ""


# Characters that end an unquoted heredoc delimiter word.
_DELIMITER_STOP = frozenset(" \t\n;&|<>()")


class _Scanner:
    def __init__(
        self, text: str, *, redirects: bool = False, heredocs: bool = False
    ) -> None:
        self.text = text
        self.pos = 0
        self.redirects = redirects
        self.heredocs = heredocs
        # Heredocs of the command being scanned, those whose body has not been
        # read yet, and the finished ones keyed by command index.
        self.current_heredocs: list[_Heredoc] = []
        self.pending_heredocs: list[_Heredoc] = []
        self.command_heredocs: dict[int, list[_Heredoc]] = {}
        self.commands: list[tuple[tuple[Word, ...], Operator]] = []
        self.words: list[Word] = []
        self.frags: list[Fragment] | None = None  # word in progress, if any
        self.redirect_target = False  # next word is a redirection target
        self.redirected_commands: set[int] = set()

    def run(self) -> list[tuple[tuple[Word, ...], Operator]]:
        text = self.text
        while self.pos < len(text):
            char = text[self.pos]
            nxt = text[self.pos + 1] if self.pos + 1 < len(text) else ""
            if char in " \t":
                self._end_word()
                self.pos += 1
            elif char == "\n" or char == ";":
                self._end_command("\n" if char == "\n" else ";")
                self.pos += 1
                if char == "\n" and self.pending_heredocs:
                    self._read_heredoc_bodies()
            elif char == "|":
                if nxt == "&":
                    raise Unsupported("|& pipelines are not supported")
                self._end_command("||" if nxt == "|" else "|")
                self.pos += 2 if nxt == "|" else 1
            elif char == "&":
                if self.redirects and nxt == ">" and self.frags is None:
                    self._redirect(self.pos + 1, fd_prefix=True)
                    continue
                if nxt != "&":
                    raise Unsupported("background jobs are not supported")
                self._end_command("&&")
                self.pos += 2
            elif char == "#" and self.frags is None:
                end = text.find("\n", self.pos)
                self.pos = len(text) if end == -1 else end
            elif char in "<>" and self.redirects and self._fd_prefix_ok():
                self.frags = None  # drop a leading fd number such as ``2``
                self._redirect(self.pos, fd_prefix=False)
            elif char in "()<>":
                raise Unsupported(
                    "grouping, subshells and redirections are not supported"
                )
            elif char == "'":
                self._single_quoted()
            elif char == '"':
                self._double_quoted()
            elif char == "\\":
                self._escaped()
            elif char == "$":
                self._dollar()
            elif char == "`":
                raise Unsupported("command substitution is not supported")
            else:
                self._add("unquoted", char)
                self.pos += 1
        self._end_command("")
        if self.pending_heredocs:
            raise Unsupported("heredoc without a body")
        return self.commands

    def _fd_prefix_ok(self) -> bool:
        # A redirection must start a word, optionally after a literal fd number
        # (``2>``). ``foo>bar`` and ``{fd}>x`` are refused, not reinterpreted.
        if self.frags is None:
            return True
        return all(f.kind == "unquoted" and f.text.isdigit() for f in self.frags)

    def _redirect(self, start: int, *, fd_prefix: bool) -> None:
        """Consume a redirection operator starting at *start* (``<`` or ``>``)."""
        if self.redirect_target:
            raise Unsupported("redirection without a target")
        text = self.text
        op = text[start]
        j = start + 1
        nxt = text[j] if j < len(text) else ""
        if op == "<" and nxt == "<":
            if not self.heredocs or text[j + 1 : j + 2] == "<":
                raise Unsupported("heredocs and here-strings are not supported")
            self._heredoc(j + 1)
            self.redirected_commands.add(len(self.commands))
            return
        if nxt == "(" or (op == ">" and nxt == "|") or (op == "<" and nxt == ">"):
            raise Unsupported("process substitution and >| are not supported")
        if op == ">" and nxt == ">":
            j += 1
        elif nxt == "&" and not fd_prefix:
            j += 1  # ``N>&M`` / ``N<&M`` duplication; target is the next word
        if j < len(text) and text[j] in "<>&(|":
            raise Unsupported("unsupported redirection form")
        self.redirected_commands.add(len(self.commands))
        self.redirect_target = True
        self.pos = j

    def _heredoc(self, start: int) -> None:
        """Parse a heredoc delimiter after ``<<``; the body is read at the newline."""
        text = self.text
        j = start
        strip_tabs = j < len(text) and text[j] == "-"
        if strip_tabs:
            j += 1
        while j < len(text) and text[j] in " \t":
            j += 1
        parts: list[str] = []
        quoted = False
        while j < len(text) and text[j] not in _DELIMITER_STOP:
            char = text[j]
            if char in "'\"":
                close = text.find(char, j + 1)
                if close == -1:
                    raise Unsupported("unbalanced quote in heredoc delimiter")
                inner = text[j + 1 : close]
                if char == '"' and any(c in inner for c in "$`\\"):
                    raise Unsupported("unsupported heredoc delimiter")
                parts.append(inner)
                quoted = True
                j = close + 1
            elif char == "\\":
                if j + 1 >= len(text) or text[j + 1] == "\n":
                    raise Unsupported("unsupported heredoc delimiter")
                parts.append(text[j + 1])
                quoted = True
                j += 2
            elif char in "$`":
                raise Unsupported("unsupported heredoc delimiter")
            else:
                parts.append(char)
                j += 1
        delimiter = "".join(parts)
        if not quoted:
            raise Unsupported("unquoted heredoc bodies are expanded by the shell")
        if not delimiter:
            raise Unsupported("empty heredoc delimiter")
        doc = _Heredoc(delimiter, strip_tabs)
        self.current_heredocs.append(doc)
        self.pending_heredocs.append(doc)
        self.pos = j

    def _read_heredoc_bodies(self) -> None:
        """Consume pending heredoc bodies, starting at the current line."""
        text = self.text
        for doc in self.pending_heredocs:
            lines: list[str] = []
            while True:
                if self.pos >= len(text):
                    raise Unsupported("heredoc without its terminator")
                end = text.find("\n", self.pos)
                stop = len(text) if end == -1 else end
                line = text[self.pos : stop]
                self.pos = stop if end == -1 else stop + 1
                if doc.strip_tabs:
                    line = line.lstrip("\t")
                if line == doc.delimiter:
                    break
                lines.append(line)
            doc.body = "\n".join(lines)
        self.pending_heredocs = []

    def _add(self, kind: FragmentKind, text: str, expands: bool = False) -> None:
        if self.frags is None:
            self.frags = []
        last = self.frags[-1] if self.frags else None
        if last is not None and text and last.kind == kind and last.expands == expands:
            self.frags[-1] = Fragment(kind, last.text + text, expands)
        else:
            self.frags.append(Fragment(kind, text, expands))

    def _end_word(self) -> None:
        if self.frags is not None:
            if self.redirect_target:
                self.redirect_target = False  # target consumed, not a word
            else:
                self.words.append(Word(tuple(self.frags)))
            self.frags = None

    def _end_command(self, op: Operator) -> None:
        self._end_word()
        if self.redirect_target:
            raise Unsupported("redirection without a target")
        pending = self.commands[-1][1] if self.commands else None
        if self.current_heredocs:
            if not self.words:
                raise Unsupported("heredoc on a command without words")
            self.command_heredocs[len(self.commands)] = self.current_heredocs
            self.current_heredocs = []
        if self.words:
            self.commands.append((tuple(self.words), op))
            self.words = []
        elif pending in _BINARY_OPS:
            # ``a |`` + newline continues the list; anything else lacks an operand.
            if op != "\n":
                raise Unsupported("operator without a command")
        elif op in _BINARY_OPS:
            raise Unsupported("operator without a command")

    def _single_quoted(self) -> None:
        close = self.text.find("'", self.pos + 1)
        if close == -1:
            raise Unsupported("unbalanced single quote")
        self._add("single", self.text[self.pos + 1 : close])  # '' still makes a word
        self.pos = close + 1

    def _double_quoted(self) -> None:
        if self.frags is None:
            self.frags = []
        text = self.text
        j = self.pos + 1
        while True:
            if j >= len(text):
                raise Unsupported("unbalanced double quote")
            char = text[j]
            if char == '"':
                break
            if char == "\\":
                if j + 1 >= len(text):
                    raise Unsupported("unbalanced double quote")
                nxt = text[j + 1]
                if nxt == "\n":
                    raise Unsupported("backslash-newline continuation is not supported")
                if nxt in '$`"\\':
                    self._add("escaped", nxt)
                else:
                    self._add("double", "\\" + nxt)
                    j += 2
                    continue
                j += 2
            elif char == "`":
                raise Unsupported("command substitution is not supported")
            elif char == "$":
                self._check_dollar_form(
                    text[j + 1] if j + 1 < len(text) else "", quoted=True
                )
                self._add("double", "$", expands=True)
                j += 1
            else:
                self._add("double", char)
                j += 1
        self.pos = j + 1

    def _escaped(self) -> None:
        if self.pos + 1 >= len(self.text):
            raise Unsupported("trailing backslash")
        nxt = self.text[self.pos + 1]
        if nxt == "\n":
            raise Unsupported("backslash-newline continuation is not supported")
        self._add("escaped", nxt)
        self.pos += 2

    def _dollar(self) -> None:
        nxt = self.text[self.pos + 1] if self.pos + 1 < len(self.text) else ""
        self._check_dollar_form(nxt, quoted=False)
        self._add("unquoted", "$", expands=True)
        self.pos += 1

    @staticmethod
    def _check_dollar_form(nxt: str, *, quoted: bool) -> None:
        # ``$(`` and ``${`` run or expand nested text. Outside double quotes,
        # ``$'`` and ``$"`` start ANSI-C and locale quoting, which are refused
        # too. Bare ``$NAME`` is kept and flagged as expanding.
        if nxt in "({":
            raise Unsupported(
                "command or ${...} parameter substitution is not supported"
            )
        if not quoted and nxt in "'\"":
            raise Unsupported("ANSI-C and locale quoting are not supported")

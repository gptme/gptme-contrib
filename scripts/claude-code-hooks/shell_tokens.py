"""Bounded shell tokenizer for command-level hook guards.

Splits a command line into simple commands (sequences joined by ``;``,
newline, ``&&``, ``||``, ``|``) made of words, with optional operator
tokens for callers that need the sequence structure. A word keeps its quoting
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
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

FragmentKind = Literal["single", "double", "unquoted", "escaped"]
Operator = Literal["\n", ";", "&&", "||", "|"]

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


Command = tuple[Word, ...]
Token = Command | Operator


def tokenize(command: str) -> list[Token]:
    """Return simple commands and unquoted operators in source order.

    Operator tokens are preserved even next to another operator or a newline.
    Callers interpreting control flow must validate those sequences.
    """
    return _Scanner(command).run()


def split_commands(command: str) -> list[Command]:
    """Split *command* into simple commands of words.

    Raises :class:`Unsupported` for syntax outside the model. Empty commands
    (for example from ``;;`` or a trailing separator) are dropped.
    """
    return [token for token in tokenize(command) if isinstance(token, tuple)]


class _Scanner:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.tokens: list[Token] = []
        self.words: list[Word] = []
        self.frags: list[Fragment] | None = None  # word in progress, if any

    def run(self) -> list[Token]:
        text = self.text
        while self.pos < len(text):
            char = text[self.pos]
            nxt = text[self.pos + 1] if self.pos + 1 < len(text) else ""
            if char in " \t":
                self._end_word()
                self.pos += 1
            elif char == "\n":
                self._operator("\n")
            elif char == ";":
                self._operator(";")
            elif char == "|":
                self._operator("||" if nxt == "|" else "|")
            elif char == "&":
                if nxt != "&":
                    raise Unsupported("background jobs are not supported")
                self._operator("&&")
            elif char == "#" and self.frags is None:
                end = text.find("\n", self.pos)
                self.pos = len(text) if end == -1 else end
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
        self._end_command()
        return self.tokens

    def _operator(self, operator: Operator) -> None:
        self._end_command()
        self.tokens.append(operator)
        self.pos += len(operator)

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
            self.words.append(Word(tuple(self.frags)))
            self.frags = None

    def _end_command(self) -> None:
        self._end_word()
        if self.words:
            self.tokens.append(tuple(self.words))
            self.words = []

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

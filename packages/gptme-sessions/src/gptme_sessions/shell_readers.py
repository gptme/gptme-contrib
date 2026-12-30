"""Bounded data-reader recognition for transcript write-signal extraction."""

import os
import re
import shlex
from collections.abc import Collection, Mapping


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


def is_syntax_only_shell(words: list[str], shells: Collection[str]) -> bool:
    """Recognize noexec options before the script operand, never its arguments."""
    if not words or words[0].rsplit("/", 1)[-1] not in shells:
        return False
    i = 1
    while i < len(words):
        opt = words[i]
        if opt == "--" or not opt.startswith(("-", "+")):
            break
        if opt in ("-o", "+o", "-O", "+O"):
            if opt == "-o" and words[i + 1 : i + 2] == ["noexec"]:
                return True
            i += 2
            continue
        if opt.startswith("-") and not opt.startswith("--") and "n" in opt[1:]:
            return True
        i += 1
    return False


def _without_redirects(words: list[str]) -> tuple[list[str], str]:
    """Words without redirects, and what stdin reads: a ``<`` file or ``-`` for the pipe."""
    kept: list[str] = []
    stdin = "-"
    i = 0
    while i < len(words):
        word = words[i]
        if word == "<":
            stdin = "".join(words[i + 1 : i + 2]) or stdin
            i += 2
        elif word[:1] in ("<", ">", "&") and set(word) <= set("<>|&"):
            i += 2
        elif (
            word.isdigit()
            and words[i + 1 : i + 2]
            and words[i + 1][0] == ">"
            and words[max(i - 1, 0)] not in ("-n", "-c")  # The count in ``head -n 1 > run.sh``.
        ):
            i += 1  # A file descriptor: ``1> run.sh``.
        else:
            kept.append(word)
            i += 1
    return kept, stdin


def _head_args(words: list[str]) -> tuple[str, int, str] | None:
    """Unit, count and input (``-`` is stdin) of a bounded head; None for other forms."""
    args, stdin = _without_redirects(words[1:])
    unit, count = "n", 10
    if args and (match := re.fullmatch(r"-([nc]?)(\d+)", args[0])):
        unit, count = match.group(1) or "n", int(match.group(2))
        args = args[1:]
    elif args and args[0] in ("-n", "-c"):
        if not args[1:] or not re.fullmatch(r"\d+", args[1]):
            return None
        unit, count = args[0][1], int(args[1])
        args = args[2:]
    if len(args) > 1 or (args and args[0].startswith("-") and args[0] != "-"):
        return None
    return unit, count, args[0] if args and args[0] != "-" else stdin


def _head_content(args: tuple[str, int, str], body: bytes) -> bytes:
    """What a bounded head keeps of *body*, up to a stretch of unknown length."""
    unit, count, _ = args
    # head counts LF bytes, not Python's broader splitlines boundaries.
    kept = (
        body[:count]
        if unit == "c"
        else b"\n".join(body.split(b"\n")[:count])
        + (b"\n" if count and body.count(b"\n") >= count else b"")
    )
    if UNKNOWN not in kept:
        return kept
    # The unknown text may be shorter than the cut: count it as empty, so a script that
    # could fit keeps its write (a false signal is cheaper than a lost one).
    return UNKNOWN + _head_content(args, body.replace(UNKNOWN, b""))


# Stands for text of unknown length in tracked contents; a shell script holds no NUL.
UNKNOWN = b"\0"
# Repeated ``cat x x > y`` doubles what is tracked; give up on it past this size.
_MAX_CONTENT = 1 << 20


def _cat_sources(words: list[str]) -> list[str]:
    """Input files of a cat invocation in order; ``-`` is stdin, also when it has no operand."""
    args, stdin = _without_redirects(words[1:])
    sources: list[str] = []
    if "--" in args:
        split = args.index("--")
        args, sources = args[:split], args[split + 1 :]
    sources = [word for word in args if word == "-" or not word.startswith("-")] + sources
    return [stdin if word == "-" else word for word in sources or ["-"]]


def _cat_numbering(words: list[str]) -> str | None:
    """Line numbering of a cat invocation: ``""`` none, ``"n"`` all lines, ``"b"`` non-blank.

    None for any other option that changes the output (squeezed, ``$``-marked,
    tab or non-printing display): such output is not modelled.
    """
    numbered = non_blank = False
    for i, word in enumerate(words[1:], 1):
        if word == "--":
            break
        if set(words[i - 1]) <= set("<>|&"):
            continue  # The operand of a redirect or here-document: ``<<-EOF`` has ``-EOF``.
        if word.startswith("--"):
            if word == "--number":
                numbered = True
            elif word.startswith("--number-"):
                non_blank = True
            else:
                return None
        elif word.startswith("-") and word != "-":
            for flag in word[1:]:
                if flag == "n":
                    numbered = True
                elif flag == "b":
                    non_blank = True
                elif flag != "u":
                    return None
    return "b" if non_blank else "n" if numbered else ""


def number_lines(content: bytes, mode: str) -> bytes:
    """What ``cat -n`` (mode ``n``) or ``cat -b`` (mode ``b``) prints for one input."""
    lines = content.split(b"\n")
    last = lines.pop()
    terminated = not last
    if last:
        lines.append(last)
    out: list[bytes] = []
    count = 0
    for line in lines:
        if mode == "b" and not line:
            out.append(line)
            continue
        count += 1
        out.append(b"%6d\t" % count + line)
    return b"\n".join(out) + (b"\n" if terminated and lines else b"")


def reader_sources(words: list[str]) -> list[str]:
    """Inputs of a cat or a bounded head; empty for a head form that is not understood."""
    if words[0].rsplit("/", 1)[-1] == "cat":
        return _cat_sources(words)
    parsed = _head_args(words)
    return [parsed[2]] if parsed else []


def reader_content(
    words: list[str],
    known: Mapping[str, bytes],
    stdin: bytes | None,
    source: bytes,
    segment: str,
) -> bytes | None:
    """What cat or head prints, or None for an untracked input that could alias the script.

    None means it can't be told, so callers must assume the whole script.

    *source* is the script: once all of it is in, what follows does not change
    which part of it can run.
    """
    # Quote-stripped words cannot distinguish literal operator filenames from
    # redirects. Leave those commands unbounded rather than discard an operand.
    if re.search(r"""(['"])[<>|&]+\1|\\[<>|&]""", segment):
        return None
    is_cat = words[0].rsplit("/", 1)[-1] == "cat"
    if re.search(r"\b\d+\s+>", segment) and any(
        word.isdigit() and i and words[i - 1] not in ("-n", "-c") for i, word in enumerate(words)
    ):
        return None  # A spaced numeric operand is not an attached file descriptor.
    args = None if is_cat else _head_args(words)
    if not is_cat and args is None:
        return None
    numbering = _cat_numbering(words) if is_cat else ""
    if numbering is None:
        # Squeezed blank lines, ``$`` marks or shown tabs: a later head keeps other
        # lines or bytes of the script.
        return None
    if numbering and len(reader_sources(words)) != 1:
        return None  # Numbers go on across inputs, so they are not those of the script's lines.
    content = b""
    for word in reader_sources(words):
        path = os.path.normpath(word)
        # Even a plain relative name may be a symlink to the script. Untracked
        # inputs cannot safely bound execution to a previously known short prefix.
        piece = stdin if word == "-" else known.get(path)
        if piece is None:
            return None
        content += piece
        if source in content:
            break
        if len(content) > _MAX_CONTENT:
            return None
    if numbering:
        if UNKNOWN in content or not source.startswith(content):
            # Only one numbering pass over an original prefix is modelled. A
            # transformed copy (including already numbered text) stays unbounded.
            return None
        content = number_lines(content, numbering)
    return _head_content(args, content) if args else content


def heredoc_contents(
    words: list[str],
    segment: str,
    source: bytes,
    copies: Collection[str],
    truncated: Collection[str],
) -> dict[str, bytes]:
    """Initial copies contain the reader's actual output, not necessarily the whole heredoc."""
    content = (
        reader_content(words, {}, source, source, segment)
        if words and words[0].rsplit("/", 1)[-1] in ("cat", "head")
        else source
    )
    if content is None:
        return {}
    return {dest: content if dest in truncated else UNKNOWN + content for dest in copies}


def copied_contents(
    words: list[str],
    known: Mapping[str, bytes],
    sources: Collection[str],
    *,
    directory: bool = False,
) -> dict[str, bytes]:
    """Keep each source's own bytes when cp/mv copies several files into a directory."""
    result = {}
    for src in sources:
        if src in known:
            result[os.path.normpath(os.path.join(words[-1], os.path.basename(src)))] = known[src]
            if len(words) == 3 and not directory:
                result[os.path.normpath(words[-1])] = known[src]
    return result


def track_copies(
    words: list[str], paths: set[str], contents: dict[str, bytes], segment: str
) -> None:
    """Update tracked cp/mv destinations, invalidating stale bytes even for unknown sources."""
    if re.search(r"""(['"])[<>|&]+\1|\\[<>|&]|\b\d+\s+>""", segment):
        contents.clear()  # Quote-stripped operators or spaced numeric operands are ambiguous.
        return
    words, _ = _without_redirects(words)
    if not re.search(r"""(['"])\)+\1|\\\)""", segment):
        while words and words[-1] == ")":  # The end of a subshell is not the destination.
            words = words[:-1]
    if not words:
        return
    if os.path.basename(words[0]) == "dd":
        return track_dd(words, paths, contents)
    link = os.path.basename(words[0]) == "ln"
    words, directory, may_skip, symbolic = _copy_words(words, link=link)
    if len(words) < 3:
        return
    sources = {os.path.normpath(word) for word in words[1:-1]}
    dests = {os.path.normpath(os.path.join(words[-1], os.path.basename(src))) for src in sources}
    if not directory:
        dests.add(os.path.normpath(words[-1]))
    if (sources | dests) & paths:
        existing = dests & paths
        paths |= dests
        if may_skip and link:
            # Without -f, ln leaves a destination that exists as it was and links the
            # others. A tracked copy exists; a copy that is not tracked yet is new.
            dests -= existing
            if not dests:
                return
        elif may_skip:  # Each destination holds its old or its new bytes: can't be told.
            for dest in dests:
                contents.pop(dest, None)
            return
        for dest in dests - sources:
            contents.pop(dest, None)
        if symbolic and _relative_symlink(words[1:-1], words[-1], directory):
            # A relative symlink target is read from the link's directory, not the
            # current one: the name of a tracked copy no longer says what it points at.
            for dest in dests:
                contents.pop(dest, None)
            return
        contents.update(copied_contents(words, contents, sources, directory=directory))


def track_dd(words: list[str], paths: set[str], contents: dict[str, bytes]) -> None:
    """``dd if=SRC of=DEST`` replaces DEST like a copy; other operands can keep or cut bytes."""
    operands = dict(word.split("=", 1) for word in words[1:] if "=" in word)
    if "of" not in operands:
        return
    src = os.path.normpath(operands.get("if", ""))
    dest = os.path.normpath(operands["of"])
    if src in paths or dest in paths:
        paths.add(dest)
        contents.pop(dest, None)
        # Only a plain copy keeps the source's bytes; conv=notrunc, skip=, count= and
        # the like leave part of the old file or only part of the new one.
        if "if" in operands and set(operands) <= {"if", "of", "bs", "ibs", "obs", "status"}:
            if src in contents:
                contents[dest] = contents[src]


def _relative_symlink(sources: list[str], dest: str, directory: bool) -> bool:
    """Whether ``ln -s`` stores a relative target for a link that is not in the current directory."""
    links_elsewhere = bool(os.path.dirname(os.path.normpath(dest))) or directory
    return links_elsewhere and any(not os.path.isabs(word) for word in sources)


def _copy_words(words: list[str], *, link: bool = False) -> tuple[list[str], bool, bool, bool]:
    """Normalize cp/mv/ln operands, keeping an explicit target directory separate from sources.

    Also returns whether the last operand comes from a target-directory option, and
    whether an option (no-clobber, interactive, update) can leave an existing
    destination as it was. ``ln`` leaves an existing destination alone unless it
    is forced (``-f``) or backed up (``-b``). The final flag preserves symbolic-link
    mode before options are removed from the operands.
    """
    operands = []
    symbolic = False
    target_directory = None
    may_skip = link
    replaces = r"[^tS]*[fb]" if link else None
    skips = r"[^tS]*[niu]"
    options = True
    args = iter(words[1:])
    for word in args:
        if options and word == "--":
            options = False
        elif options and re.fullmatch("--t[a-z-]*", word):  # GNU accepts shortened names.
            target_directory = next(args, "")
        elif options and re.match("--t[a-z-]*=", word):
            target_directory = word.split("=", 1)[1]
        elif options and re.fullmatch("--su[fix]*", word):
            next(args, "")  # The backup suffix is not an input file.
        elif options and word.startswith("-") and not word.startswith("--"):
            # -t and -S consume the rest of a cluster or the next word. A 't'
            # inside a suffix is data, not another option.
            symbolic = symbolic or (link and bool(re.match(r"[^tS]*s", word[1:])))
            if replaces:
                may_skip = may_skip and not re.match(replaces, word[1:])
            else:
                may_skip = may_skip or bool(re.match(skips, word[1:]))
            if match := re.search("[tS]", word[1:]):
                value = word[match.end() + 1 :] or next(args, "")
                if match[0] == "t":
                    target_directory = value
        elif options and link and word == "--symbolic":
            symbolic = True
        elif options and link and re.match("--(?:force|backup)", word):
            may_skip = False
        elif options and not link and re.match("--(?:no-c|i|u)", word):
            may_skip = True
        elif not options or not word.startswith("-"):
            operands.append(word)
    if target_directory is not None:
        operands.append(target_directory)
    return [words[0], *operands], target_directory is not None, may_skip, symbolic


_COMPOUND_ENDS = {
    "{": "}",
    "if": "fi",
    "while": "done",
    "until": "done",
    "for": "done",
    "select": "done",
    "case": "esac",
}


class CompoundTracker:
    """Which ``if``, loop, ``case``, group and function bodies are open between segments."""

    def __init__(self) -> None:
        # (closing token, may be skipped, can run again, whether a command can start after it)
        self._open: list[tuple[str, bool, bool, bool]] = []
        self._function = False  # A function's body follows; it runs only when called.
        self._segments = 0
        self.start = 0  # The segment where the outermost open body began.
        self.runs_again = False  # Whether the last segment was in a loop or function.

    def may_skip(self, masked: str, conditional: bool) -> bool:
        """Whether any of a segment is in a body that may not run.

        *masked* has quoted text masked. *conditional* says that the segment follows
        ``&&``/``||``, so a group that it opens may be skipped as a whole.
        """
        if not self._open and not self._function:
            self.start = self._segments
        self._segments += 1
        skipped = any(skip for _, skip, _, _ in self._open)
        self.runs_again = any(again for _, _, again, _ in self._open)
        at_command = True  # Only there are words like ``if`` and ``done`` keywords.
        function_name = False
        # Separators are still there inside a substitution, which stays in one segment.
        for token in re.findall(
            r"[;&|]|(?<!\\)\n|[^\s();&|]*\(\s*\)|[^\s();&|]*\(|\)|[^\s();&|]+", masked
        ):
            if token in ";&|\n":
                at_command = True
            elif token[-1] == ")" and len(token) > 1:  # ``name()``, or an empty ``a=()``/``$()``.
                self._function = at_command = not re.search("[$=<>]", token)
                function_name = False  # ``function name()``
            elif token[-1] == "(":  # A subshell; with text before it a substitution or array.
                skip = conditional or self._function
                self.runs_again |= self._function
                self._open.append((")", skip, self._function, token == "("))
                self._function = False
                skipped |= skip
                at_command = True
            elif token == ")":  # Without an open parenthesis it ends a ``case`` pattern.
                at_command = True
                if self._open and self._open[-1][0] == ")":
                    at_command = self._open.pop()[3]
            elif function_name:
                self._function, function_name = True, False
            elif not at_command:
                continue
            elif token in _COMPOUND_ENDS:
                skip = conditional or self._function or token != "{"
                again = self._function or _COMPOUND_ENDS[token] == "done"
                self.runs_again |= again
                self._function = False
                self._open.append((_COMPOUND_ENDS[token], skip, again, True))
                skipped |= skip
                at_command = token not in ("for", "select", "case")
            elif self._open and token == self._open[-1][0]:
                self._open.pop()
            elif token == "function":
                function_name = True
            else:
                at_command = token in ("then", "do", "else", "elif", "!", "time")
        return skipped


def writes_files(segment: str, masked: str, paths: set[str], *, related: bool) -> bool:
    """Whether a segment may overwrite a script or write a copy of it.

    Expanded destinations cannot be compared with the tracked paths. Keep them
    unknown even when neither the input nor the output names a known copy.
    Descriptor duplication is not a file write, and an unrelated stderr file
    does not receive a reader's stdout.
    """
    dynamic = r"[$`*?\[~]"
    for redirect in re.finditer(r"(?<![<>\d])(?P<fd>\d+|&)?>(?:>|\||(?P<dup>&))?(?![>&])", masked):
        targets = _shell_tokens(segment[redirect.end() :])
        if not targets:
            return True
        target = os.path.normpath(targets[0])
        if redirect["dup"] and re.fullmatch(r"\d+-?|-", target):
            continue
        if target in paths or re.search(dynamic, target):
            return True
        if related and redirect["fd"] in (None, "1", "&"):
            return True
    if re.search(r"\b(?:tee|cp|mv|ln|dd)\b", masked):
        return related or any(re.search(dynamic, word) for word in _shell_tokens(segment))
    return False


def tee_content(words: list[str], known: Mapping[str, bytes], stdin: bytes | None) -> bytes | None:
    """What tee reads: an explicit input redirect takes precedence over the pipe."""
    _, input_path = _without_redirects(words[1:])
    return stdin if input_path == "-" else known.get(os.path.normpath(input_path))


def _common_prefix_length(content: bytes, text: bytes) -> int:
    """Length of the longest prefix of *text* that occurs in *content*."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if text[:middle] in content:
            low = middle
        else:
            high = middle - 1
    return low


def _unnumbered_length(source: bytes, mode: str, length: int) -> int:
    """How much of *source* is in the first *length* bytes of its numbered form."""
    used = consumed = count = 0
    pieces = source.split(b"\n")
    for index, line in enumerate(pieces):
        newline = 1 if index < len(pieces) - 1 else 0
        if not line and not newline:
            break
        number = b"" if mode == "b" and not line else b"%6d\t" % (count + 1)
        count += bool(number)
        size = len(number) + len(line) + newline
        if consumed + size > length:
            return used + max(0, min(length - consumed - len(number), len(line)))
        consumed += size
        used += len(line) + newline
    return used


def script_prefix_length(content: bytes | None, source: bytes) -> int:
    """Length of the longest prefix of *source* in *content*; None may hold all of it.

    A ``cat -n``/``cat -b`` copy holds the script's lines behind line numbers: the
    numbered form counts, and a cut inside it keeps the text it contains.
    """
    if content is None:
        return len(source)
    return max(
        _common_prefix_length(content, source),
        *(
            _unnumbered_length(
                source, mode, _common_prefix_length(content, number_lines(source, mode))
            )
            for mode in ("n", "b")
        ),
    )


def executed_text(source: bytes, length: int) -> str:
    """The first *length* bytes of a script, without a last line that is cut inside ``<<word``."""
    text = source[:length].decode(errors="replace")
    return re.sub(r"[^\n]*<<-?[ \t]*(?:'[^'\n]*|\"[^\"\n]*)?\Z", "", text)


def tee_appends(words: list[str]) -> bool:
    """Whether a tee invocation uses -a/--append."""
    if not words or words[0].rsplit("/", 1)[-1] != "tee":
        return False
    for word in words[1:]:
        if word == "--":
            break
        if word == "--append":
            return True
        if word.startswith("-") and not word.startswith("--") and "a" in word[1:]:
            return True
    return False


def redirect_targets(
    segment: str, masked: str, *, truncating_only: bool = False, normalize: bool = True
) -> set[str]:
    """Files that stdout is redirected to; *masked* is *segment* with quoted text masked."""
    # Match stdout operators on masked text, but read their quoted targets
    # from the original segment at the same offsets.
    redir_re = r"(?<![<>\d])(?:1)?>(?![>&])" if truncating_only else r"(?<![<>\d])(?:1)?>>?(?![>&])"
    return {
        os.path.normpath(targets[0]) if normalize else targets[0]
        for redirect in re.finditer(redir_re, masked)
        if (targets := _shell_tokens(segment[redirect.end() :]))
    }


def reader_copy_paths(
    segment: str, masked: str, words: list[str], *, truncating_only: bool = False
) -> set[str]:
    """Destinations of a cat/head/tee reading a known script (including redirects)."""
    if not words or words[0].rsplit("/", 1)[-1] not in ("cat", "head", "tee"):
        return set()
    paths = redirect_targets(segment, masked, truncating_only=truncating_only)
    if words[0].rsplit("/", 1)[-1] == "tee" and not (truncating_only and tee_appends(words)):
        paths.update(
            os.path.normpath(word)
            for i, word in enumerate(words[1:], 1)
            if not word.startswith("-")
            and word not in ("<", ">", ">>", "<<", "<<-")
            and words[i - 1] not in ("<", ">", ">>", "<<", "<<-")
        )
    return paths


def unclosed_cmd_sub_index(masked: str) -> int | None:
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

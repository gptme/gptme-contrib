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
    if is_cat and any(re.fullmatch(r"-[a-zA-Z]*s[a-zA-Z]*|--s.*", word) for word in words[1:]):
        return None  # Squeezed blank lines: a later head keeps other lines of the script.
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
    words: list[str], known: Mapping[str, bytes], sources: Collection[str]
) -> dict[str, bytes]:
    """Keep each source's own bytes when cp/mv copies several files into a directory."""
    result = {}
    for src in sources:
        if src in known:
            result[os.path.normpath(os.path.join(words[-1], os.path.basename(src)))] = known[src]
            if len(words) == 3:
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
    if len(words) < 3:
        return
    sources = {os.path.normpath(word) for word in words[1:-1] if not word.startswith("-")}
    dests = {
        os.path.normpath(words[-1]),
        *(os.path.normpath(os.path.join(words[-1], os.path.basename(src))) for src in sources),
    }
    if (sources | dests) & paths:
        paths |= dests
        for dest in dests - sources:
            contents.pop(dest, None)
        contents.update(copied_contents(words, contents, sources))


def tee_content(words: list[str], known: Mapping[str, bytes], stdin: bytes | None) -> bytes | None:
    """What tee reads: an explicit input redirect takes precedence over the pipe."""
    _, input_path = _without_redirects(words[1:])
    return stdin if input_path == "-" else known.get(os.path.normpath(input_path))


def script_prefix_length(content: bytes | None, source: bytes) -> int:
    """Length of the longest prefix of *source* in *content*; None may hold all of it."""
    if content is None:
        return len(source)
    low, high = 0, len(source)
    while low < high:
        middle = (low + high + 1) // 2
        if source[:middle] in content:
            low = middle
        else:
            high = middle - 1
    return low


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

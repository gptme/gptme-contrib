"""Book chunker — splits raw text into BM25-searchable BookDocument passages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

__all__ = ["BookDocument", "estimate_tokens", "parse_book_text"]


@dataclass
class BookDocument:
    """A chunked passage from a reference book.

    Each instance is one BM25-searchable chunk of ~800-1200 tokens carrying
    enough provenance (chapter/section/url/license) to cite the source.
    """

    source: str  # short slug, e.g. "sicp", "ostep"
    title: str  # full book title
    chapter: str  # nearest chapter/heading, "" if unknown
    section: str  # nearest sub-section heading, "" if unknown
    content: str  # the chunk text (~800-1200 tokens)
    url: str  # source URL for citation
    license: str = "unknown"  # e.g. "CC BY-SA 4.0"
    page: int | None = None  # page number if known
    metadata: dict = field(default_factory=dict)


# English prose averages ~0.75 words per token, so tokens ≈ words / 0.75.
_WORDS_PER_TOKEN = 0.75

# Headings that introduce retrieval noise — skip their bodies.
_BOOK_NOISE_RE = re.compile(
    r"^\s*(exercises?|bibliography|references|index|acknowledg)", re.IGNORECASE
)
# Markdown ATX headers: capture level + text. CommonMark allows up to three
# leading spaces; four or more is an indented code block, where a leading "#"
# is a comment, not a heading. A closing "#" run is only stripped when
# whitespace precedes it, so "C#" and "F#" keep their "#".
_BOOK_HEADER_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)(?:\s+#+)?\s*$")
# Numbered section headers like "2.1.3 Foo" (chapter-style "1 Foo" excluded —
# too easily confused with ordinary numbered prose).
_BOOK_NUMBERED_RE = re.compile(r"^(\d+(?:\.\d+)+)\s+\S.*$")
# Number words accepted as chapter numbers, so "Chapter One" and "Part Two"
# stay chapters. A number (digit, Roman, or word) is required so prose like
# "Part of the problem ..." is not treated as a chapter marker.
_CHAPTER_NUMBER_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    "fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|"
    "fifty|sixty|seventy|eighty|ninety|hundred"
)
# Prose chapter markers ("Chapter 2: ...", "Part I ...", "Chapter One").
_BOOK_CHAPTER_RE = re.compile(
    rf"^(chapter|part)\s+(\d+|[ivxlc]+|(?:{_CHAPTER_NUMBER_WORDS}))\b", re.IGNORECASE
)
# Fenced code blocks: ``` or ~~~ (three or more), indented by at most three
# spaces like any other CommonMark block construct. Content inside is code, so
# a leading "#" there is a comment, not a heading.
_BOOK_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


# Lower-case words a title-case heading may still contain.
_TITLE_MINOR_WORDS = frozenset(
    "a an and as at but by for from in into nor of off on onto or out over per "
    "the to up upon via vs with".split()
)


def _wraps_sentence(line: str) -> bool:
    """Conservative evidence of a wrap: a connecting word or comma/semicolon.

    An arbitrary lower-case ending is ambiguous (captions, code, unpunctuated
    instructions). Prefer retaining a chapter boundary in those cases.
    Indented code, list items and page labels end independently of prose.
    """
    if line.expandtabs(4).startswith("    "):
        return False
    if re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", line):
        return False
    # Standalone Roman page numbers in book dumps are labels, not prose.
    if re.fullmatch(r"[ivxlcdm]+", line.strip(), re.IGNORECASE):
        return False
    words = line.split()
    return bool(words) and (words[-1] in _TITLE_MINOR_WORDS or line.rstrip()[-1:] in (",", ";"))


def _chapter_marker(line: str, *, continues_prose: bool = False) -> str | None:
    """Return ``line`` if it looks like a prose chapter heading, else None.

    A number token after "chapter"/"part" is not enough: hard-wrapped prose
    such as "Chapter 3 showed how lists are mutable, so", "Part one of the
    solution is to copy the list" or "Chapter 3 - the interpreter walks the
    AST" also starts that way. Require the first letter of whatever follows
    the number to be capitalised, i.e. a title rather than a sentence
    continuation.

    A capital is not enough either when the line wraps an unfinished sentence
    (``continues_prose``): "as shown in / Chapter 2. The evaluator applies
    procedures" or "Chapter 2 I argued that". There two or more all-lower-case
    words that are not articles, conjunctions or short prepositions make it
    prose. One is tolerated, so headings like "Working with git" survive.
    """
    m = _BOOK_CHAPTER_RE.match(line)
    if not m:
        return None
    rest = line[m.end() :].strip()
    first_alpha = next((c for c in rest if c.isalpha()), "")
    if first_alpha.islower():
        return None
    if continues_prose:
        lower = 0
        for word in rest.split():
            letters = "".join(c for c in word if c.isalpha())
            if letters.islower() and letters not in _TITLE_MINOR_WORDS:
                lower += 1
        if lower >= 2:
            return None
    return line


def _fence_open(raw_line: str) -> str | None:
    """Return the fence run if ``raw_line`` can open a fenced code block."""
    fm = _BOOK_FENCE_RE.match(raw_line)
    if not fm:
        return None
    run, tail = fm.groups()
    # Backtick info strings cannot themselves contain backticks.
    if run[0] == "`" and "`" in tail:
        return None
    return run


def _fence_closes(raw_line: str, run: str) -> bool:
    """A close uses the opening character, is at least as long as the opening
    run, and has only spaces/tabs after it. Other runs are literal code."""
    fm = _BOOK_FENCE_RE.match(raw_line)
    if not fm:
        return False
    close, tail = fm.groups()
    return close[0] == run[0] and len(close) >= len(run) and not tail.strip(" \t")


def _next_closes(lines: list[str], runs: list[tuple[int, str]]) -> list[int | None]:
    """For each run, the position in ``runs`` of the first later run that closes it.

    One backward pass with a Fenwick tree per fence character, indexed by
    descending run length, answers "nearest later close at least this long" in
    O(log n). Scanning forward from every unclosed opener was quadratic.
    """
    size = max((len(run) for _, run in runs), default=0)
    trees: dict[str, list[int]] = {}
    nearest: list[int | None] = [None] * len(runs)
    missing = len(runs)
    for pos in range(len(runs) - 1, -1, -1):
        line_idx, run = runs[pos]
        tree = trees.setdefault(run[0], [missing] * (size + 1))
        # Lengths >= len(run) are the prefix 1..k when indexed by size - length + 1.
        k, best = size - len(run) + 1, missing
        while k > 0:
            best = min(best, tree[k])
            k -= k & -k
        nearest[pos] = best if best < missing else None
        # A run with a blank tail closes any earlier same-char run no longer than it.
        if _fence_closes(lines[line_idx], run[0]):
            k = size - len(run) + 1
            while k <= size:
                tree[k] = min(tree[k], pos)
                k += k & -k
    return nearest


def _closed_fences(lines: list[str]) -> dict[int, int]:
    """Map each fence-opening line index to the index of its closing line.

    Unlike CommonMark, an opener with no close before the end of input is not a
    fence. In plain-text and PDF dumps a lone "~~~~" run is a decorative
    separator far more often than a code block that runs to the end of the
    book, and treating it as one would stop all later heading detection; after
    an "Exercises" heading it would silently drop every later chapter.
    """
    # Every close is also a valid opener, so only these lines need scanning.
    runs = [(i, run) for i, raw in enumerate(lines) if (run := _fence_open(raw))]
    next_close = _next_closes(lines, runs)
    fences: dict[int, int] = {}
    pos = 0
    while pos < len(runs):
        start, run = runs[pos]
        close = next_close[pos]
        if close is None:
            pos += 1
            continue
        fences[start] = runs[close][0]
        pos = close + 1
    return fences


def estimate_tokens(text: str) -> int:
    """Estimate token count using a words-per-token heuristic."""
    words = len(text.split())
    return max(1, round(words / _WORDS_PER_TOKEN)) if words else 0


def parse_book_text(
    text: str,
    *,
    source: str,
    title: str,
    url: str,
    license: str = "unknown",
    target_tokens: int = 1000,
    overlap_tokens: int = 100,
    min_chunk_tokens: int = 50,
) -> list[BookDocument]:
    """Chunk raw book text into overlapping BookDocument passages.

    Strategy:
    - Track the active chapter/section from markdown or numbered headers.
    - Hard-split at chapter boundaries; size-split long runs at ~target_tokens
      with overlap_tokens of carry-over to preserve boundary context.
    - Skip exercise/bibliography/index bodies (noise for retrieval).
    - Drop trailing fragments below min_chunk_tokens.
    """
    target_words = max(1, round(target_tokens * _WORDS_PER_TOKEN))
    overlap_words = max(0, round(overlap_tokens * _WORDS_PER_TOKEN))
    min_words = max(1, round(min_chunk_tokens * _WORDS_PER_TOKEN))
    if overlap_words >= target_words:
        # The carried overlap would already fill a chunk, so every new word
        # would emit another near-identical chunk.
        raise ValueError(
            f"overlap_tokens ({overlap_tokens}) must be smaller than "
            f"target_tokens ({target_tokens})"
        )

    docs: list[BookDocument] = []
    buf: list[str] = []
    # Words added since the last emit. A buffer with none holds only carried
    # overlap, which must not become a chunk of its own.
    fresh = 0
    buf_chapter = ""
    buf_section = ""
    chapter = ""
    section = ""
    skipping = False

    def emit(*, keep_overlap: bool) -> None:
        nonlocal buf, fresh
        if fresh and len(buf) >= min_words:
            docs.append(
                BookDocument(
                    source=source,
                    title=title,
                    chapter=buf_chapter,
                    section=buf_section,
                    content=" ".join(buf),
                    url=url,
                    license=license,
                )
            )
            buf = buf[-overlap_words:] if (keep_overlap and overlap_words) else []
            fresh = 0
        elif not keep_overlap:
            buf = []
            fresh = 0

    lines = text.splitlines()
    fences = _closed_fences(lines)
    # Index of the line closing the fenced block we are inside, if any.
    fence_end: int | None = None
    # Include skipped body text: a wrapped reference must not end skipping.
    # _wraps_sentence excludes independent list items and page labels.
    last_body: int | None = None
    for i, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue

        if fence_end is None and i in fences:
            fence_end = fences[i]
            continue
        if i == fence_end:
            fence_end = None
            continue

        header_text: str | None = None
        is_chapter = False
        # Inside a fenced code block nothing is a heading: a column-0
        # "# comment" in a listing is code, not an H1 chapter.
        if fence_end is None:
            # Markdown headers may be indented by up to three spaces; deeper
            # indentation means a code listing, where "# ..." is a comment.
            hm = _BOOK_HEADER_RE.match(raw_line)
            if hm:
                header_text = hm.group(2).strip()
                is_chapter = len(hm.group(1)) <= 2
            elif _chapter_marker(
                line,
                continues_prose=last_body == i - 1 and _wraps_sentence(lines[i - 1]),
            ):
                header_text, is_chapter = line, True
            elif _BOOK_NUMBERED_RE.match(line):
                header_text, is_chapter = line, False

        if header_text is not None:
            skipping = bool(_BOOK_NOISE_RE.match(header_text))
            if is_chapter:
                emit(keep_overlap=False)
                chapter, section = header_text, ""
            else:
                emit(keep_overlap=True)
                section = header_text
            buf_chapter, buf_section = chapter, section
            continue

        last_body = i
        if skipping:
            continue

        if not buf:
            buf_chapter, buf_section = chapter, section
        for word in line.split():
            buf.append(word)
            fresh += 1
            if len(buf) >= target_words:
                emit(keep_overlap=True)
                if not buf:
                    buf_chapter, buf_section = chapter, section

    emit(keep_overlap=False)
    return docs

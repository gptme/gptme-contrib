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

# Headings that introduce retrieval noise — skip their bodies. "Index" and
# "References" also open ordinary content headings ("Indexing", "Index
# Structures", "References and Borrowing"), so those two must be the whole
# heading, apart from a few back-matter forms. When in doubt, index: a dropped
# section cannot be searched and leaves no trace.
_BOOK_NOISE_RE = re.compile(
    r"""^\s*(?:
        exercises?\b
        | bibliography\b
        | acknowledge?ments?\b
        | references
          (?:\s+(?:and|&)\s+(?:further\s+reading|notes|bibliography))?
          (?:\s+(?:for|to)\s+(?:this\s+)?(?:chapter|part|section)\b.*)?
          [\W\d]*$
        | index
          (?:\s+of\s+(?:terms|names|authors|subjects|symbols))?
          [\W\d]*$
    )""",
    re.IGNORECASE | re.VERBOSE,
)
# Markdown ATX headers: capture level + text. CommonMark allows up to three
# leading spaces; four or more is an indented code block, where a leading "#"
# is a comment, not a heading. A closing "#" run is only stripped when
# whitespace precedes it, so "C#" and "F#" keep their "#".
_BOOK_HEADER_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)(?:\s+#+)?\s*$")
# Numbered section headers like "2.1.3 Foo" (chapter-style "1 Foo" excluded —
# too easily confused with ordinary numbered prose).
_BOOK_NUMBERED_RE = re.compile(r"^(\d+(?:\.\d+)+)\s+(\S.*)$")
# Two spaces or a tab inside a title are the column gap of a table row.
_COLUMN_GAP_RE = re.compile(r"\t|\S {2,}\S")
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


def _chapter_marker(line: str) -> str | None:
    """Return ``line`` if it looks like a prose chapter heading, else None.

    A number token after "chapter"/"part" is not enough: hard-wrapped prose
    such as "Chapter 3 showed how lists are mutable, so", "Part one of the
    solution is to copy the list" or "Chapter 3 - the interpreter walks the
    AST" also starts that way. Require the first letter of whatever follows
    the number to be capitalised, i.e. a title rather than a sentence
    continuation.
    """
    m = _BOOK_CHAPTER_RE.match(line)
    if not m:
        return None
    rest = line[m.end() :].strip()
    first_alpha = next((c for c in rest if c.isalpha()), "")
    if first_alpha.islower():
        return None
    return line


_SENTENCE_END_RE = re.compile(r"[.!?:][\"'”’»)\]*_]*$")


def _continues_unfinished_line(prev_line: str | None) -> bool:
    """True if ``prev_line`` is body text that stops mid-sentence.

    Such a line directly above a "Chapter N ..." marker (no blank line
    between) means the marker may be a hard-wrapped continuation of the
    sentence, not a heading. Decided by structure only: adjacency plus
    missing sentence-ending punctuation, no word lists.
    """
    if prev_line is None:
        return False
    prev = prev_line.strip()
    return bool(prev) and not _SENTENCE_END_RE.search(prev)


# A wrapped line fills most of the source's line width; a heading or list item
# above a marker is far shorter. Measured against the 90th-percentile body line
# so a few long outliers (URLs, unwrapped paragraphs) do not set the width.
_WRAP_WIDTH_PERCENTILE = 0.9
_WRAP_FILL_RATIO = 0.7
_LETTER_WORD_RE = re.compile(r"[^\W\d_]+")


def _wrap_width(lines: list[str], fences: dict[int, int]) -> int:
    """Typical full-line width of the body text outside fenced code."""
    fenced: set[int] = set()
    for start, end in fences.items():
        fenced.update(range(start, end + 1))
    widths = sorted(
        len(raw.strip()) for i, raw in enumerate(lines) if i not in fenced and raw.strip()
    )
    if not widths:
        return 0
    return widths[min(len(widths) - 1, int(len(widths) * _WRAP_WIDTH_PERCENTILE))]


def _reads_as_sentence(marker: str) -> bool:
    """True if the words after "Chapter N" read as a sentence, not a title.

    Titles capitalise their content words ("Chapter 2: Core Concepts");
    a sentence fragment has lowercase ones ("Chapter 2. The evaluator
    applies procedures"). Only words of four or more letters count, so
    short function words in a title ("Chapter 2 Lists and Trees") are
    not mistaken for prose. No word list: capitalisation alone. This is
    ambiguous for titles containing longer lowercase prepositions (e.g.
    "Building Abstractions with Data"); under wrapped-looking layout they
    stay body text, preserving their words but not a chapter boundary.
    """
    m = _BOOK_CHAPTER_RE.match(marker)
    rest = marker[m.end() :] if m else marker
    return any(len(w) >= 4 and w[0].islower() for w in _LETTER_WORD_RE.findall(rest))


def _is_wrapped_continuation(
    line: str, prev_line: str | None, prev_body: bool, wrap_width: int
) -> bool:
    """True if a chapter-looking ``line`` is a hard-wrapped sentence fragment.

    Needs both layout and wording evidence, because either alone misfires:
    the line above is body text that stops mid-sentence *and* fills the
    source's line width (it was broken by wrapping, not by the author ending
    a list item or title), and the marker's own words read as a sentence.
    """
    if not (prev_body and prev_line is not None):
        return False
    if not _continues_unfinished_line(prev_line):
        return False
    if len(prev_line.strip()) < _WRAP_FILL_RATIO * wrap_width:
        return False
    return _reads_as_sentence(line)


def _is_numbered_heading(
    line: str, prev_line: str | None, prev_body: bool, wrap_width: int
) -> bool:
    """True if ``line`` is a section heading like "2.1.3 Foo".

    A wrapped sentence ("... written for Python / 2.7 treat print as ...") or a
    table row ("0.5   roundrobin   quantum") can start with a decimal too. When
    in doubt it is body text: a missed heading costs a label, a false one takes
    the words out of the text.
    """
    m = _BOOK_NUMBERED_RE.match(line)
    if not m:
        return False
    title = m.group(2)
    if title[0].islower() or _COLUMN_GAP_RE.search(title):
        return False
    return not _is_wrapped_continuation(line, prev_line, prev_body, wrap_width)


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
        # Build each character's tree once: ``setdefault`` would allocate and
        # discard a ``size``-slot list per run when one long fence sets ``size``.
        if (tree := trees.get(run[0])) is None:
            tree = trees[run[0]] = [missing] * (size + 1)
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


def _decorative_tilde(lines: list[str], index: int, run: str) -> bool:
    """A bare tilde run set off by blank lines is a scene break, not an opener.

    Code starts on the line after its fence, so an opening ``~~~`` followed by
    a blank line, and preceded by one, is far more likely a decorative
    separator. Two such breaks would otherwise pair up and hide every heading
    between them. Only a pair of these is discarded; a non-decorative close
    keeps a blank-first-line code block intact.
    """
    if run[0] != "~" or not _fence_closes(lines[index], run):
        return False
    before = lines[index - 1] if index > 0 else ""
    after = lines[index + 1] if index + 1 < len(lines) else ""
    return not before.strip() and not after.strip()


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
    decorative_closes: set[int] = set()
    pos = 0
    while pos < len(runs):
        if pos in decorative_closes:
            pos += 1
            continue
        start, run = runs[pos]
        close = next_close[pos]
        if close is None:
            pos += 1
            continue
        if _decorative_tilde(lines, start, run) and _decorative_tilde(
            lines, runs[close][0], runs[close][1]
        ):
            # Neither separator may reopen later, but still scan intervening
            # runs so real code fences between scene breaks stay recognised.
            decorative_closes.add(close)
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
    # The section of the newest words in the buffer.
    last_section = ""
    chapter = ""
    section = ""
    skipping = False
    # The previous non-blank line was body text (not a heading or fence).
    prev_body = False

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
    wrap_width = _wrap_width(lines, fences)
    # Index of the line closing the fenced block we are inside, if any.
    fence_end: int | None = None
    for i, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue

        if fence_end is None and i in fences:
            fence_end = fences[i]
            prev_body = False
            continue
        if i == fence_end:
            fence_end = None
            prev_body = False
            continue

        header_text: str | None = None
        is_chapter = False
        keep_marker_words = False
        # Inside a fenced code block nothing is a heading: a column-0
        # "# comment" in a listing is code, not an H1 chapter.
        if fence_end is None:
            # Markdown headers may be indented by up to three spaces; deeper
            # indentation means a code listing, where "# ..." is a comment.
            hm = _BOOK_HEADER_RE.match(raw_line)
            if hm:
                header_text = hm.group(2).strip()
                is_chapter = len(hm.group(1)) <= 2
            elif (
                not skipping
                and _chapter_marker(line)
                and _is_wrapped_continuation(
                    line, lines[i - 1] if i else None, prev_body, wrap_width
                )
            ):
                # Prose that merely starts "Chapter N": all words stay body
                # and the current chapter keeps its label.
                pass
            elif _chapter_marker(line):
                header_text, is_chapter = line, True
                # A marker directly under an unfinished body line may be a
                # wrapped sentence. Still start the chapter (a real heading
                # must end an Exercises skip), but keep the marker's words
                # as body too so none are lost either way.
                keep_marker_words = prev_body and _continues_unfinished_line(
                    lines[i - 1] if i else None
                )
            elif _is_numbered_heading(line, lines[i - 1] if i else None, prev_body, wrap_width):
                header_text, is_chapter = line, False

        if header_text is not None:
            skipping = bool(_BOOK_NOISE_RE.match(header_text))
            if is_chapter:
                emit(keep_overlap=False)
                chapter, section = header_text, ""
            else:
                emit(keep_overlap=True)
                section = header_text
            if not fresh:
                buf_chapter, buf_section = chapter, section
                last_section = section
            prev_body = keep_marker_words and not skipping
            if not prev_body:
                continue
            body_words = line.split()
        else:
            prev_body = True
            body_words = line.split()
            if skipping:
                continue

        if not buf:
            buf_chapter, buf_section = chapter, section
        elif section != last_section:
            # The words kept from an earlier section were too few for a chunk
            # of their own. They share this one, so cite both.
            buf_section = " / ".join(s for s in (buf_section, section) if s)
        last_section = section
        for word in body_words:
            buf.append(word)
            fresh += 1
            if len(buf) >= target_words:
                emit(keep_overlap=True)
                if not fresh:
                    buf_chapter, buf_section = chapter, section

    emit(keep_overlap=False)
    return docs

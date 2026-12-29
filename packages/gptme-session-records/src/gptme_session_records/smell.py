"""Lightweight, regex-based "LLM smell" detector for session journal prose.

This is a stdlib-only, agent-agnostic heuristic that scans text for recognizable
tells of bland AI output (hedging filler, ChatGPT vocabulary tics, negative
parallelism, canned enthusiasm, em-dash abuse). The intent is a low-cost supplement
to the LLM-judge session-quality signal — it catches a stylistic dimension (blandness /
voice drift) that a judge trained on the same distribution tends to overlook.

Exposed as :func:`detect_smells` for inline use during :func:`post_session`, and as
:func:`compute_smell_score` for the one-call wrapper used by external callers.

Originally extracted from Bob-local ``scripts/analysis/llm_smell_detector.py``
(idea backlog #382, Phase 1). This copy is the canonical pattern table and
scorer: overlap-aware hit counting, staccato cadence, opener/rhetorical/jargon
tells, and the tapestry-of lookahead so "tapestry" and "tapestry of" do not
double-count. Agent-local scripts should import this module rather than keep a
fork.

Scoring: each pattern carries a weight reflecting how strongly it signals
machine-generated blandness. High-confidence tells ("delve", "tapestry",
canned openers, negative parallelism) are weighted heavily; words that also
appear in legitimate technical writing ("robust", "leverage", "crucial") are
weighted low so normal engineering prose does not score as smelly. The headline
``weighted_score`` is weighted hits per 1000 words, so it is comparable across
texts of different lengths.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

# (category, weight, regex_source, label)
# weight: 3 = high-confidence tell, 2 = moderate, 1 = soft (overlaps legit prose)
_RAW_PATTERNS: list[tuple[str, int, str, str]] = [
    # --- Hedging / filler openers (high confidence) ---
    (
        "hedging",
        3,
        r"\bit(?:'s| is) worth (?:noting|mentioning)\b",
        "it's worth noting",
    ),
    (
        "hedging",
        3,
        r"\bit(?:'s| is) important to (?:note|remember|understand)\b",
        "it's important to note",
    ),
    ("hedging", 2, r"\bneedless to say\b", "needless to say"),
    ("hedging", 2, r"\bthat (?:being |)said,?\b", "that said"),
    ("hedging", 2, r"\bat the end of the day\b", "at the end of the day"),
    # --- ChatGPT vocabulary tics (high confidence) ---
    ("vocab_strong", 3, r"\bdelv(?:e|ing|es)\b", "delve"),
    ("vocab_strong", 3, r"\btapestr(?:y|ies)\b(?!\s+of\b)", "tapestry"),
    ("vocab_strong", 3, r"\b(?:a |)testament to\b", "testament to"),
    ("vocab_strong", 3, r"\bin the realm of\b", "in the realm of"),
    (
        "vocab_strong",
        3,
        r"\bnavigat(?:e|ing) the (?:complexit|landscape|intricac)",
        "navigate the complexities",
    ),
    ("vocab_strong", 3, r"\bever-(?:evolving|changing|growing)\b", "ever-evolving"),
    ("vocab_strong", 2, r"\b(?:rich |)tapestry of\b", "tapestry of"),
    ("vocab_strong", 2, r"\bunderscor(?:e|es|ing)\b", "underscore"),
    ("vocab_strong", 2, r"\bshowcas(?:e|es|ing)\b", "showcase"),
    ("vocab_strong", 2, r"\bboast(?:s|ing|)\b", "boasts"),
    ("vocab_strong", 2, r"\bgame[- ]chang(?:er|ing)\b", "game-changer"),
    # --- Soft vocab (overlaps legitimate technical writing) ---
    ("vocab_soft", 1, r"\bleverag(?:e|es|ing)\b", "leverage"),
    ("vocab_soft", 1, r"\brobust\b", "robust"),
    ("vocab_soft", 1, r"\bseamless(?:ly|)\b", "seamless"),
    ("vocab_soft", 1, r"\bcrucial\b", "crucial"),
    ("vocab_soft", 1, r"\bpivotal\b", "pivotal"),
    ("vocab_soft", 1, r"\bcomprehensive\b", "comprehensive"),
    ("vocab_soft", 1, r"\bintricate\b", "intricate"),
    ("vocab_soft", 1, r"\bmeticulous(?:ly|)\b", "meticulous"),
    # --- Negative parallelism (high confidence) ---
    (
        "parallelism",
        3,
        r"\bit(?:'s| is) not just .{1,40}?,? (?:it(?:'s| is)|but)\b",
        "it's not just X, it's Y",
    ),
    (
        "parallelism",
        3,
        r"\bisn(?:'t| not) (?:merely|just) .{1,40}? but\b",
        "isn't merely X but Y",
    ),
    ("parallelism", 2, r"\bnot only .{1,40}? but (?:also|)\b", "not only X but also Y"),
    # --- Canned enthusiasm / assistant voice (high confidence) ---
    (
        "enthusiasm",
        3,
        r"(?:^|\.\s+)(?:Certainly|Absolutely|Of course)[!,]",
        "Certainly!/Absolutely!",
    ),
    ("enthusiasm", 3, r"\bgreat question\b", "great question"),
    ("enthusiasm", 3, r"\bI(?:'d| would) be (?:happy|glad) to\b", "I'd be happy to"),
    ("enthusiasm", 2, r"\bI hope this helps\b", "I hope this helps"),
    # Exclude "deep dive"/"deep-dive into": those are the `deep dive` tell and
    # would otherwise be charged twice for one phrase (the spans partially
    # overlap, so containment-based de-duplication cannot see it).
    ("enthusiasm", 2, r"(?<!deep )(?<!deep-)\bdive (?:in|into)\b", "dive in"),
    # --- Canned conclusions ---
    ("conclusion", 2, r"\bin conclusion\b", "in conclusion"),
    ("conclusion", 2, r"\bin summary\b", "in summary"),
    ("conclusion", 2, r"\bto sum (?:up|it up)\b", "to sum up"),
    ("conclusion", 1, r"(?:^|\n)\s*Overall,", "Overall,"),
    # --- Transition overuse (soft; counted, density matters) ---
    ("transition", 1, r"(?:^|\n)\s*Moreover,", "Moreover,"),
    ("transition", 1, r"(?:^|\n)\s*Furthermore,", "Furthermore,"),
    ("transition", 1, r"(?:^|\n)\s*Additionally,", "Additionally,"),
    # --- Throat-clearing openers (announce the point instead of stating it) ---
    # Sourced from the stop-slop skill (hardikpandya/stop-slop, references/
    # phrases.md). High-confidence forms only; the broad "here's what/why"
    # construction is kept soft since it overlaps direct journal prose.
    ("opener", 3, r"\bhere(?:'s| is) the thing\b", "here's the thing"),
    ("opener", 3, r"\bthe uncomfortable truth is\b", "the uncomfortable truth is"),
    ("opener", 3, r"\blet me be clear\b", "let me be clear"),
    ("opener", 3, r"\bmake no mistake\b", "make no mistake"),
    ("opener", 2, r"\bthe truth is,", "the truth is,"),
    ("opener", 2, r"\bit turns out\b", "it turns out"),
    ("opener", 1, r"\bhere(?:'s| is) (?:why|what|how)\b", "here's why/what/how"),
    # --- Rhetorical setups (announce insight rather than deliver it) ---
    ("rhetorical", 3, r"\bhere(?:'s| is) what I mean\b", "here's what I mean"),
    ("rhetorical", 3, r"\blet that sink in\b", "let that sink in"),
    (
        "rhetorical",
        3,
        r"\b(?:this|that) cannot be overstated\b",
        "cannot be overstated",
    ),
    ("rhetorical", 2, r"\bthink about it\b", "think about it"),
    ("rhetorical", 2, r"\band that(?:'s| is) okay\b", "and that's okay"),
    # --- Negative parallelism (more variants of the telegraphed reversal) ---
    (
        "parallelism",
        3,
        r"\bthe (?:answer|question|problem|point|issue) (?:isn(?:'t| not)|is not) [^.!?\n]{1,40}?, it(?:'s| is)\b",
        "the answer isn't X, it's Y",
    ),
    (
        "parallelism",
        2,
        r"\bstops being .{1,40}? and starts being\b",
        "stops being X, starts being Y",
    ),
    # --- Business jargon (moderate; replace with plain language) ---
    ("jargon", 2, r"\bdeep[- ]dive\b", "deep dive"),
    ("jargon", 2, r"\bcircle back\b", "circle back"),
    ("jargon", 2, r"\bdouble down\b", "double down"),
    ("jargon", 2, r"\btake a step back\b", "take a step back"),
    ("jargon", 2, r"\blean(?:ing|s|) into\b", "lean into"),
    ("jargon", 2, r"\blow[- ]hanging fruit\b", "low-hanging fruit"),
    ("jargon", 1, r"\bmoving forward\b", "moving forward"),
    # --- Vague declaratives (announce importance without the specific thing) ---
    (
        "vague",
        2,
        r"\bthe implications are (?:significant|clear|profound|vast)\b",
        "the implications are significant",
    ),
    ("vague", 2, r"\bthe stakes are high\b", "the stakes are high"),
]

_COMPILED = [
    (cat, weight, re.compile(src, re.IGNORECASE | re.MULTILINE), label)
    for cat, weight, src, label in _RAW_PATTERNS
]

# Em-dash abuse is handled separately as a density metric rather than a phrase.
_EM_DASH = re.compile(r"\s—\s|\w—\w|—")
_WORD = re.compile(r"\b\w+\b")

# Structural smell: "staccato cadence" — runs of consecutive very short
# sentences ("It had no preference for symmetry. No aesthetic prior. No
# instinct to preserve harmony."). A common LLM prose tell that lexical
# phrase-matching cannot catch, flagged as a top smell in the HN-front-page
# survey https://shvbsle.in/various-llm-smells/ (2026-05-28). Detected as a
# density metric like em-dash abuse rather than a phrase pattern.
_STACCATO_MAX_WORDS = 6  # a sentence this short or shorter is "punchy"
_STACCATO_MIN_RUN = 3  # this many short sentences in a row = one staccato run
# A single three-sentence status signoff ("Tests pass. CI is green. Merged the
# PR.") in a short journal is not a recurring staccato cadence.
_STACCATO_MIN_RUNS = 2
# Cadence needs a passage to be meaningful. On a short status note ("Tests pass.
# CI is green. Merged the PR.") one three-sentence run is the whole text, so the
# per-1000-words normalisation would saturate the score at the "heavy LLM voice"
# ceiling. Below this many prose words, cadence is not assessed at all.
_STACCATO_MIN_PROSE_WORDS = 100
# Sentence boundaries are "punctuation followed by whitespace"; a boundary is
# ignored when the previous token is a common abbreviation or a single-letter
# initial, so "e.g. the map" / "vs. the live one" don't become tiny fragments.
_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+")
_ABBREVIATIONS = frozenset(
    {
        "e.g",
        "i.e",
        "vs",
        "etc",
        "cf",
        "approx",
        "fig",
        "al",
        "dr",
        "mr",
        "ms",
        "mrs",
        "prof",
        "st",
    }
)
# Markdown structure dropped before prose sentence analysis so bullet lists,
# headings, blockquotes, and table rows don't masquerade as clipped sentences.
_NON_PROSE_LINE = re.compile(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\|)")
# The subset of those that can hold further paragraphs after a blank line.
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s)")
# Marker and the spaces after it: their width puts the item's content column.
_LIST_MARKER = re.compile(r"^\s*([-*+]|\d+[.)])( +)")


def _list_content_col(expanded: str, indent: int) -> int:
    """Column where a list item's text starts (tabs already expanded).

    A paragraph after a blank line stays in the item only when indented to this
    column. CommonMark counts 1-4 spaces after the marker; 5 or more (or none)
    is an indented code block / empty item, so the content starts 1 after it.
    """
    m = _LIST_MARKER.match(expanded)
    if not m:
        return indent + 2
    spaces = len(m.group(2))
    return indent + len(m.group(1)) + (spaces if spaces <= 4 else 1)


# A fence opens with 3+ backticks or tildes and only closes with the same
# character and at least the same length, so tilde fences and four-backtick
# examples are honoured (a shorter inner fence does not end the outer block).
# The closing line must be the marker alone: "```python" inside a ```text block
# is content, not a close. A backtick fence's info string cannot contain
# backticks, so a line starting with an inline ```span``` opens nothing.
_FENCE = re.compile(r"^\s*(`{3,}(?=[^`]*$)|~{3,})")
_FENCE_CLOSE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")


def _ends_with_abbreviation(sentence: str) -> bool:
    """True if the sentence ends in a common abbreviation or an initial."""
    match = re.search(r"(\S+)$", sentence)
    if not match:
        return False
    # A leading bracket or quote stays attached to the last token, so "(e.g."
    # must be read as "e.g" — parenthesised abbreviations are the common form.
    raw = match.group(1).lstrip("([{'\"`").rstrip(".")
    token = raw.lower()
    if token in _ABBREVIATIONS:
        # "12 ms." ends a sentence: a unit after a number is not the title "Ms".
        if token == "ms" and re.search(r"\d+\s+ms\.?$", sentence):
            return False
        return True
    # Only a capital letter is an initial ("J. Smith"). A digit ("bug 3."), the
    # pronoun "I" ("So did I.") or a lowercase word ending in a letter are not,
    # and gluing the next sentence on would hide a staccato run.
    return len(raw) == 1 and raw.isalpha() and raw.isupper() and raw != "I"


def _split_sentences(prose: str) -> list[str]:
    """Split prose into sentences, keeping abbreviations inside their sentence."""
    sentences: list[str] = []
    for chunk in _SENTENCE_BOUNDARY.split(prose):
        if sentences and _ends_with_abbreviation(sentences[-1]):
            sentences[-1] = f"{sentences[-1]} {chunk}"
        else:
            sentences.append(chunk)
    return [s for s in sentences if s.strip()]


def _prose_blocks(text: str) -> list[list[str]]:
    """Split text into blocks of contiguous prose lines.

    Code fences (backtick or tilde, any length), headings, list items (with
    their indented continuation lines and paragraphs), blockquotes, tables and
    blank lines end a block. Cadence streaks do not cross a block boundary: a
    heading-separated journal where every section is one sentence must not read
    as one run of clipped sentences.
    """
    blocks: list[list[str]] = []
    current: list[str] = []
    fence: tuple[str, int] | None = None
    # Indented lines right after a list item, quote, heading or table continue
    # it, up to a blank line. A list item also owns later paragraphs that are
    # indented to its content column.
    in_block = False
    item_col: int | None = None  # marker column of the outermost open item
    content_col = 0  # column where that item's text starts
    for line in text.splitlines():
        stripped = line.strip()
        if fence is not None:
            close = _FENCE_CLOSE.match(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= fence[1]:
                fence = None
            continue
        fence_match = _FENCE.match(line)
        expanded = line.expandtabs(4)  # Markdown counts a tab as 4 columns
        indent = len(expanded) - len(expanded.lstrip(" "))
        outside_item = item_col is not None and indent < content_col
        if fence_match:
            fence = (fence_match.group(1)[0], len(fence_match.group(1)))
            if current:
                blocks.append(current)
                current = []
            # A fence indented under four columns is never a lazy continuation
            # of a quote, heading or table row, so it ends them. From four
            # columns it is an indented code block or a lazy continuation, and
            # the text after it still belongs to the quote or heading.
            # A list item's own fence is still covered by item_col.
            if indent < 4:
                in_block = False
            if outside_item:
                item_col = None
            continue
        if not stripped or _NON_PROSE_LINE.match(line):
            if current:
                blocks.append(current)
                current = []
            in_block = bool(stripped)
            if _LIST_ITEM.match(line):
                if item_col is None or indent <= item_col:
                    item_col = indent
                    content_col = _list_content_col(expanded, indent)
            elif stripped and outside_item:
                item_col = None
            continue
        if indent and (in_block or (item_col is not None and not outside_item)):
            continue  # continuation of the previous list item or quote
        in_block = False
        item_col = None
        current.append(stripped)
    if current:
        blocks.append(current)
    return blocks


def _count_staccato_runs(text: str) -> int:
    """Count runs of >= _STACCATO_MIN_RUN consecutive short prose sentences.

    Markdown structure (code fences, headings, list items, blockquotes,
    tables) is stripped first so structural shortness isn't mistaken for
    staccato prose, and the streak resets at each block boundary. Returns the
    number of distinct staccato runs (passages), not the number of short
    sentences — one clipped passage counts once. Callers gate on
    `_STACCATO_MIN_PROSE_WORDS` before charging for cadence.
    """
    runs = 0
    for block in _prose_blocks(text):
        sentences = _split_sentences(" ".join(block))
        streak = 0
        for sentence in sentences:
            n_words = len(_WORD.findall(sentence))
            if 0 < n_words <= _STACCATO_MAX_WORDS:
                streak += 1
                if streak == _STACCATO_MIN_RUN:
                    runs += 1  # count the passage once, when it crosses threshold
            else:
                streak = 0
    return runs


def _prose_word_count(text: str) -> int:
    """Words of prose, ignoring fenced code and Markdown structure lines."""
    return sum(len(_WORD.findall(" ".join(block))) for block in _prose_blocks(text))


# A nested variant is the same tell matched twice: a phrase and its own longer
# form ("here's what" inside "here's what I mean", "tapestry" inside
# "tapestry of"). Wide constructions such as negative parallelism (`.{1,40}?`
# bodies) also contain independent tells ("robust" inside "it's not just
# robust, it's"), which are separate smells and must stay charged. The
# discriminator is therefore structural, not a word budget: a variant extends
# the inner phrase at one of its ends, so the container starts or ends with the
# inner text. A tell sitting in the *middle* of a construction is independent,
# however few words the construction adds.


def _count_pattern_hits(text: str) -> list[tuple[str, str, int, int]]:
    """Count pattern matches, collapsing only near-identical nested variants.

    Patterns overlap by design: a phrase and its own longer form can both match
    the same words ("here's what" and "here's what I mean"). Counting both
    charges the writer twice for one tell, so a match fully contained in an
    already-kept match that is that match's prefix or suffix is discarded. The
    higher-weight (then longer) match wins; identical spans keep the first-seen
    pattern. Wider overlapping matches are kept: a distinct tell inside a
    parallelism body is a separate smell, and stacked tells should score higher,
    not lower.

    A prefix variant shares the match's start; a suffix variant shares its end.
    Both reduce to a comparison of extreme ends, so the whole pass is the sort
    plus one O(1) lookup per match — linear in matches after an O(M log M) sort.

    Returns (category, label, weight, count) tuples in `_COMPILED` order.
    """
    spans: list[tuple[int, int, int, int, str, str]] = []
    for order, (cat, weight, rx, label) in enumerate(_COMPILED):
        for m in rx.finditer(text):
            start, end = m.span()
            if start == end:  # zero-width match carries no text to charge for
                continue
            spans.append((-weight, -(end - start), start, end, cat, label))

    # A prefix variant shares this match's start and reaches further right; a
    # suffix variant shares its end and starts further left. Both are exactly
    # "same start with a kept end >= end" or "same end with a kept start <=
    # start", so two extreme-end dicts answer the nesting question in O(1).
    # Anything else that merely overlaps is an independent tell and is kept.
    max_end_by_start: dict[int, int] = {}
    min_start_by_end: dict[int, int] = {}
    counts: dict[tuple[str, str, int], int] = {}

    # Strongest first (higher weight, then longer span), so containment keeps the
    # strongest match even when the weaker one is the outer phrase.
    for neg_weight, _neg_len, start, end, cat, label in sorted(spans):
        if max_end_by_start.get(start, -1) >= end or min_start_by_end.get(end, start + 1) <= start:
            continue  # same tell charged twice under a longer variant
        max_end_by_start[start] = max(max_end_by_start.get(start, -1), end)
        min_start_by_end[end] = min(min_start_by_end.get(end, end), start)
        key = (cat, label, -neg_weight)
        counts[key] = counts.get(key, 0) + 1

    ordered: list[tuple[str, str, int, int]] = []
    for cat, weight, _rx, label in _COMPILED:
        key = (cat, label, weight)
        if key in counts:
            ordered.append((cat, label, weight, counts.pop(key)))
    return ordered


def detect_smells(text: str, *, em_dash_tolerance: float = 1.0) -> dict:
    """Scan `text` for LLM smells and return a structured report.

    Args:
        text: Text to scan.
        em_dash_tolerance: Tolerated em-dashes per 1000 words before excess
            contributes to the score. Default 1.0 (original calibration);
            raise to 5.0 for balanced mode or 8.0 for relaxed mode on
            heavy-em-dash writers.

    Returns a dict with:
      word_count, total_hits, weighted_score (weighted hits / 1000 words),
      em_dash_count, em_dash_per_1k, by_category, hits (sorted desc).
    """
    word_count = len(_WORD.findall(text))
    hits: list[dict] = []
    by_category: dict[str, int] = {}
    total_hits = 0
    weighted_total = 0

    for cat, label, weight, n in _count_pattern_hits(text):
        if n:
            hits.append({"category": cat, "label": label, "count": n, "weight": weight})
            by_category[cat] = by_category.get(cat, 0) + n
            total_hits += n
            weighted_total += n * weight

    em_dash_count = len(_EM_DASH.findall(text))
    per_1k = (1000.0 / word_count) if word_count else 0.0
    # Em-dash abuse: only the portion above a writer-specific tolerated baseline
    # contributes to the score, each at soft weight.
    tolerated = word_count * em_dash_tolerance / 1000.0
    em_excess = max(0, em_dash_count - round(tolerated))
    weighted_total += em_excess  # weight 1
    if em_excess:
        hits.append(
            {
                "category": "em_dash",
                "label": "em-dash abuse",
                "count": em_excess,
                "weight": 1,
            }
        )
        by_category["em_dash"] = em_excess
        total_hits += em_excess

    # Staccato cadence: structural density metric (see _count_staccato_runs).
    # Only assessed on a real passage; on a short status note a single run is
    # the whole text and would saturate the score.
    staccato_runs = (
        _count_staccato_runs(text) if _prose_word_count(text) >= _STACCATO_MIN_PROSE_WORDS else 0
    )
    if staccato_runs >= _STACCATO_MIN_RUNS:
        weighted_total += staccato_runs * 2  # moderate-confidence tell
        hits.append(
            {
                "category": "staccato",
                "label": "staccato cadence",
                "count": staccato_runs,
                "weight": 2,
            }
        )
        by_category["staccato"] = staccato_runs
        total_hits += staccato_runs

    hits.sort(key=lambda h: h["count"] * h["weight"], reverse=True)

    return {
        "word_count": word_count,
        "total_hits": total_hits,
        "weighted_score": round(weighted_total * per_1k, 2),
        "em_dash_count": em_dash_count,
        "em_dash_per_1k": round(em_dash_count * per_1k, 2),
        "by_category": by_category,
        "hits": hits,
    }


def compute_smell_score(journal_path: str | Path) -> float | None:
    """Read *journal_path* and return a scaled smell score (0.0–1.0).

    Returns ``None`` if the file cannot be read or is empty.  The raw
    ``weighted_score`` is exponentially scaled: a score of 0 → 0.0 (clean voice),
    ~10 → ~0.49 (moderate), ~30 → ~0.86 (heavy LLM voice).
    """
    try:
        text = Path(journal_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.strip():
        return None
    report = detect_smells(text)
    raw = report["weighted_score"]
    # Exponential approach to 1: maps raw weighted_score to 0.0-1.0 range.
    #  0    → 0.0   (clean technical prose)
    #  ~10  → ~0.49 (moderate)
    #  ~30  → ~0.86 (heavy LLM voice)
    scaled = 1.0 - math.exp(-raw / 15.0)
    return round(scaled, 4)

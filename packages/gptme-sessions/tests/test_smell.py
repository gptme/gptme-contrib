"""Tests for the regex-based LLM smell detector."""

from __future__ import annotations

from pathlib import Path

from gptme_sessions.smell import compute_smell_score, detect_smells

CLEAN_PROSE = (
    "Fixed the off-by-one in the pagination cursor. The endpoint scanned the "
    "whole JSONL file on every request, so I cached the offset index and added "
    "a regression test. CI is green and the latency dropped from 400ms to 12ms."
)

SMELLY_PROSE = (
    "It's worth noting that this is a testament to our ever-evolving tapestry "
    "of solutions. Let's delve into the realm of possibilities. It's not just a "
    "feature, it's a game-changer. In conclusion, I'd be happy to help further. "
    "Great question! Moreover, this showcases a comprehensive approach."
)


def test_detect_smells_structure():
    """detect_smells returns the documented keys."""
    report = detect_smells(CLEAN_PROSE)
    for key in (
        "word_count",
        "total_hits",
        "weighted_score",
        "em_dash_count",
        "em_dash_per_1k",
        "by_category",
        "hits",
    ):
        assert key in report
    assert report["word_count"] > 0
    assert isinstance(report["hits"], list)
    assert isinstance(report["by_category"], dict)


def test_clean_prose_scores_low():
    """Normal technical prose should produce few or no weighted hits."""
    report = detect_smells(CLEAN_PROSE)
    # "robust"/"leverage" etc. are absent here; expect a near-zero score.
    assert report["weighted_score"] == 0.0
    assert report["total_hits"] == 0


def test_smelly_prose_detected():
    """Text packed with tells should score well above clean prose."""
    clean = detect_smells(CLEAN_PROSE)
    smelly = detect_smells(SMELLY_PROSE)
    assert smelly["total_hits"] > clean["total_hits"]
    assert smelly["weighted_score"] > clean["weighted_score"]
    assert smelly["weighted_score"] > 0


def test_specific_tells_caught():
    """High-confidence tells fire on their trigger phrases."""
    labels = {h["label"] for h in detect_smells(SMELLY_PROSE)["hits"]}
    assert "delve" in labels
    assert "tapestry of" in labels
    assert "it's not just X, it's Y" in labels
    assert "it's worth noting" in labels


def test_by_category_aggregation():
    """by_category counts match the sum of per-label hit counts."""
    report = detect_smells(SMELLY_PROSE)
    for cat, total in report["by_category"].items():
        per_label = sum(h["count"] for h in report["hits"] if h["category"] == cat)
        assert per_label == total


def test_em_dash_abuse():
    """Excess em-dashes register once past the tolerated density."""
    heavy = "Word — word — word — word — word — word — word — word — word."
    report = detect_smells(heavy)
    assert report["em_dash_count"] >= 8
    assert any(h["category"] == "em_dash" for h in report["hits"])


def test_empty_text():
    """Empty input does not divide by zero."""
    report = detect_smells("")
    assert report["word_count"] == 0
    assert report["weighted_score"] == 0.0
    assert report["total_hits"] == 0


def test_compute_smell_score_range(tmp_path: Path):
    """compute_smell_score returns a value in [0, 1] for real files."""
    clean_file = tmp_path / "clean.md"
    clean_file.write_text(CLEAN_PROSE, encoding="utf-8")
    smelly_file = tmp_path / "smelly.md"
    smelly_file.write_text(SMELLY_PROSE, encoding="utf-8")

    clean_score = compute_smell_score(clean_file)
    smelly_score = compute_smell_score(smelly_file)

    assert clean_score is not None and smelly_score is not None
    assert 0.0 <= clean_score <= 1.0
    assert 0.0 <= smelly_score <= 1.0
    assert smelly_score > clean_score


def test_compute_smell_score_missing_file(tmp_path: Path):
    """A non-existent path returns None rather than raising."""
    assert compute_smell_score(tmp_path / "does-not-exist.md") is None


def test_compute_smell_score_empty_file(tmp_path: Path):
    """An empty/whitespace file returns None."""
    empty = tmp_path / "empty.md"
    empty.write_text("   \n  \n", encoding="utf-8")
    assert compute_smell_score(empty) is None


def test_bob_local_tells_are_present():
    """Opener/rhetorical/jargon tells that lived only in Bob's local table fire here."""
    text = (
        "Here's the thing. Let me be clear: we should circle back and take a "
        "deep dive. The stakes are high. And that's okay."
    )
    labels = {h["label"] for h in detect_smells(text)["hits"]}
    assert "here's the thing" in labels
    assert "let me be clear" in labels
    assert "circle back" in labels
    assert "deep dive" in labels
    assert "the stakes are high" in labels
    assert "and that's okay" in labels


def test_tapestry_of_does_not_double_count_tapestry():
    """The dedicated 'tapestry of' pattern owns that phrase; bare tapestry does not."""
    labels = {h["label"] for h in detect_smells("a rich tapestry of solutions")["hits"]}
    assert "tapestry of" in labels
    assert "tapestry" not in labels


def test_nested_variant_charged_once():
    """A phrase and its longer form are one tell, not two."""
    report = detect_smells("Here's what I mean: the cache is fine.")
    labels = [h["label"] for h in report["hits"]]
    assert "here's what I mean" in labels
    assert "here's why/what/how" not in labels


def test_stacked_tells_inside_parallelism_stay_charged():
    """A wide parallelism match must not swallow the independent tells inside it."""
    report = detect_smells("It's not just robust, it's seamless.")
    labels = {h["label"] for h in report["hits"]}
    assert "it's not just X, it's Y" in labels
    assert "robust" in labels
    assert "seamless" in labels


def test_short_parallelism_body_keeps_inner_tell():
    """A distinct tell inside a short parallelism body stays charged.

    The nesting test must not depend on how many words the outer construction
    happens to add: "not only robust but" and "not only robust but also" are
    the same sentence shape and must score the same.
    """
    for text in (
        "It's not only robust but scalable.",
        "It's not only robust but also scalable.",
        "Not only showcases but ships.",
    ):
        labels = {h["label"] for h in detect_smells(text)["hits"]}
        assert "not only X but also Y" in labels, text
        assert labels & {"robust", "showcase"}, text


def test_partial_overlap_charged_once():
    """ "deep dive into" is one jargon tell, not "deep dive" + "dive into"."""
    report = detect_smells("We should take a deep dive into the cache.")
    labels = [h["label"] for h in report["hits"]]
    assert labels.count("deep dive") == 1
    assert "dive in" not in labels
    assert report["total_hits"] == 1

    # The plain form is still detected.
    assert "dive in" in {h["label"] for h in detect_smells("Let's dive into the cache.")["hits"]}
    assert "dive in" in {h["label"] for h in detect_smells("Let's dive in.")["hits"]}


def test_short_status_note_is_not_staccato():
    """A terse status note has no lexical tells and must not hit the score ceiling."""
    text = "Tests pass. CI is green. Merged the PR."
    report = detect_smells(text)
    assert "staccato" not in report["by_category"]
    assert report["weighted_score"] < 50


def test_staccato_cadence_flagged_in_long_prose():
    """Recurring clipped passages inside a real journal still register."""
    text = (
        "The first paragraph explains the change in enough words to sound like "
        "ordinary engineering prose about a cache fix. "
        * 6
        + "It had no preference for symmetry. No aesthetic prior. No instinct to "
        "preserve harmony. "
        + "Then the middle paragraph returns to ordinary sentences of a normal length. "
        + "No fallback existed. No retry fired. No alert went out. "
        + "Then the closing paragraph returns to ordinary sentences of a normal length."
    )
    report = detect_smells(text)
    assert report["by_category"].get("staccato") == 2


def test_lone_staccato_run_in_short_journal_is_not_flagged(tmp_path: Path):
    """A single three-sentence status signoff in a short journal is not staccato."""
    body = (
        "We changed the loader so that it reads the config file once and "
        "caches the parsed result for later calls in the same process. "
        * 5
        + "Tests pass. CI is green. Merged the PR."
    )
    report = detect_smells(body)
    assert "staccato" not in report["by_category"]
    assert report["weighted_score"] == 0.0
    journal = tmp_path / "status.md"
    journal.write_text(body, encoding="utf-8")
    assert compute_smell_score(journal) == 0.0


def test_negative_parallelism_does_not_cross_sentence_boundary(tmp_path: Path):
    """Two plain status sentences must not match 'the answer isn't X, it's Y'."""
    for plain in (
        "The issue is not fixed yet. It is tracked in the follow-up.",
        "The issue isn't fixed yet. It's tracked in the follow-up.",
    ):
        report = detect_smells(plain)
        assert "parallelism" not in report["by_category"], plain
        assert report["weighted_score"] == 0.0, plain
    journal = tmp_path / "plain.md"
    journal.write_text(
        "The issue is not fixed yet. It is tracked in the follow-up.",
        encoding="utf-8",
    )
    assert compute_smell_score(journal) == 0.0
    # Comma-separated negative parallelism still fires.
    for smelly in (
        "The answer isn't speed, it's clarity.",
        "The problem is not memory, it is latency.",
    ):
        labels = {h["label"] for h in detect_smells(smelly)["hits"]}
        assert "the answer isn't X, it's Y" in labels, smelly


def test_section_boundaries_reset_staccato_streak():
    """One-sentence sections must not be joined into a run of clipped sentences."""
    from gptme_sessions.smell import _count_staccato_runs

    text = "## Work\nFixed pagination.\n\n## Tests\nAdded coverage.\n\n## Next\nReview tomorrow."
    assert _count_staccato_runs(text) == 0


def test_tilde_and_nested_fences_are_excluded_from_prose():
    """Tilde fences and four-backtick examples must not be scanned as prose."""
    from gptme_sessions.smell import _count_staccato_runs

    tilde = "~~~text\nStarted. Connected. Finished. Started. Connected. Finished.\n~~~"
    nested = (
        "````markdown\n```\nStarted. Connected. Finished. Started. Connected. Finished.\n```\n````"
    )
    assert _count_staccato_runs(tilde) == 0
    assert _count_staccato_runs(nested) == 0


def test_abbreviations_do_not_split_sentences():
    """'e.g.' / 'vs.' must not manufacture short sentence fragments."""
    from gptme_sessions.smell import _split_sentences

    assert _split_sentences("Use the cached index, e.g. the offset map, on every request.") == [
        "Use the cached index, e.g. the offset map, on every request."
    ]
    assert len(_split_sentences("Dr. Smith wrote it. It shipped.")) == 2


def test_parenthesised_abbreviation_does_not_split():
    """'(e.g.' keeps its bracket attached to the token, so strip it before lookup.

    A sentence ending in a bracketed abbreviation is the most common form in
    engineering prose; reading the token as '(e.g' would manufacture a short
    fragment and inflate the staccato count.
    """
    from gptme_sessions.smell import _count_staccato_runs, _split_sentences

    text = "Use the offset map (e.g. the cached one) on every request. It is faster."
    assert _split_sentences(text) == [
        "Use the offset map (e.g. the cached one) on every request.",
        "It is faster.",
    ]
    assert _count_staccato_runs(text) == 0
    # A quoted abbreviation is the same shape.
    quoted = 'He wrote "i.e. the same map" once. It shipped.'
    assert len(_split_sentences(quoted)) == 2


def test_sentence_ending_in_no_still_splits():
    """'no.' is an ordinary word, not an abbreviation that swallows the next sentence."""
    from gptme_sessions.smell import _count_staccato_runs, _split_sentences

    text = "The answer was no. We tried again. It failed."
    assert _split_sentences(text) == ["The answer was no.", "We tried again.", "It failed."]
    assert _count_staccato_runs(text) == 1


def test_sentence_ending_in_number_or_pronoun_still_splits():
    """A digit, the pronoun 'I' or a unit after a number is not an initial.

    Engineering journals end sentences in numbers and units constantly; gluing
    the next sentence on would hide the staccato run that follows.
    """
    from gptme_sessions.smell import _count_staccato_runs, _split_sentences

    assert _split_sentences("Fixed bug 3. Tests pass. CI green.") == [
        "Fixed bug 3.",
        "Tests pass.",
        "CI green.",
    ]
    assert _split_sentences("So did I. It broke.") == ["So did I.", "It broke."]
    assert _split_sentences("Latency fell to 12 ms. Tests pass.") == [
        "Latency fell to 12 ms.",
        "Tests pass.",
    ]
    # A real initial still keeps the following word in the same sentence.
    assert len(_split_sentences("J. Smith wrote it. It shipped.")) == 2
    # And the run is counted rather than swallowed by a merged sentence.
    assert _count_staccato_runs("Fixed bug 3. Tests pass. CI green.") == 1


def test_hard_wrapped_list_item_continuation_is_not_prose():
    """Indented continuation lines of a bullet/numbered item are list content."""
    from gptme_sessions.smell import _count_staccato_runs, _prose_blocks

    bullet = "- Fixed the cursor.\n  Tests pass. CI is green. Merged the PR."
    assert _prose_blocks(bullet) == []
    assert _count_staccato_runs(bullet) == 0
    numbered = "1. Fixed the cursor.\n   Tests pass. CI is green. Merged the PR."
    assert _count_staccato_runs(numbered) == 0
    # Unindented prose after a blank line is prose again.
    after = bullet + "\n\nTests pass. CI is green. Merged the PR."
    assert _count_staccato_runs(after) == 1


def test_repeated_hits_are_all_counted():
    """The overlap lookup must not drop non-overlapping repeats of one pattern."""
    report = detect_smells("delve " * 200)
    delve = next(h for h in report["hits"] if h["label"] == "delve")
    assert delve["count"] == 200


def test_suffix_variant_charged_once(monkeypatch):
    """A kept tell that extends a match to the left is the same tell.

    No shipped pattern pair exercises the same-end branch (the real overlaps
    are same-start), so pin it with synthetic patterns: "beta gamma" is a
    suffix of "alpha beta gamma" and must not be charged separately.
    """
    import re

    import gptme_sessions.smell as smell

    monkeypatch.setattr(
        smell,
        "_COMPILED",
        [
            ("jargon", 2, re.compile(r"beta gamma"), "beta gamma"),
            ("jargon", 2, re.compile(r"alpha beta gamma"), "alpha beta gamma"),
        ],
    )
    assert [h[1] for h in smell._count_pattern_hits("alpha beta gamma")] == ["alpha beta gamma"]


def test_middle_overlap_stays_charged(monkeypatch):
    """A tell in the middle of a longer match is independent, not a variant."""
    import re

    import gptme_sessions.smell as smell

    monkeypatch.setattr(
        smell,
        "_COMPILED",
        [
            ("vocab_soft", 1, re.compile(r"beta"), "beta"),
            ("parallelism", 3, re.compile(r"alpha beta gamma"), "alpha X gamma"),
        ],
    )
    labels = {h[1] for h in smell._count_pattern_hits("alpha beta gamma")}
    assert labels == {"alpha X gamma", "beta"}


def test_equal_start_variants_do_not_double_count(monkeypatch):
    """Same-start spans keep the stronger one and drop the prefix variant."""
    import re

    import gptme_sessions.smell as smell

    monkeypatch.setattr(
        smell,
        "_COMPILED",
        [
            ("opener", 1, re.compile(r"here's what"), "here's what"),
            ("rhetorical", 3, re.compile(r"here's what I mean"), "here's what I mean"),
        ],
    )
    assert [h[1] for h in smell._count_pattern_hits("here's what I mean")] == ["here's what I mean"]


def test_overlapping_hits_scale_linearly():
    """Many overlapping matches stay correct (and cheap) in one pass."""
    text = "it's not just robust, it's seamless. " * 300
    report = detect_smells(text)
    counts = {h["label"]: h["count"] for h in report["hits"]}
    assert counts["it's not just X, it's Y"] == 300
    assert counts["robust"] == 300
    assert counts["seamless"] == 300


def test_raw_pattern_count_covers_bob_table():
    from gptme_sessions.smell import _RAW_PATTERNS

    assert len(_RAW_PATTERNS) == 62


def test_fence_close_must_be_the_marker_alone():
    """A fence line with an info string is content and does not close the block."""
    from gptme_sessions.smell import _count_staccato_runs, _prose_blocks

    text = "```text\n```python\nStarted. Connected. Finished.\n```"
    assert _prose_blocks(text) == []
    assert _count_staccato_runs(text) == 0
    # The real close (trailing whitespace allowed) does not open a new fence.
    assert _prose_blocks(text + "  \nProse after the block.") == [["Prose after the block."]]


def test_indented_fence_ends_quote_and_heading_context():
    """A fence cannot continue a quote or heading, so prose after it is prose."""
    from gptme_sessions.smell import _prose_blocks

    for opener in ("> note", "# Heading", "| a | b |"):
        text = f"{opener}\n  ```\n  x\n  ```\n  Real prose here."
        assert _prose_blocks(text) == [["Real prose here."]], opener
    # From four columns the line may continue the quote or heading: its context
    # is left alone, so the indented text after it is not read as prose.
    for opener in ("> note", "# Heading"):
        text = f"{opener}\n    ```\n    x\n    ```\n    Real prose here."
        assert _prose_blocks(text) == [], opener
    # A list item's own indented fence keeps the text after it inside the item.
    assert _prose_blocks("- item\n  ```\n  x\n  ```\n  still the item") == []


def test_list_item_paragraph_after_blank_line_is_not_prose():
    """An indented paragraph after a blank line still belongs to the list item."""
    from gptme_sessions.smell import _count_staccato_runs, _prose_blocks

    text = "- Fixed the cursor.\n\n  Tests pass. CI is green. Merged the PR."
    assert _prose_blocks(text) == []
    assert _count_staccato_runs(text) == 0
    # A quote or fence nested in the item does not end it.
    for nested in ("  > quoted", "  ```\n  code\n  ```"):
        assert _prose_blocks(f"- item\n\n{nested}\n\n  Still the item.") == []


def test_unindented_line_ends_list_item_context():
    """After the list ends, indented text following a blank line is prose again."""
    from gptme_sessions.smell import _prose_blocks

    for closer in ("Plain prose.", "## Heading", "```\ncode\n```"):
        blocks = _prose_blocks(f"- item\n\n{closer}\n\n  Indented paragraph.")
        assert blocks[-1] == ["Indented paragraph."], closer


def test_quote_and_heading_context_ends_at_blank_line():
    """Only list items carry indented paragraphs across a blank line."""
    from gptme_sessions.smell import _prose_blocks

    for opener in ("> quoted", "## Heading", "| a | b |"):
        blocks = _prose_blocks(f"{opener}\n\n  Indented paragraph.")
        assert blocks == [["Indented paragraph."]], opener


def test_large_repetitive_input_counts_every_hit():
    """Interleaved patterns must not make hit counting quadratic."""
    import time

    from gptme_sessions.smell import _count_pattern_hits

    text = "delve robust " * 10000
    started = time.process_time()
    hits = _count_pattern_hits(text)
    elapsed = time.process_time() - started
    assert {label: count for _cat, label, _weight, count in hits} == {
        "delve": 10000,
        "robust": 10000,
    }
    # The quadratic version needed about 2s of CPU here, the sweep well under 0.1s.
    assert elapsed < 1.0


def test_paragraph_at_the_marker_column_is_outside_the_list_item():
    """Only text indented past the marker belongs to the item after a blank line."""
    from gptme_sessions.smell import _prose_blocks

    text = "  - item\n\n  Plain paragraph.\n\n  ## Next\n\n  More prose."
    assert _prose_blocks(text) == [["Plain paragraph."], ["More prose."]]
    # A nested item does not move the outer item's column.
    assert _prose_blocks("- a\n  - b\n\n  Still inside a.") == []


def test_paragraph_short_of_the_content_column_is_outside_the_list_item():
    """After a blank line, a paragraph must reach the item's text column to stay in it."""
    from gptme_sessions.smell import _prose_blocks

    para = "Tests pass. CI is green. Merged the PR."
    # These are the reviewer's exact inputs: indent 2 < content column 3, and 1 < 2.
    assert _prose_blocks(f"1. Fixed the cursor.\n\n  {para}") == [[para]]
    assert _prose_blocks(f"- a\n\n {para}") == [[para]]
    # Reaching the content column keeps it inside the item.
    assert _prose_blocks(f"1. Fixed the cursor.\n\n   {para}") == []
    assert _prose_blocks(f"- a\n\n  {para}") == []
    # A wide marker gap moves the content column ("-   a" -> 4); 5+ spaces reset to 2.
    assert _prose_blocks(f"-   a\n\n  {para}") == [[para]]
    assert _prose_blocks(f"-      a\n\n  {para}") == []
    assert _prose_blocks(f"10. a\n\n   {para}") == [[para]]
    assert _prose_blocks(f"10. a\n\n    {para}") == []


def test_tab_indented_paragraph_belongs_to_a_space_indented_list_item():
    """A tab is 4 columns, so it reaches the text column of a 2-space-indented item."""
    from gptme_sessions.smell import _prose_blocks

    text = "  - Fixed the cursor.\n\n\tTests pass. CI is green. Merged the PR."
    assert _prose_blocks(text) == []
    # Four columns do not reach the text column (6) of a 3-space-indented "1. ".
    short = "   1. Fixed the cursor.\n\n\tTests pass. CI is green. Merged the PR."
    assert _prose_blocks(short) == [["Tests pass. CI is green. Merged the PR."]]
    # A paragraph at a tab-indented marker's own column is outside the item.
    assert _prose_blocks("\t- item\n\n\tPlain paragraph.") == [["Plain paragraph."]]


def test_inline_code_span_does_not_open_a_fence():
    """A line starting with a ```span``` is prose, not an opening fence."""
    from gptme_sessions.smell import _prose_blocks

    text = "```a``` did x.\nProse one.\n```b``` did y.\nProse two."
    assert _prose_blocks(text) == [text.splitlines()]
    # A tilde fence's info string may contain backticks.
    assert _prose_blocks("~~~ `x`\ncode\n~~~") == []

"""A "Chapter N ..." line that wraps an unfinished sentence is prose (#2985)."""

from gptme_wisdom import parse_book_text


def _words(prefix: str, n: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(n))


def _parse(text: str):
    return parse_book_text(text, source="s", title="t", url="")


def test_issue_repro_wrapped_sentence_stays_body():
    text = (
        "# Chapter 3 Lists\n"
        + _words("a", 100)
        + " as shown in\nChapter 2. The evaluator applies procedures\n"
        + _words("b", 100)
        + "\n"
    )
    docs = _parse(text)
    assert {d.chapter for d in docs} == {"Chapter 3 Lists"}
    assert "evaluator applies procedures" in " ".join(d.content for d in docs)


def test_other_wrapped_reference_shapes_stay_body():
    for line in ("Chapter 3 (Lists) showed that", "Chapter 2 I argued that"):
        text = f"# Chapter 1 Start\n{_words('a', 100)} as\n{line}\n{_words('b', 100)}\n"
        docs = _parse(text)
        assert {d.chapter for d in docs} == {"Chapter 1 Start"}, line
        assert line.split()[-1] in " ".join(d.content for d in docs)


def test_headings_still_recognised():
    # After a finished sentence, a sentence-case heading is still a chapter.
    after_sentence = f"{_words('a', 100)} done.\nChapter 2. The evaluator in depth\n"
    # After a blank line, likewise.
    after_blank = f"{_words('a', 100)} and\n\nChapter 2. The evaluator in depth\n"
    # Directly after unterminated text, a title-case heading is still a chapter.
    title_case = f"{_words('a', 100)} and\nChapter 2. The Evaluator and the Environment\n"
    expected = {
        after_sentence: "Chapter 2. The evaluator in depth",
        after_blank: "Chapter 2. The evaluator in depth",
        title_case: "Chapter 2. The Evaluator and the Environment",
    }
    for prefix, chapter in expected.items():
        docs = _parse("# Chapter 1 Start\n" + prefix + _words("b", 100) + "\n")
        assert chapter in {d.chapter for d in docs}, prefix[-60:]


def test_sentence_end_ignores_closing_quote_and_bracket():
    for end in ('he said."', "(see below.)"):
        text = f"# Chapter 1 Start\n{_words('a', 100)} {end}\nChapter 2 The evaluator in depth\n{_words('b', 100)}\n"
        assert "Chapter 2 The evaluator in depth" in {d.chapter for d in _parse(text)}, end


def test_chapter_after_skipped_body_is_not_sentence_continuation():
    for heading in ("Exercises", "References", "Bibliography"):
        text = (
            f"# Chapter 1 Start\n{_words('a', 100)}\n"
            f"## {heading}\n3. Write a function that reverses a list\n"
            f"Chapter 4 Higher order functions\n{_words('b', 100)}\n"
        )
        docs = _parse(text)
        assert {d.chapter for d in docs} == {
            "Chapter 1 Start",
            "Chapter 4 Higher order functions",
        }, heading
        next_chapter = [d for d in docs if d.chapter == "Chapter 4 Higher order functions"]
        assert " ".join(d.content for d in next_chapter) == _words("b", 100), heading
        assert "reverses a list" not in " ".join(d.content for d in docs), heading


def test_heading_after_standalone_roman_page_number_survives():
    for page in ("iv", "xii", "xxix"):
        text = (
            f"# Chapter 1 Start\n{_words('a', 100)}\n{page}\n"
            f"Chapter 4 Higher order functions\n{_words('b', 100)}\n"
        )
        docs = _parse(text)
        next_chapter = [d for d in docs if d.chapter == "Chapter 4 Higher order functions"]
        assert " ".join(d.content for d in next_chapter) == _words("b", 100), page


def test_heading_after_unpunctuated_list_item_survives():
    for marker in ("-", "*", "+", "1.", "2)"):
        text = (
            f"# Chapter 1 Start\n{_words('a', 100)}\n{marker} Evaluate the expression\n"
            f"Chapter 2 Higher order functions\n{_words('b', 100)}\n"
        )
        docs = _parse(text)
        next_chapter = [d for d in docs if d.chapter == "Chapter 2 Higher order functions"]
        assert " ".join(d.content for d in next_chapter) == _words("b", 100), marker


def test_headings_after_labels_and_page_numbers_survive():
    """Review regression: a heading after a page number, a figure label, or
    with one lower-case word or a camel-case name stays a chapter."""
    cases = {
        "see Figure 3.4": "Chapter 5 Scaling up the Service",
        "42": "Chapter 3 Working with iOS",
        "the service went down and": "Chapter 6 Working with git",
        "and then": "Chapter 7 Deploying via eBPF",
    }
    for prev, heading in cases.items():
        text = f"# Chapter 1 Start\n{_words('a', 100)} {prev}\n{heading}\n{_words('b', 100)}\n"
        assert heading in {d.chapter for d in _parse(text)}, (prev, heading)


def test_wrapped_chapter_reference_does_not_end_skipped_section():
    for heading in ("Exercises", "References", "Bibliography"):
        text = (
            f"# Chapter 1 Start\n{_words('a', 100)}\n"
            f"## {heading}\nRewrite the evaluator as shown in\n"
            "Chapter 2. The evaluator applies procedures\n"
            f"{_words('excluded', 100)}\n"
            "3. Write a function that reverses a list\n"
            f"Chapter 4 Higher order functions\n{_words('b', 100)}\n"
        )
        docs = _parse(text)
        assert [(d.chapter, d.content) for d in docs] == [
            ("Chapter 1 Start", _words("a", 100)),
            ("Chapter 4 Higher order functions", _words("b", 100)),
        ], heading


def test_wrapped_list_chapter_reference_stays_body_or_skipped():
    for marker in ("-", "*", "+", "1.", "2)"):
        for ending in ("as shown in", "as", "with"):
            for skipped in ("", "## Exercises\n", "## References\n", "## Bibliography\n"):
                reference = "Chapter 2. The evaluator applies procedures"
                item = f"{marker} Rewrite the evaluator {ending}"
                text = (
                    f"# Chapter 1 Start\n{_words('a', 100)}\n{skipped}{item}\n"
                    f"{reference}\n{_words('excluded', 100)}\n\n"
                    f"Chapter 4 Higher order functions\n{_words('b', 100)}\n"
                )
                docs = _parse(text)
                first_content = _words("a", 100)
                if not skipped:
                    first_content += f" {item} {reference} {_words('excluded', 100)}"
                assert [(d.chapter, d.content) for d in docs] == [
                    ("Chapter 1 Start", first_content),
                    ("Chapter 4 Higher order functions", _words("b", 100)),
                ], (marker, ending, skipped)


def test_ambiguous_previous_line_does_not_hide_real_chapter():
    for previous in (
        "Discuss the following",
        "Smith, J.,",
        "- Add the two arguments,",
        "- Add the two arguments;",
        "3. Add the two arguments;",
        "Add the two arguments;",
        "    return total",
        "    names = first, second,",
        "\tnames = first, second,",
        "https://example.org/sicp",
        "Figure 3.1: The evaluator loop",
    ):
        for skipped in ("", "## Exercises\n", "## References\n", "## Bibliography\n"):
            text = (
                f"# Chapter 1 Start\n{_words('a', 100)}\n{skipped}{previous}\n"
                f"Chapter 4 Higher order functions\n{_words('b', 100)}\n"
            )
            docs = _parse(text)
            next_chapter = [d for d in docs if d.chapter == "Chapter 4 Higher order functions"]
            assert " ".join(d.content for d in next_chapter) == _words("b", 100), (
                previous,
                skipped,
            )

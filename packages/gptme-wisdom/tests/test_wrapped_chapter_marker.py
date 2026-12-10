"""A "Chapter N ..." line directly under an unfinished line keeps its words."""

import pytest
from gptme_wisdom.parsers import parse_book_text

BODY = " ".join(f"word{i}" for i in range(100))


def _parse(text: str):
    return parse_book_text(
        text,
        source="s",
        title="T",
        url="u",
        target_tokens=2000,
        overlap_tokens=0,
        min_chunk_tokens=1,
    )


def _all_content(docs) -> str:
    return " ".join(d.content for d in docs)


def test_wrapped_chapter_sentence_keeps_its_words():
    text = (
        "Chapter 1 Intro\n\n"
        f"{BODY} as we saw in\n"
        "Chapter 2. The evaluator applies procedures to arguments.\n"
        f"{BODY}\n"
    )
    content = _all_content(_parse(text))
    assert "The evaluator applies procedures to arguments." in content


def test_consecutive_wrapped_chapter_references_keep_all_words():
    text = (
        f"Chapter 1 Intro\n\n{BODY} Compare the examples in\n"
        "Chapter 2: Evaluation and\n"
        "Chapter 3: Recursion before proceeding.\n"
        f"{BODY}\n"
    )
    content = _all_content(_parse(text))
    assert "Chapter 2: Evaluation and Chapter 3: Recursion before proceeding." in content


@pytest.mark.parametrize("skipped", ["Exercises", "References", "Bibliography"])
def test_real_heading_after_list_item_keeps_body_and_ends_skip(skipped):
    text = (
        f"# Chapter 3\n\n## {skipped}\n\n"
        "1. Read the text\n"
        "3. Look it up\n"
        "Chapter 4 Higher order functions\n"
        f"{BODY}\n"
    )
    docs = _parse(text)
    ch4 = [d for d in docs if d.chapter == "Chapter 4 Higher order functions"]
    assert ch4, [d.chapter for d in docs]
    assert "word99" in ch4[0].content
    assert "Read the text" not in _all_content(docs)


@pytest.mark.parametrize("skipped", ["Exercises", "References", "Bibliography"])
@pytest.mark.parametrize(
    "heading",
    [
        "Chapter 2 The evaluator applies procedures",
        "Chapter 2 Building Abstractions with Data",
    ],
)
def test_heading_after_long_skipped_line_ends_skip(skipped, heading):
    text = f"# Chapter 1 Intro\n## {skipped}\n{BODY} as shown in\n{heading}\n{BODY}\n"
    docs = _parse(text)
    assert [d.chapter for d in docs] == [heading]
    assert docs[0].content == f"{heading} {BODY}"
    assert "as shown in" not in _all_content(docs)


def test_heading_after_blank_line_is_not_duplicated_into_body():
    text = f"Chapter 1 Intro\n{BODY}\n\nChapter 2 Next\n{BODY}\n"
    docs = _parse(text)
    assert [d.chapter for d in docs] == ["Chapter 1 Intro", "Chapter 2 Next"]
    assert "Chapter 2" not in _all_content(docs)


@pytest.mark.parametrize("fence", ["```", "~~~"])
@pytest.mark.parametrize("code", ["", "value = 1\n"])
def test_heading_after_code_fence_is_not_duplicated(fence, code):
    text = f"Chapter 1 Intro\n{BODY}\n{fence}python\n{code}{fence}\nChapter 2 Next\n{BODY}\n"
    docs = _parse(text)
    assert [d.chapter for d in docs] == ["Chapter 1 Intro", "Chapter 2 Next"]
    assert "Chapter 2 Next" not in _all_content(docs)
    assert docs[1].content == BODY


@pytest.mark.parametrize("ending", [".", '."', ".'", ".”", ".’", ".»", ".)”"])
def test_heading_after_finished_sentence_is_not_duplicated(ending):
    text = f"Chapter 1 Intro\n{BODY}{ending}\nChapter 2 Next\n{BODY}\n"
    docs = _parse(text)
    assert "Chapter 2" not in _all_content(docs)


def _w(prefix: str, n: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(n))


@pytest.mark.parametrize(
    "marker",
    [
        "Chapter 2. The evaluator applies procedures",
        "Chapter 3 (Lists) showed that",
        "Chapter 2 I argued",
        "Part Two The solution copies the list",
    ],
)
def test_wrapped_capitalised_sentence_is_not_a_chapter(marker):
    text = f"# Chapter 3 Lists\n{_w('a', 100)} as shown in\n{marker}\n{_w('b', 100)}\n"
    docs = _parse(text)
    assert {d.chapter for d in docs} == {"Chapter 3 Lists"}
    assert marker in _all_content(docs)


def test_wrapped_sentence_keeps_current_chapter_label():
    text = (
        f"# Chapter 3 Lists\n{_w('a', 100)} as shown in\n"
        f"Chapter 2. The evaluator applies procedures\n{_w('b', 100)}\n"
    )
    docs = _parse(text)
    assert all(d.chapter == "Chapter 3 Lists" for d in docs)
    assert "evaluator" in _all_content(docs)


def test_title_heading_under_long_unfinished_line_is_still_a_chapter():
    text = f"# Chapter 1 Intro\n{BODY}\nChapter 2 Core Concepts\n{BODY}\n"
    docs = _parse(text)
    assert [d.chapter for d in docs] == ["Chapter 1 Intro", "Chapter 2 Core Concepts"]


def test_sentence_case_heading_under_short_unfinished_line_is_a_chapter():
    # A short line above is a list item or title, not a wrapped sentence.
    text = f"# Chapter 1 Intro\n{BODY}.\n1. Read the text\nChapter 2 The evaluator applies procedures\n{BODY}\n"
    docs = _parse(text)
    assert docs[-1].chapter == "Chapter 2 The evaluator applies procedures"

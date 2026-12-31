"""Section attribution in the book chunker (#2362 W3)."""

from __future__ import annotations

import pytest

from gptme_wisdom import parse_book_text


def _words(tag: str, n: int) -> str:
    return " ".join(f"{tag}{i}" for i in range(n))


def test_empty_section_gets_no_chunk_of_previous_sections_overlap() -> None:
    # "1.2 Beta" has no body: a chunk labelled with it could only hold the
    # overlap carried over from "1.1 Alpha".
    text = (
        f"# Chapter One\n\n### 1.1 Alpha\n{_words('alpha', 200)}\n\n"
        f"### 1.2 Beta\n\n### 1.2.1 Gamma\n{_words('gamma', 200)}\n"
    )
    docs = parse_book_text(text, source="s", title="t", url="")
    assert not [d for d in docs if d.section == "1.2 Beta"]
    gamma = [d for d in docs if d.section == "1.2.1 Gamma"]
    assert gamma and any("gamma0" in d.content for d in gamma)


@pytest.mark.parametrize("beta_words", [2, 37, 38])
@pytest.mark.parametrize("ending", ["section", "chapter", "eof"])
def test_short_section_body_keeps_its_own_section_label(beta_words: int, ending: str) -> None:
    # A short body after a long section must not slide under the next heading.
    text = (
        f"# Chapter One\n\n### 1.1 Alpha\n{_words('alpha', 200)}\n\n"
        f"### 1.2 Beta\n{_words('beta', beta_words)}\n"
    )
    if ending != "eof":
        header = "### 1.3 Gamma" if ending == "section" else "# Chapter Two"
        text += f"{header}\n{_words('gamma', 200)}\n"

    docs = parse_book_text(text, source="s", title="t", url="")
    beta = [d for d in docs if d.section == "1.2 Beta"]
    assert len(beta) == 1
    assert beta[0].content.endswith(_words("beta", beta_words))
    if ending != "eof":
        assert any("gamma0" in d.content for d in docs)


def test_skipped_exercises_section_emits_no_chunk() -> None:
    text = (
        f"# Chapter One\n\n### 1.1 Alpha\n{_words('alpha', 200)}\n\n"
        f"### Exercises\n1. Do x.\n\n# Chapter Two\n{_words('beta', 200)}\n"
    )
    docs = parse_book_text(text, source="s", title="t", url="")
    assert not [d for d in docs if d.section == "Exercises"]
    assert any("beta0" in d.content for d in docs)


def test_short_opening_section_is_cited_with_the_section_it_shares_a_chunk_with() -> None:
    text = (
        "# Sorting\n## Merge\n### Summary\nMergesort is stable.\n"
        f"### Running time\n{_words('time', 1000)}\n### Space\n{_words('space', 200)}\n"
    )
    docs = parse_book_text(text, source="s", title="t", url="")
    assert "Mergesort is stable." in docs[0].content
    assert docs[0].section == "Summary / Running time"
    # Later chunks no longer hold the short section's words.
    assert {d.section for d in docs[1:]} == {"Running time", "Space"}


def test_short_section_label_does_not_cross_a_chapter() -> None:
    text = f"# One\n### Summary\nShort.\n# Two\n### Next\n{_words('next', 200)}\n"
    docs = parse_book_text(text, source="s", title="t", url="")
    assert [(d.chapter, d.section) for d in docs] == [("Two", "Next")]


@pytest.mark.parametrize("between", ["### Exercises\nProve it.\n", "### Empty\n"])
def test_sections_without_words_in_the_chunk_are_not_cited(between: str) -> None:
    text = f"# One\n### Summary\nShort.\n{between}### Next\n{_words('next', 200)}\n"
    docs = parse_book_text(text, source="s", title="t", url="")
    assert [d.section for d in docs] == ["Summary / Next"]

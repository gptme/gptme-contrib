"""Only real back matter is skipped, not content that opens with the same word."""

import pytest

from gptme_wisdom import parse_book_text

BODY = " ".join(f"w{i}" for i in range(100))


def _sections(heading: str) -> set[str]:
    text = f"# Chapter One\n{BODY}\n\n## {heading}\n{BODY}\n"
    chunks = parse_book_text(text, source="s", title="t", url="")
    return {name for c in chunks for name in (c.chapter, c.section)}


@pytest.mark.parametrize(
    "heading",
    [
        "Indexing",
        "Indexes",
        "Index Structures",
        "Index of Refraction",
        "References and Borrowing",
        "References to Const Values",
    ],
)
def test_content_heading_is_indexed(heading: str) -> None:
    assert heading in _sections(heading)


@pytest.mark.parametrize(
    "heading",
    [
        "Index",
        "INDEX",
        "Index of Terms",
        "References",
        "References:",
        "References 3",
        "References and Further Reading",
        "References for Chapter 3",
        "Bibliography",
        "Exercises",
        "Exercise 2.1: Reverse a list",
        "Acknowledgements",
        "Acknowledgments",
    ],
)
def test_back_matter_is_skipped(heading: str) -> None:
    assert heading not in _sections(heading)

import pytest

from gptme_wisdom import parse_book_text

BODY = " ".join(f"w{i}" for i in range(100))


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("## Programming in C#", "Programming in C#"),
        ("## F# and C#", "F# and C#"),
        ("## Closed heading ##", "Closed heading"),
        ("## Closed C# heading #  ", "Closed C# heading"),
        ("## Plain", "Plain"),
    ],
)
def test_heading_closing_sequence(heading, expected):
    chunks = parse_book_text(f"# Chapter One\n{heading}\n{BODY}\n", source="s", title="t", url="")
    assert chunks[0].chapter == expected

"""Lines that start with a decimal: headings, wrapped sentences and table rows."""

import pytest
from gptme_wisdom.parsers import parse_book_text

BODY = " ".join(f"word{i}" for i in range(100))


def _parse(text: str):
    return parse_book_text(text, source="s", title="T", url="u")


@pytest.mark.parametrize(
    "line",
    [
        "2.7 treat print as a statement while later releases do not",
        "3.0 Unicode strings replaced the older string type entirely",
    ],
)
def test_wrapped_sentence_starting_with_a_decimal_stays_text(line: str) -> None:
    docs = _parse(f"Chapter 1: Versions\n\n{BODY} programs written for Python\n{line}\n{BODY}\n")
    assert {d.section for d in docs} == {""}
    assert f"written for Python {line}" in docs[0].content


def test_table_rows_stay_text() -> None:
    rows = "      0.5   roundrobin  quantum\n      1.2   Lottery     tickets\n      4.8   stride      passes\n"
    docs = _parse(f"Chapter 7: Scheduling\n\n{BODY}\n\n{rows}\n{BODY}\n")
    assert {d.section for d in docs} == {""}
    content = " ".join(d.content for d in docs)
    for word in ("roundrobin", "Lottery", "stride"):
        assert word in content


@pytest.mark.parametrize(
    "heading",
    ["2.1 Lists", "2.1.3 The Substitution Model", "2.1   Lists and Trees", '4.2 "Hello, World"'],
)
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_real_numbered_headings_are_still_sections(heading: str, gap: str) -> None:
    docs = _parse(f"Chapter 2 Data\n{BODY}.{gap}{heading}{gap}{BODY}\n")
    assert [d.section for d in docs] == ["", heading]

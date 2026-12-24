"""Block structure in dashboard excerpts (gptme-contrib#3736)."""

import pytest

from gptme_dashboard.excerpt import text_excerpt


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1) Install it\n---\n\nMore.", "Install it More."),
        ("- install it\n  with pip\n---", "install it with pip"),
        ("- a\n\n  second paragraph\n---\n\nMore.", "a second paragraph More."),
        ("> quote\ncontinued\n---\n\nMore.", "quote continued More."),
    ],
    ids=["paren-item", "item-continuation", "item-paragraph", "quote-continuation"],
)
def test_rule_below_a_list_or_quote_keeps_its_text(text, expected):
    assert text_excerpt(text) == expected


def test_heading_after_a_list_is_still_dropped():
    assert text_excerpt("- a\n\nTitle\n---\nBody") == "a Body"


@pytest.mark.parametrize("rule", ["***", "___", "* * *", "- - -", "> ---", "-"])
def test_rules_and_empty_bullets_are_not_text(rule):
    assert text_excerpt(f"Intro.\n\n{rule}\n\nMore.") == "Intro. More."


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Intro\n*\nmore", "Intro * more"),
        ("> a\n> +\n> b", "a + b"),
        ("* a\n  more\n*\n* b", "a more"),
        ("Intro\n\n*\n\nmore", "Intro"),
    ],
    ids=["paragraph", "quote", "list", "own-block"],
)
def test_a_lone_marker_inside_a_paragraph_is_text(text, expected):
    assert text_excerpt(text, first_paragraph=True) == expected


def test_rule_ends_the_paragraph_above_a_heading():
    assert text_excerpt("Intro\n***\nTitle\n---\nBody") == "Intro Body"
    assert text_excerpt("Intro\n***\nmore", first_paragraph=True) == "Intro"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Runs <!-- x --> fast.", "Runs fast."),
        ("Intro <!-- x -->\nmore", "Intro more"),
        ("Foo<!-- x -->bar", "Foobar"),
        ("Intro\n<!-- block -->\nmore", "Intro"),
    ],
)
def test_only_a_comment_on_its_own_line_ends_the_paragraph(text, expected):
    assert text_excerpt(text, first_paragraph=True) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Released in\n2024. It works.", "Released in 2024. It works."),
        ("Jobs (12,\n34) failed.", "Jobs (12, 34) failed."),
        ("Year\n2024. Title\n---\nBody", "Body"),
        ("Steps:\n1. one\n2. two\n   more\n3) three", "Steps: one two more three"),
        ("4. four\n5. five", "four five"),
        ("- Released in\n  2024. It works.", "Released in 2024. It works."),
        ("1. Jobs (12,\n   34) failed.\n2. two", "Jobs (12, 34) failed. two"),
        ("1. a\n   1. x\n   2. y\n2. b\n3. c", "a x y b c"),
        ("1. Install it\n\n   - pip\n   - uv\n2. Run it", "Install it pip uv Run it"),
        ("1. a\n\n   more text\n2. b", "a more text b"),
        ("3. c\n2. b\n1. a", "c b a"),
        ("1. a\n   1. x\n2. Released in\n   2024. It works.", "a x Released in 2024. It works."),
        ("1. a\n3. b", "a b"),
        (" 9. x\n10. y\n20. z", "x y z"),
        ("> 1. a\n> 3. b", "a b"),
        ("1. a\n\nReleased in\n2. It works.", "a Released in 2. It works."),
    ],
)
def test_a_wrapped_number_is_not_a_list_marker(text, expected):
    assert text_excerpt(text) == expected
